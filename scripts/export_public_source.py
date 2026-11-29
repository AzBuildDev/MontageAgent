#!/usr/bin/env python3
"""Create a clean, allowlisted Montage Agent source tree for review."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ALLOWLIST = ROOT / "packaging" / "public-source-roots.txt"
DEFAULT_DESTINATION = ROOT / ".release-staging" / "MontageAgent"

EXCLUDED_COMPONENTS = {
    ".DS_Store",
    ".audit",
    ".build",
    ".build-cache",
    ".git",
    ".montage-agent-runs",
    ".planning",
    ".pytest_cache",
    ".release-staging",
    ".venv",
    ".venv-native-video",
    "__pycache__",
    "benchmarks",
    "content_analysis_runs",
    "dist",
    "incoming",
    "logs",
    "node_modules",
    "semantic_databases",
    "venv",
    "work",
}
EXCLUDED_SUFFIXES = {
    ".aif", ".aiff", ".avi", ".db", ".dmg", ".flac", ".heic", ".jpeg",
    ".jpg", ".m2ts", ".m4v", ".mkv", ".mov", ".mp3", ".mp4", ".mts",
    ".mxf", ".png", ".pyc", ".pyo", ".sqlite", ".tif", ".tiff", ".wav",
    ".webm", ".zip",
}
PRIVATE_RELATIVE_PATHS = {
    ".claude/montage-mcp.json",
    ".claude/settings.local.json",
    # Personal coursework helper, unrelated to the editing product.
    "scripts/update_a1_pdf.py",
}
PUBLIC_ASSET_PREFIXES = (
    "vendor/davinci-resolve-mcp/docs/images/control-panel/",
)
TEXT_SUFFIXES = {
    "", ".comp", ".drx", ".json", ".lock", ".md", ".mjs", ".plist", ".py", ".sh",
    ".sql", ".swift", ".txt", ".yaml", ".yml",
}
FORBIDDEN_TEXT = (
    "/Users/" + "az",
    "-----BEGIN " + "PRIVATE KEY-----",
    "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    "gh" + "p_",
    "github" + "_pat_",
    "sk-" + "ant-",
    "AK" + "IA",
)


def read_allowlist(path: Path) -> list[str]:
    values = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        value = raw.strip()
        if value and not value.startswith("#"):
            values.append(value)
    return values


def excluded(relative: Path) -> bool:
    if any(part in EXCLUDED_COMPONENTS for part in relative.parts):
        return True
    if relative.as_posix() in PRIVATE_RELATIVE_PATHS:
        return True
    if relative.as_posix().startswith(PUBLIC_ASSET_PREFIXES):
        return False
    return relative.suffix.lower() in EXCLUDED_SUFFIXES


def copy_entry(source_root: Path, destination: Path, relative_text: str) -> None:
    relative = Path(relative_text)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid allowlist path: {relative_text}")
    source = source_root / relative
    if not source.exists():
        raise FileNotFoundError(f"allowlisted source is missing: {relative_text}")
    candidates = [source] if source.is_file() else [path for path in source.rglob("*") if path.is_file()]
    for path in candidates:
        item_relative = path.relative_to(source_root)
        if excluded(item_relative):
            continue
        if path.is_symlink():
            raise ValueError(f"symlink is not allowed in public staging: {item_relative}")
        target = destination / item_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def scan_tree(destination: Path) -> list[str]:
    errors: list[str] = []
    for path in destination.rglob("*"):
        relative = path.relative_to(destination)
        if any(part in EXCLUDED_COMPONENTS for part in relative.parts):
            errors.append(f"excluded path present: {relative}")
        if path.is_file() and relative.as_posix() in PRIVATE_RELATIVE_PATHS:
            errors.append(f"private config present: {relative}")
        if not path.is_file():
            continue
        if path.suffix.lower() in EXCLUDED_SUFFIXES and not relative.as_posix().startswith(PUBLIC_ASSET_PREFIXES):
            errors.append(f"excluded payload present: {relative}")
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for token in FORBIDDEN_TEXT:
            if token in text:
                errors.append(f"forbidden text in {relative}: {token}")
    return errors


def write_export_manifest(destination: Path) -> Path:
    records = []
    for path in sorted(item for item in destination.rglob("*") if item.is_file()):
        relative = path.relative_to(destination).as_posix()
        records.append(
            {
                "path": relative,
                "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
    document = {
        "contract_set": "montage-cross-platform-contract-1",
        "file_count": len(records),
        "files": records,
    }
    output = destination / "SOURCE_EXPORT.json"
    output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return output


def export(source_root: Path, destination: Path, allowlist: Path) -> Path:
    source_root = source_root.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    destination.mkdir(parents=True)
    try:
        for relative in read_allowlist(allowlist):
            copy_entry(source_root, destination, relative)
        errors = scan_tree(destination)
        if errors:
            raise ValueError("public staging scan failed:\n" + "\n".join(errors))
        return write_export_manifest(destination)
    except Exception:
        shutil.rmtree(destination)
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--allowlist", type=Path, default=DEFAULT_ALLOWLIST)
    args = parser.parse_args()
    manifest = export(args.source, args.destination, args.allowlist)
    print(manifest.parent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
