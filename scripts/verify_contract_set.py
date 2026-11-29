#!/usr/bin/env python3
"""Verify the frozen Mac/Windows contract-set manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "contracts" / "CONTRACT_SET.json"


def verify(manifest_path: Path = DEFAULT_MANIFEST, root: Path = ROOT) -> list[str]:
    document = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    if document.get("contract_set") != "montage-cross-platform-contract-1":
        errors.append("unknown contract_set")
    if document.get("status") != "frozen":
        errors.append("contract set is not frozen")
    files = document.get("files")
    if not isinstance(files, list) or not files:
        return errors + ["files must be a non-empty list"]

    seen: set[str] = set()
    for record in files:
        if not isinstance(record, dict) or set(record) != {"path", "sha256"}:
            errors.append("each file record must contain only path and sha256")
            continue
        relative = record["path"]
        expected = record["sha256"]
        if not isinstance(relative, str) or relative.startswith("/") or ".." in Path(relative).parts:
            errors.append(f"invalid relative path: {relative!r}")
            continue
        if relative in seen:
            errors.append(f"duplicate path: {relative}")
            continue
        seen.add(relative)
        path = root / relative
        if not path.is_file():
            errors.append(f"missing file: {relative}")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            errors.append(f"hash mismatch: {relative}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    errors = verify(args.manifest.resolve(), args.root.resolve())
    if errors:
        for error in errors:
            print(error)
        return 1
    print("montage-cross-platform-contract-1: verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
