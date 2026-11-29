#!/usr/bin/env python3
"""Verify and import a Windows Native Video delivery without modifying its DB."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from typing import Any
import uuid
import zipfile

try:
    from scripts.native_video_v9_readonly import (
        build_summary,
        open_readonly,
        sha256_file,
    )
except ModuleNotFoundError:
    from native_video_v9_readonly import (
        build_summary,
        open_readonly,
        sha256_file,
    )

try:
    from scripts.native_video_retrieval_v1_validate import (
        RetrievalValidationError,
        validate_retrieval_database,
        validate_retrieval_selftest,
    )
except ModuleNotFoundError:
    from native_video_retrieval_v1_validate import (
        RetrievalValidationError,
        validate_retrieval_database,
        validate_retrieval_selftest,
    )

try:
    from scripts.native_video_retrieval_v2 import (
        RetrievalV2DeliveryError,
        load_retrieval_v2_contract,
        validate_retrieval_v2_delivery_path,
    )
except ModuleNotFoundError:
    from native_video_retrieval_v2 import (
        RetrievalV2DeliveryError,
        load_retrieval_v2_contract,
        validate_retrieval_v2_delivery_path,
    )


DELIVERY_REQUIRED = {
    "CHECKSUMS.sha256",
    "DELIVERY_LOCK.json",
    "FINAL_ACCEPTANCE_SUMMARY.json",
    "IMPORT_MANIFEST.json",
    "semantic-index.sqlite",
}
RETRIEVAL_V1_MARKERS = {
    "RETRIEVAL_CONTRACT.json",
    "RETRIEVAL_SELFTEST.json",
}
RETRIEVAL_MARKERS = RETRIEVAL_V1_MARKERS
RETRIEVAL_V2_MARKERS = {
    "RETRIEVAL_V2_CONTRACT.json",
    "RETRIEVAL_V2_BUILD_SUMMARY.json",
}
RETRIEVAL_REQUIRED = {
    "DATABASE_DICTIONARY.md",
    "DATABASE_SCHEMA.sql",
    "RETRIEVAL_CONTRACT.json",
    "RETRIEVAL_SELFTEST.json",
    "RETRIEVAL_V1_FROZEN_CONTRACT.md",
    "RETRIEVAL_V1_SCHEMA.sql",
}
RETRIEVAL_V1_SUPPORT_FILES = {
    "RETRIEVAL_V1_FROZEN_CONTRACT.md",
    "RETRIEVAL_V1_SCHEMA.sql",
}
RETRIEVAL_V2_CONTRACT_NAMES = {
    "RETRIEVAL_V2_CONTRACT.json",
    "retrieval_v2_contract.json",
    "contract.json",
}
RETRIEVAL_V2_DATABASE_NAME = "semantic-index.sqlite"
FORBIDDEN_SUFFIXES = {
    ".bin",
    ".jpeg",
    ".jpg",
    ".m4v",
    ".mov",
    ".mp4",
    ".mxf",
    ".npy",
    ".png",
    ".safetensors",
}
MAX_ARCHIVE_ENTRIES = 512
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 16 * 1024**3
CHECKSUM_PATTERN = re.compile(r"^([0-9a-fA-F]{64})[ \t]+[*]?(.+)$")


def _retrieval_named(path: str) -> bool:
    """Treat retrieval-named sidecars as protocol markers, not free extras."""
    return "retrieval" in PurePosixPath(path).name.casefold()


def _reject_unsupported_retrieval_markers(paths: set[str]) -> None:
    """Reject v2/unknown retrieval markers before generic or v1 import gates.

    The positive v2 route is intentionally absent at this stage.  A complete
    v2 marker pair therefore remains unsupported, while a partial pair or any
    v1/v2/unknown combination is reported as a mixed or partial delivery.
    """
    top_level = {
        path
        for path in paths
        if len(PurePosixPath(path).parts) == 1
    }
    v1_folded = {path.casefold() for path in RETRIEVAL_V1_MARKERS}
    v2_folded = {path.casefold() for path in RETRIEVAL_V2_MARKERS}
    v1_like = {
        path for path in top_level if path.casefold() in v1_folded
    }
    exact_v1 = top_level & RETRIEVAL_V1_MARKERS
    v2_paths = {
        path for path in top_level if path.casefold() in v2_folded
    }
    exact_v1_support = top_level & RETRIEVAL_V1_SUPPORT_FILES
    retrieval_named = {path for path in paths if _retrieval_named(path)}
    unknown = retrieval_named - exact_v1 - v2_paths - exact_v1_support

    v2_names = {path.casefold() for path in v2_paths}
    v2_partial = bool(v2_paths) and v2_names != v2_folded
    orphaned_v1_support = bool(exact_v1_support) and not v1_like

    if (
        v2_partial
        or orphaned_v1_support
        or (v1_like and (v2_paths or unknown))
        or (v2_paths and unknown)
    ):
        raise RuntimeError(
            "mixed/partial retrieval markers: "
            f"v1={sorted(v1_like)}, "
            f"v2={sorted(v2_paths)}, "
            f"unknown={sorted(unknown)}"
        )
    if v2_paths:
        raise RuntimeError(
            "unsupported-v2: retrieval v2 markers are present but the "
            f"v2 import route is disabled: {sorted(v2_paths)}"
        )
    if unknown:
        raise RuntimeError(
            "unsupported-v2: unknown retrieval marker(s) are not accepted: "
            f"{sorted(unknown)}"
        )


def read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"{path.name} must contain a JSON object")
    return payload


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def safe_relative_path(value: str) -> PurePosixPath:
    if not value or "\\" in value or "\x00" in value:
        raise RuntimeError(f"unsafe delivery path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise RuntimeError(f"unsafe delivery path: {value!r}")
    return path


def parse_checksums(text: str) -> dict[str, str]:
    checksums: dict[str, str] = {}
    folded: set[str] = set()
    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        match = CHECKSUM_PATTERN.fullmatch(raw_line)
        if not match:
            raise RuntimeError("invalid CHECKSUMS.sha256 line")
        digest, relative = match.groups()
        normalized = safe_relative_path(relative).as_posix()
        key = normalized.casefold()
        if key in folded:
            raise RuntimeError(f"duplicate checksum path: {normalized}")
        folded.add(key)
        checksums[normalized] = digest.lower()
    if not checksums:
        raise RuntimeError("CHECKSUMS.sha256 is empty")
    return checksums


def validated_zip_members(
    archive: zipfile.ZipFile,
) -> dict[str, zipfile.ZipInfo]:
    files: dict[str, zipfile.ZipInfo] = {}
    folded: set[str] = set()
    total_size = 0
    for info in archive.infolist():
        name = info.filename.rstrip("/")
        if not name:
            continue
        normalized = safe_relative_path(name).as_posix()
        key = normalized.casefold()
        if key in folded:
            raise RuntimeError(f"duplicate archive path: {normalized}")
        folded.add(key)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            raise RuntimeError(f"archive symlink is forbidden: {normalized}")
        if info.flag_bits & 0x1:
            raise RuntimeError(f"encrypted archive entry is forbidden: {normalized}")
        if info.is_dir():
            continue
        total_size += info.file_size
        files[normalized] = info
    if len(files) > MAX_ARCHIVE_ENTRIES:
        raise RuntimeError("archive contains too many files")
    if total_size > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise RuntimeError("archive uncompressed size exceeds the safety limit")
    return files


def stream_sha256(handle: Any) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def verify_zip_checksums(
    archive: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
) -> dict[str, str]:
    checksum_info = members.get("CHECKSUMS.sha256")
    if checksum_info is None:
        raise RuntimeError("archive is missing CHECKSUMS.sha256")
    checksums = parse_checksums(
        archive.read(checksum_info).decode("utf-8-sig")
    )
    expected_files = set(members) - {"CHECKSUMS.sha256"}
    if set(checksums) != expected_files:
        missing = sorted(expected_files - set(checksums))
        extra = sorted(set(checksums) - expected_files)
        raise RuntimeError(
            f"checksum inventory mismatch: missing={missing}, extra={extra}"
        )
    for relative, expected in checksums.items():
        with archive.open(members[relative]) as handle:
            actual = stream_sha256(handle)
        if actual != expected:
            raise RuntimeError(f"archive SHA-256 mismatch: {relative}")
    return checksums


def extract_validated_zip(source: Path, destination: Path) -> None:
    with zipfile.ZipFile(source) as archive:
        members = validated_zip_members(archive)
        for relative, info in members.items():
            target = destination.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as reader, target.open("wb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)


def prepare_delivery(source: Path, temporary_root: Path) -> Path:
    source = source.expanduser().resolve(strict=True)
    if source.is_dir():
        return source
    if not zipfile.is_zipfile(source):
        raise RuntimeError("delivery source must be a directory or ZIP archive")

    with zipfile.ZipFile(source) as outer:
        members = validated_zip_members(outer)
        if DELIVERY_REQUIRED.issubset(members):
            _reject_unsupported_retrieval_markers(set(members))
            verify_zip_checksums(outer, members)
            delivery_root = temporary_root / "delivery"
            delivery_root.mkdir()
            extract_validated_zip(source, delivery_root)
            return delivery_root

        nested_name = "SEMANTIC_DATABASE_DELIVERY.zip"
        nested_info = members.get(nested_name)
        if nested_info is None:
            _reject_unsupported_retrieval_markers(set(members))
            raise RuntimeError(
                "ZIP is neither a delivery nor a development handoff"
            )
        outer_checksums = verify_zip_checksums(outer, members)
        nested_path = temporary_root / nested_name
        with outer.open(nested_info) as reader, nested_path.open("wb") as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
        if sha256_file(nested_path) != outer_checksums[nested_name]:
            raise RuntimeError("nested delivery ZIP SHA-256 mismatch")

    delivery_root = temporary_root / "delivery"
    delivery_root.mkdir()
    with zipfile.ZipFile(nested_path) as nested:
        nested_members = validated_zip_members(nested)
        _reject_unsupported_retrieval_markers(set(nested_members))
        if not DELIVERY_REQUIRED.issubset(nested_members):
            raise RuntimeError("nested ZIP is missing required delivery files")
        verify_zip_checksums(nested, nested_members)
    extract_validated_zip(nested_path, delivery_root)
    return delivery_root


def verify_delivery(directory: Path) -> dict[str, Any]:
    root = directory.expanduser().resolve(strict=True)
    actual_files: dict[str, Path] = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"delivery symlink is forbidden: {path}")
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            safe_relative_path(relative)
            if relative.casefold() in {
                item.casefold() for item in actual_files
            }:
                raise RuntimeError(f"case-colliding delivery path: {relative}")
            actual_files[relative] = path

    _reject_unsupported_retrieval_markers(set(actual_files))

    missing = sorted(DELIVERY_REQUIRED - set(actual_files))
    if missing:
        raise RuntimeError(f"delivery is missing required files: {missing}")
    checksums = parse_checksums(
        actual_files["CHECKSUMS.sha256"].read_text(encoding="utf-8-sig")
    )
    expected_checksum_files = set(actual_files) - {"CHECKSUMS.sha256"}
    if set(checksums) != expected_checksum_files:
        raise RuntimeError("delivery checksum inventory does not match files")
    for relative, expected in checksums.items():
        if sha256_file(actual_files[relative]) != expected:
            raise RuntimeError(f"delivery SHA-256 mismatch: {relative}")

    manifest = read_json(actual_files["IMPORT_MANIFEST.json"])
    manifest_entries = manifest.get("files")
    if not isinstance(manifest_entries, list):
        raise RuntimeError("IMPORT_MANIFEST files must be an array")
    expected_manifest_files = set(actual_files) - {
        "CHECKSUMS.sha256",
        "IMPORT_MANIFEST.json",
    }
    listed: set[str] = set()
    for entry in manifest_entries:
        if not isinstance(entry, dict):
            raise RuntimeError("invalid IMPORT_MANIFEST file entry")
        relative = safe_relative_path(str(entry.get("path", ""))).as_posix()
        if relative in listed:
            raise RuntimeError(f"duplicate manifest path: {relative}")
        listed.add(relative)
        path = actual_files.get(relative)
        if path is None:
            raise RuntimeError(f"manifest file is missing: {relative}")
        if path.stat().st_size != int(entry.get("bytes", -1)):
            raise RuntimeError(f"manifest size mismatch: {relative}")
        if sha256_file(path) != str(entry.get("sha256", "")).lower():
            raise RuntimeError(f"manifest SHA-256 mismatch: {relative}")
    if listed != expected_manifest_files:
        raise RuntimeError("manifest inventory does not match delivery files")

    database_name = str(manifest.get("database_file", ""))
    if database_name != "semantic-index.sqlite":
        raise RuntimeError("unsupported delivery database filename")
    database = actual_files[database_name]
    database_sha = sha256_file(database)
    if database_sha != str(manifest.get("database_sha256", "")).lower():
        raise RuntimeError("database SHA-256 does not match manifest")

    lock = read_json(actual_files["DELIVERY_LOCK.json"])
    if lock.get("immutable_delivery") is not True:
        raise RuntimeError("delivery lock is not immutable")
    if str(lock.get("database_sha256", "")).lower() != database_sha:
        raise RuntimeError("delivery lock database SHA-256 mismatch")

    acceptance = read_json(actual_files["FINAL_ACCEPTANCE_SUMMARY.json"])
    acceptance_sha = str(
        acceptance.get("database_sha256")
        or acceptance.get("semantic_database_sha256")
        or ""
    ).lower()
    if acceptance_sha != database_sha:
        raise RuntimeError("acceptance database SHA-256 mismatch")

    summary = build_summary(database, database_sha)
    if summary["integrity_check"] != "ok" or summary["foreign_key_errors"]:
        raise RuntimeError("SQLite integrity or foreign-key check failed")
    automatic_verified = sum(
        int(row["count"])
        for row in summary["status_counts"]
        if row["semantic_status"] == "verified"
    )
    if automatic_verified:
        raise RuntimeError("delivery contains automatic verified indexes")

    with closing(open_readonly(database)) as connection:
        missing_source_sha = connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_indexes
            WHERE is_current=1 AND (
                source_sha256 IS NULL
                OR length(source_sha256) != 64
                OR lower(source_sha256) GLOB '*[^0-9a-f]*'
            )
            """
        ).fetchone()[0]
    if missing_source_sha:
        raise RuntimeError("delivery contains missing or invalid source SHA-256")

    retrieval_summary: dict[str, Any] | None = None
    if RETRIEVAL_MARKERS & set(actual_files):
        retrieval_missing = sorted(RETRIEVAL_REQUIRED - set(actual_files))
        if retrieval_missing:
            raise RuntimeError(
                f"retrieval delivery is missing required files: {retrieval_missing}"
            )
        try:
            retrieval_summary = validate_retrieval_database(
                database,
                contract_path=actual_files["RETRIEVAL_CONTRACT.json"],
                expected_database_sha256=database_sha,
            )
            validate_retrieval_selftest(
                actual_files["RETRIEVAL_SELFTEST.json"],
                database_sha256=database_sha,
                build_id=str(retrieval_summary["build_id"]),
                model_key=str(retrieval_summary["model_key"]),
            )
        except RetrievalValidationError as exc:
            raise RuntimeError(f"retrieval v1 validation failed: {exc}") from exc

    forbidden = sorted(
        relative
        for relative in actual_files
        if Path(relative).suffix.lower() in FORBIDDEN_SUFFIXES
    )
    if forbidden:
        raise RuntimeError(f"delivery contains forbidden media/model files: {forbidden}")

    result = {
        "delivery_root": str(root),
        "database_path": str(database),
        "database_sha256": database_sha,
        "project_id": str(manifest.get("project_id") or lock.get("project_id") or ""),
        "project_name": str(manifest.get("project_name") or "native-video"),
        "delivery_version": int(manifest.get("delivery_version") or 1),
        "current_index_count": summary["current_index_count"],
        "current_segment_count": summary["current_segment_count"],
        "automatic_verified_count": automatic_verified,
        "manifest_file_count": len(manifest_entries),
    }
    if retrieval_summary is not None:
        result.update(
            {
                "retrieval_contract_version": retrieval_summary["contract_version"],
                "retrieval_build_id": retrieval_summary["build_id"],
                "retrieval_model_key": retrieval_summary["model_key"],
                "retrieval_model_id": retrieval_summary["model_id"],
                "retrieval_model_revision": retrieval_summary["model_revision"],
                "retrieval_embedding_dim": retrieval_summary["embedding_dim"],
                "retrieval_embedded_segment_count": retrieval_summary[
                    "embedded_segment_count"
                ],
            }
        )
    return result


def safe_slug(value: str) -> str:
    slug = "".join(
        character.lower() if character.isalnum() else "-"
        for character in value
    )
    return "-".join(part for part in slug.split("-") if part)[:80] or "native-video"


def find_existing_database(database_root: Path, expected_sha: str) -> Path | None:
    if not database_root.exists():
        return None
    for candidate in sorted(database_root.rglob("*.sqlite")):
        if (
            candidate.is_file()
            and not candidate.is_symlink()
            and sha256_file(candidate) == expected_sha
        ):
            build_summary(candidate, expected_sha)
            return candidate.resolve()
    return None


def _v2_delivery_inventory(root: Path) -> dict[str, Path]:
    """Return a symlink-free, case-collision-free v2 delivery inventory."""

    actual_files: dict[str, Path] = {}
    folded: set[str] = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"v2 delivery symlink is forbidden: {path}")
        if not path.is_file():
            continue
        relative = safe_relative_path(path.relative_to(root).as_posix()).as_posix()
        key = relative.casefold()
        if key in folded:
            raise RuntimeError(f"case-colliding v2 delivery path: {relative}")
        folded.add(key)
        actual_files[relative] = path
    return actual_files


def _validate_v2_delivery_layout(paths: set[str]) -> tuple[str, str]:
    """Validate the small, explicit v2 directory/ZIP envelope.

    The v2 producer envelope is not treated as a Windows delivery manifest.
    This route accepts exactly one top-level external v2 contract and the
    authoritative SQLite filename.  Any v1 retrieval marker is rejected
    before the v2 validator or an install copy is reached.
    """

    basenames = {PurePosixPath(path).name for path in paths}
    v1_names = {
        *RETRIEVAL_V1_MARKERS,
        *RETRIEVAL_V1_SUPPORT_FILES,
    }
    v1_paths = sorted(
        name for name in basenames if name.casefold() in {
            item.casefold() for item in v1_names
        }
    )
    if v1_paths:
        raise RuntimeError(
            "v2 delivery cannot mix v1 retrieval markers: "
            f"{v1_paths}"
        )

    retrieval_markers = sorted(
        path for path in paths if _retrieval_named(path)
    )
    allowed_contract_names = {
        name.casefold() for name in RETRIEVAL_V2_CONTRACT_NAMES
    }
    unknown_markers = sorted(
        path
        for path in retrieval_markers
        if PurePosixPath(path).name.casefold() not in allowed_contract_names
    )
    if unknown_markers:
        raise RuntimeError(
            "v2 delivery contains unsupported retrieval marker(s): "
            f"{unknown_markers}"
        )

    contract_paths = sorted(
        path
        for path in paths
        if len(PurePosixPath(path).parts) == 1
        and PurePosixPath(path).name.casefold() in allowed_contract_names
    )
    if len(contract_paths) != 1:
        raise RuntimeError(
            "v2 delivery must contain exactly one top-level external contract"
        )
    database_path = RETRIEVAL_V2_DATABASE_NAME
    expected = {contract_paths[0], database_path}
    if database_path not in paths:
        raise RuntimeError(
            f"v2 delivery is missing {RETRIEVAL_V2_DATABASE_NAME}"
        )
    extras = sorted(paths - expected)
    if extras:
        raise RuntimeError(
            "v2 delivery envelope contains unsupported files: "
            f"{extras}"
        )
    return contract_paths[0], database_path


def _prepare_v2_delivery(source: Path, temporary_root: Path) -> Path:
    """Prepare a generic v2 directory or safe ZIP in a temporary root."""

    supplied = source.expanduser()
    if supplied.is_symlink():
        raise RuntimeError("v2 delivery source must not be a symlink")
    resolved = supplied.resolve(strict=True)
    if resolved.is_dir():
        _validate_v2_delivery_layout(set(_v2_delivery_inventory(resolved)))
        return resolved
    if not resolved.is_file() or not zipfile.is_zipfile(resolved):
        raise RuntimeError("v2 delivery source must be a directory or ZIP archive")

    with zipfile.ZipFile(resolved) as archive:
        members = validated_zip_members(archive)
        _validate_v2_delivery_layout(set(members))
    delivery_root = temporary_root / "retrieval-v2-delivery"
    delivery_root.mkdir()
    extract_validated_zip(resolved, delivery_root)
    _validate_v2_delivery_layout(set(_v2_delivery_inventory(delivery_root)))
    return delivery_root


def _validate_v2_delivery_root(
    delivery_root: Path,
) -> tuple[dict[str, Any], dict[str, Any], Path, Path, str]:
    """Validate a v2 root before install and return its authoritative metadata."""

    inventory = _v2_delivery_inventory(delivery_root)
    contract_name, database_name = _validate_v2_delivery_layout(set(inventory))
    contract_path = inventory[contract_name].resolve(strict=True)
    database_path = inventory[database_name].resolve(strict=True)

    # Load the strict external contract first.  The delivery validator then
    # repeats the contract gate and validates the immutable SQLite contents.
    contract = load_retrieval_v2_contract(contract_path)
    verification = validate_retrieval_v2_delivery_path(
        delivery_root,
        contract_path=contract_path,
        database_path=database_path,
    )
    contract_sha = str(contract["retrieval_contract_sha256"])
    return contract, verification, contract_path, database_path, contract_sha


def _v2_capabilities(verification: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_search": bool(verification["candidate_search"]),
        "auto_edit": bool(verification["auto_edit"]),
        "auto_edit_eligible": bool(verification["auto_edit_eligible"]),
        "index_status": verification["index_status"],
        "frozen_retrieval_v1_compatible": bool(
            verification["frozen_retrieval_v1_compatible"]
        ),
    }


def _v2_receipt(
    verification: dict[str, Any],
    contract: dict[str, Any],
    installed_database: Path,
    *,
    reused: bool,
    activated: bool,
) -> dict[str, Any]:
    capabilities = _v2_capabilities(verification)
    database_sha = str(verification["database_sha256"])
    base_database_sha = str(verification["base_database_sha256"])
    build_id = str(verification["build_id"])
    v2 = {
        "format": str(verification["format"]),
        "review_mode": verification["review_mode"],
        "capabilities": capabilities,
        "coverage": verification["coverage"],
        "build_id": build_id,
        "base_database_sha256": base_database_sha,
        "database_sha256": database_sha,
        "retrieval_contract_sha256": contract["retrieval_contract_sha256"],
    }
    return {
        "format": "native-video-retrieval-import-result-2",
        "status": "accepted",
        "state": "ready",
        "database_path": str(installed_database),
        "database_sha256": database_sha,
        "base_database_sha256": base_database_sha,
        "build_id": build_id,
        "retrieval_contract_sha256": contract["retrieval_contract_sha256"],
        "review_mode": verification["review_mode"],
        "capabilities": capabilities,
        "coverage": verification["coverage"],
        "recall_only": True,
        "editing_authorized": False,
        "reused_existing_database": reused,
        "activated": activated,
        "v2": v2,
    }


def inspect_retrieval_v2_source(source: Path) -> dict[str, Any]:
    """Validate the same directory/ZIP envelope without installing or activating."""
    with tempfile.TemporaryDirectory(prefix="native-video-retrieval-v2-inspect-") as temporary:
        root = _prepare_v2_delivery(source, Path(temporary))
        contract, verification, _, database, _ = _validate_v2_delivery_root(root)
        result = _v2_receipt(verification, contract, database, reused=False, activated=False)
        # ZIP paths are temporary; never expose one as an installed database.
        result.pop("database_path")
        return {**result, "source_path": str(source.resolve()), "database_installed": False}


def retrieval_v2_active_payload(result: dict[str, Any]) -> dict[str, Any]:
    """The unchanged producer/consumer active-pointer format."""
    return {
        "format": "native-video-retrieval-v2-active-database-1",
        "database_path": result["database_path"],
        "database_sha256": result["database_sha256"],
        "base_database_sha256": result["base_database_sha256"],
        "build_id": result["build_id"],
        "review_mode": result["review_mode"],
        "capabilities": result["capabilities"],
        "recall_only": True,
        "editing_authorized": False,
    }


def import_retrieval_v2_delivery(
    source: Path,
    database_root: Path,
    *,
    active_config: Path | None = None,
    activate: bool = False,
) -> dict[str, Any]:
    """Import one explicit Retrieval v2 directory/ZIP as a read-only snapshot.

    This is deliberately separate from :func:`import_delivery`: it does not
    accept the v1 delivery manifest, does not fall back to v1 validation, and
    never enables editing authorization.  The generic envelope is exactly:
    ``RETRIEVAL_V2_CONTRACT.json`` (or one validator-supported contract alias)
    plus ``semantic-index.sqlite`` at the archive/directory root.
    """

    if activate and active_config is None:
        raise ValueError("active_config is required when activate is true")

    with tempfile.TemporaryDirectory(prefix="native-video-retrieval-v2-import-") as temporary:
        delivery_root = _prepare_v2_delivery(source, Path(temporary))
        contract, verification, contract_path, database_path, contract_sha = (
            _validate_v2_delivery_root(delivery_root)
        )
        active_target: Path | None = None
        if activate:
            active_target = active_config.expanduser().resolve()
            original_source = source.expanduser().resolve(strict=True)
            if active_target == original_source or (
                original_source.is_dir()
                and active_target.is_relative_to(original_source)
            ):
                raise ValueError("v2 active config must not replace source delivery data")
        source_database_state = (
            database_path.stat().st_size,
            str(verification["database_sha256"]),
        )

        database_root = database_root.expanduser().resolve()
        database_root.mkdir(parents=True, exist_ok=True)
        directory_name = (
            f"retrieval-v2-{safe_slug(str(verification['build_id']))}"
            f"-{contract_sha[:12]}-{str(verification['database_sha256'])[:12]}"
        )
        destination = database_root / directory_name
        if active_target is not None and active_target.is_relative_to(destination):
            raise ValueError("v2 active config must not replace installed delivery data")
        reused = destination.exists()

        if reused:
            if destination.is_symlink() or not destination.is_dir():
                raise FileExistsError(f"v2 import destination exists: {destination}")
            existing_inventory = _v2_delivery_inventory(destination)
            existing_contract_name, existing_database_name = (
                _validate_v2_delivery_layout(set(existing_inventory))
            )
            existing_contract = load_retrieval_v2_contract(
                existing_inventory[existing_contract_name]
            )
            if existing_contract["retrieval_contract_sha256"] != contract_sha:
                raise RuntimeError(
                    "existing v2 import has a different external contract"
                )
            installed_database = existing_inventory[existing_database_name]
            if installed_database.stat().st_mode & 0o222:
                raise RuntimeError("existing v2 database is not read-only")
            installed_verification = validate_retrieval_v2_delivery_path(
                destination,
                contract_path=existing_inventory[existing_contract_name],
                database_path=installed_database,
                expected_database_sha256=str(verification["database_sha256"]),
            )
        else:
            staging = database_root / f".{directory_name}.{uuid.uuid4().hex}.tmp"
            try:
                staging.mkdir()
                staged_contract = staging / "RETRIEVAL_V2_CONTRACT.json"
                staged_database = staging / RETRIEVAL_V2_DATABASE_NAME
                shutil.copy2(contract_path, staged_contract)
                shutil.copy2(database_path, staged_database)
                os.chmod(staged_contract, 0o444)
                os.chmod(staged_database, 0o444)

                if (
                    database_path.stat().st_size,
                    sha256_file(database_path),
                ) != source_database_state:
                    raise RetrievalV2DeliveryError(
                        "v2 source database changed during import"
                    )
                validate_retrieval_v2_delivery_path(
                    staging,
                    contract_path=staged_contract,
                    database_path=staged_database,
                    expected_database_sha256=str(verification["database_sha256"]),
                )
                staging.rename(destination)
            except Exception:
                if staging.exists():
                    shutil.rmtree(staging)
                raise

            installed_database = destination / RETRIEVAL_V2_DATABASE_NAME
            installed_verification = validate_retrieval_v2_delivery_path(
                destination,
                contract_path=destination / "RETRIEVAL_V2_CONTRACT.json",
                database_path=installed_database,
                expected_database_sha256=str(verification["database_sha256"]),
            )

        result = _v2_receipt(
            installed_verification,
            contract,
            installed_database,
            reused=reused,
            activated=bool(activate),
        )
        if activate:
            atomic_write_json(active_target, retrieval_v2_active_payload(result))
        return result


# Keep a short explicit alias for callers that name the route by version.
import_delivery_v2 = import_retrieval_v2_delivery


def import_delivery(
    source: Path,
    database_root: Path,
    *,
    active_config: Path | None = None,
    activate: bool = False,
) -> dict[str, Any]:
    database_root = database_root.expanduser().resolve()
    database_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="native-video-import-") as temporary:
        delivery_root = prepare_delivery(source, Path(temporary))
        _reject_unsupported_retrieval_markers(
            {
                path.relative_to(delivery_root).as_posix()
                for path in delivery_root.rglob("*")
                if path.is_file() or path.is_symlink()
            }
        )
        verification = verify_delivery(delivery_root)
        database_sha = verification["database_sha256"]
        installed_database = find_existing_database(database_root, database_sha)
        reused = installed_database is not None
        if installed_database is None:
            directory_name = (
                f"{safe_slug(verification['project_name'])}"
                f"-v{verification['delivery_version']:03d}"
                f"-{database_sha[:12]}"
            )
            destination = database_root / directory_name
            if destination.exists():
                raise FileExistsError(f"import destination exists: {destination}")
            staging = database_root / f".{directory_name}.{uuid.uuid4().hex}.tmp"
            try:
                shutil.copytree(delivery_root, staging)
                installed_database = staging / "semantic-index.sqlite"
                if sha256_file(installed_database) != database_sha:
                    raise RuntimeError("database changed during import copy")
                os.chmod(installed_database, 0o444)
                staging.replace(destination)
                installed_database = destination / "semantic-index.sqlite"
            except Exception:
                if staging.exists():
                    shutil.rmtree(staging)
                raise

        result = {
            "format": "native-video-mac-import-result-1",
            "database_path": str(installed_database),
            "database_sha256": database_sha,
            "reused_existing_database": reused,
            "activated": bool(activate),
            "current_index_count": verification["current_index_count"],
            "current_segment_count": verification["current_segment_count"],
            "automatic_verified_count": verification["automatic_verified_count"],
            "project_id": verification["project_id"],
            "delivery_version": verification["delivery_version"],
        }
        for key in (
            "retrieval_contract_version",
            "retrieval_build_id",
            "retrieval_model_key",
            "retrieval_model_id",
            "retrieval_model_revision",
            "retrieval_embedding_dim",
            "retrieval_embedded_segment_count",
        ):
            if key in verification:
                result[key] = verification[key]
        if activate:
            if active_config is None:
                raise ValueError("active_config is required when activate is true")
            active_payload = {
                "format": "native-video-active-database-1",
                "database_path": str(installed_database),
                "database_sha256": database_sha,
            }
            if "retrieval_contract_version" in result:
                active_payload.update(
                    {
                        "retrieval_contract_version": result[
                            "retrieval_contract_version"
                        ],
                        "retrieval_model_key": result["retrieval_model_key"],
                    }
                )
            atomic_write_json(active_config.expanduser().resolve(), active_payload)
        return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--database-root", required=True, type=Path)
    parser.add_argument("--active-config", type=Path)
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument(
        "--retrieval-v2",
        action="store_true",
        help="use the explicit immutable Retrieval v2 directory/ZIP route",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.retrieval_v2:
            result = import_retrieval_v2_delivery(
                args.source,
                args.database_root,
                active_config=args.active_config,
                activate=args.activate,
            )
        else:
            result = import_delivery(
                args.source,
                args.database_root,
                active_config=args.active_config,
                activate=args.activate,
            )
        if args.receipt:
            atomic_write_json(args.receipt.expanduser().resolve(), result)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    except (
        FileExistsError,
        OSError,
        RuntimeError,
        ValueError,
        zipfile.BadZipFile,
        sqlite3.Error,
        json.JSONDecodeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
