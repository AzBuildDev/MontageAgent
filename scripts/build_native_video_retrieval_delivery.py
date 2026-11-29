"""Build an immutable Retrieval v1 delivery from an accepted SQLite index.

This module packages an already-built production retrieval database.  It does
not download or execute models and it never promotes a failed or structural
fake-vector build to ``accepted``.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat as stat_module
import subprocess
import sys
import tempfile
from typing import Any, Mapping
import uuid
import zipfile

try:
    from scripts.build_native_video_retrieval_index import (
        _extension_content_sha256,
        _schema_object_inventory,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from scripts.native_video_migrations import sha256_file
    from scripts.native_video_retrieval_contract import (
        MODEL_CONTRACT_FIELDS,
        RETRIEVAL_CONTRACT_VERSION,
        base_content_sha256,
        build_receipt_sha256,
        canonical_json,
        decode_float16_le,
        freeze_model_contract,
        parsed_outputs_sha256,
        strict_json_object,
        verify_retrieval_schema,
    )
    from scripts.native_video_retrieval_documents import read_json_object
except ModuleNotFoundError:
    from build_native_video_retrieval_index import (
        _extension_content_sha256,
        _schema_object_inventory,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from native_video_migrations import sha256_file
    from native_video_retrieval_contract import (
        MODEL_CONTRACT_FIELDS,
        RETRIEVAL_CONTRACT_VERSION,
        base_content_sha256,
        build_receipt_sha256,
        canonical_json,
        decode_float16_le,
        freeze_model_contract,
        parsed_outputs_sha256,
        strict_json_object,
        verify_retrieval_schema,
    )
    from native_video_retrieval_documents import read_json_object


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-journal", "-shm")
DATABASE_FILE = "semantic-index.sqlite"
DELIVERY_FILES = frozenset(
    {
        DATABASE_FILE,
        "IMPORT_MANIFEST.json",
        "CHECKSUMS.sha256",
        "DELIVERY_LOCK.json",
        "FINAL_ACCEPTANCE_SUMMARY.json",
        "RETRIEVAL_CONTRACT.json",
        "RETRIEVAL_SELFTEST.json",
        "DATABASE_SCHEMA.sql",
        "DATABASE_DICTIONARY.md",
        "RETRIEVAL_V1_SCHEMA.sql",
        "RETRIEVAL_V1_FROZEN_CONTRACT.md",
    }
)
MANIFEST_EXCLUSIONS = frozenset({"IMPORT_MANIFEST.json", "CHECKSUMS.sha256"})
FORBIDDEN_SUFFIXES = frozenset(
    {
        ".bin",
        ".jpeg",
        ".jpg",
        ".m4v",
        ".mov",
        ".mp4",
        ".mxf",
        ".npy",
        ".png",
        ".pyc",
        ".safetensors",
    }
)
FORBIDDEN_PATH_PARTS = frozenset(
    {"__pycache__", ".cache", "cache", "models", "model-cache"}
)
VALIDATION_GATES: dict[str, Any] = {
    "automatic_verified_count": 0,
    "foreign_key_errors": 0,
    "integrity_check": "ok",
    "source_video_mismatch_count": 0,
    "stale_embedding_count": 0,
    "technical_failure_embedding_count": 0,
    "vector_validation_errors": 0,
}
PRODUCTION_VALIDATION_MARKERS: dict[str, bool] = {
    "accepted": True,
    "fake_vectors": False,
    "non_production": False,
    "pixel_replay_verified": True,
    "production_vectors": True,
    "structural_pass": True,
}
AUTHORITY_FILES = {
    "DATABASE_SCHEMA.sql": (
        WORKSPACE_ROOT / "docs" / "native-video-v9-r2" / "DATABASE_SCHEMA.sql",
        "eb166328fd7892b3e74443275817d2f1a545ff2b87ec8594f0e29a0e6f60973e",
    ),
    "DATABASE_DICTIONARY.md": (
        WORKSPACE_ROOT
        / "docs"
        / "native-video-v9-r2"
        / "DATABASE_DICTIONARY.md",
        "fe980738ab582852ac3506e3022a20a4cf772c750d03b4fc9e7db71c263bf7c6",
    ),
    "RETRIEVAL_V1_SCHEMA.sql": (
        WORKSPACE_ROOT
        / "docs"
        / "native-video-v9-r2"
        / "RETRIEVAL_V1_SCHEMA.sql",
        "caf7b82da7a31430e674dfafa1aaec93ccd6f7e4c9ef87a5239daca9b2b7fb20",
    ),
    "RETRIEVAL_V1_FROZEN_CONTRACT.md": (
        WORKSPACE_ROOT
        / "docs"
        / "native-video-v9-r2"
        / "RETRIEVAL_V1_FROZEN_CONTRACT.md",
        "03a8977ae043a6a8f9ee4182a9b6f17a70f52cb479c042ef8095edf33d2f5510",
    ),
}
CONTRACT_SCHEMA_SHA256 = (
    "d5f9989c35881693bc8edaf380b36e186270bd40c5fcc40c41f6cc2c8bb6f64c"
)
SELFTEST_SCHEMA_SHA256 = (
    "f0619f693248410652b16db8de3b5efbec928e863d4b104f7031ea27cfba9afe"
)
MAC_REFERENCE_SCRIPT_SHA256 = {
    "native_video_retrieval_v1_validate.py": (
        "029bec1c60bdb1950af66b0a28c2b7a3ec723c9e2037ab1efd408bff61b88f63"
    ),
    "native_video_v9_import.py": (
        "fdcdb69927cc3c7aec962db10ca56179c88116e25bc9d75a3fc3ef216e0ef2c1"
    ),
    "native_video_v9_readonly.py": (
        "14b0a2f974e3feb773396b7f7e268617159d0758817f2675c555a44106741e46"
    ),
    "contract_schema.py": (
        "182daa94b3dd79e10ea81d0eaf805055110b485efedbaf4697e349dfb2dd9ffd"
    ),
}
ISOLATED_SCRIPT_RUNNER = (
    "import runpy,sys;"
    "root=sys.argv.pop(1);script=sys.argv.pop(1);"
    "sys.path.insert(0,root);sys.argv[0]=script;"
    "runpy.run_path(script,run_name='__main__')"
)
PUBLIC_QUERY_ID_RE = re.compile(r"^canary-[0-9]{3}-(?:zh|en)$")


class RetrievalDeliveryError(RuntimeError):
    """An input cannot produce an accepted immutable delivery."""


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


def _canonical_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _absolute_without_following_final_symlink(path: str | Path) -> Path:
    return Path(os.path.abspath(Path(path).expanduser()))


def _reject_symlink_components(path: Path, *, label: str) -> None:
    candidate = path
    while True:
        if _is_reparse_path(candidate):
            raise RetrievalDeliveryError(
                f"{label} contains a symlink, junction, or reparse point: {candidate}"
            )
        if candidate.parent == candidate:
            return
        candidate = candidate.parent


def _require_regular_file(path: str | Path, *, label: str) -> Path:
    absolute = _absolute_without_following_final_symlink(path)
    _reject_symlink_components(absolute, label=label)
    if not absolute.is_file():
        raise RetrievalDeliveryError(f"{label} is not a regular file: {absolute}")
    return absolute.resolve(strict=True)


def _require_closed_database(path: Path, *, label: str) -> None:
    _require_regular_file(path, label=label)
    sidecars = [
        Path(str(path) + suffix)
        for suffix in SQLITE_SIDECAR_SUFFIXES
        if Path(str(path) + suffix).exists()
        or _is_reparse_path(Path(str(path) + suffix))
    ]
    if sidecars:
        raise RetrievalDeliveryError(
            f"{label} must be closed with no SQLite sidecars: "
            + ", ".join(str(path) for path in sidecars)
        )


def _same_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return first == second


def _open_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro&immutable=1",
        uri=True,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write_text_exclusive(path: Path, text: str) -> None:
    """Atomically publish a complete receipt without replacing a racing path."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            descriptor = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary.exists():
            temporary.unlink()
    if path.stat().st_nlink != 1:
        raise RetrievalDeliveryError("output JSON publication left an unsafe hardlink")


def _load_json_payload(value: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, Mapping):
        try:
            payload = json.loads(
                json.dumps(
                    dict(value),
                    ensure_ascii=False,
                    allow_nan=False,
                )
            )
        except (TypeError, ValueError) as exc:
            raise RetrievalDeliveryError(
                "self-test payload is not finite JSON"
            ) from exc
    else:
        path = _require_regular_file(value, label="self-test payload")
        try:
            payload = read_json_object(path, label="self-test payload")
        except (OSError, ValueError) as exc:
            raise RetrievalDeliveryError("self-test payload is invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RetrievalDeliveryError("self-test payload must be a JSON object")
    return payload


def _validate_selftest(
    payload: Mapping[str, Any],
    *,
    database_sha256: str,
    build_id: str,
    model_key: str,
) -> dict[str, Any]:
    expected_root = {
        "schema_version",
        "format",
        "build_id",
        "model_key",
        "database_sha256_before",
        "database_sha256_after",
        "status",
        "cases",
        "selftest_sha256",
    }
    if set(payload) != expected_root:
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST fields do not match v1")
    if (
        isinstance(payload["schema_version"], bool)
        or not isinstance(payload["schema_version"], int)
        or payload["schema_version"] != 1
    ):
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST schema_version mismatch")
    if payload["format"] != "native-video-retrieval-selftest-1":
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST format mismatch")
    if payload["status"] != "accepted":
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST status is not accepted")
    if payload["build_id"] != build_id or payload["model_key"] != model_key:
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST build/model mismatch")
    if (
        payload["database_sha256_before"] != database_sha256
        or payload["database_sha256_after"] != database_sha256
    ):
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST database SHA mismatch")
    unsigned = dict(payload)
    claimed = unsigned.pop("selftest_sha256")
    if claimed != _canonical_sha256(unsigned):
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST content SHA mismatch")
    cases = payload["cases"]
    if not isinstance(cases, list) or len(cases) < 2:
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST requires at least two cases")
    expected_case_fields = {
        "query_id",
        "language",
        "query_text_sha256",
        "expected_segment",
        "results",
        "passed",
    }
    expected_segment_fields = {"clip_id", "attempt_id", "segment_index"}
    expected_result_fields = {
        "rank",
        "clip_id",
        "attempt_id",
        "segment_index",
        "similarity",
    }
    languages: set[str] = set()
    query_ids: set[str] = set()
    targets_by_language: dict[str, set[tuple[str, str, int]]] = {
        "zh": set(),
        "en": set(),
    }
    for case in cases:
        if not isinstance(case, dict) or set(case) != expected_case_fields:
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST case fields do not match v1")
        language = case["language"]
        if language not in {"zh", "en"}:
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST language is invalid")
        languages.add(str(language))
        query_id = case["query_id"]
        if (
            not isinstance(query_id, str)
            or PUBLIC_QUERY_ID_RE.fullmatch(query_id) is None
            or not query_id.endswith(f"-{language}")
            or query_id in query_ids
        ):
            raise RetrievalDeliveryError(
                "RETRIEVAL_SELFTEST query_id must be a unique opaque ID"
            )
        query_ids.add(query_id)
        query_sha = case["query_text_sha256"]
        if not isinstance(query_sha, str) or len(query_sha) != 64 or any(
            character not in "0123456789abcdef" for character in query_sha
        ):
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST query SHA is invalid")
        target = case["expected_segment"]
        if not isinstance(target, dict) or set(target) != expected_segment_fields:
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST target fields are invalid")
        if (
            not isinstance(target["clip_id"], str)
            or not target["clip_id"]
            or not isinstance(target["attempt_id"], str)
            or not target["attempt_id"]
            or isinstance(target["segment_index"], bool)
            or not isinstance(target["segment_index"], int)
            or target["segment_index"] < 0
        ):
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST target is invalid")
        results = case["results"]
        if not isinstance(results, list) or not results:
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST results are empty")
        for result in results:
            if not isinstance(result, dict) or set(result) != expected_result_fields:
                raise RetrievalDeliveryError("RETRIEVAL_SELFTEST result fields are invalid")
            similarity = result["similarity"]
            if (
                isinstance(similarity, bool)
                or not isinstance(similarity, (int, float))
                or not math.isfinite(float(similarity))
                or not -1 <= float(similarity) <= 1
            ):
                raise RetrievalDeliveryError("RETRIEVAL_SELFTEST similarity is invalid")
        if [result["rank"] for result in results] != list(
            range(1, len(results) + 1)
        ):
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST ranks are not contiguous")
        ordered = sorted(
            results,
            key=lambda result: (
                -float(result["similarity"]),
                result["clip_id"],
                result["attempt_id"],
                int(result["segment_index"]),
            ),
        )
        if results != ordered:
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST result ordering is unstable")
        target_identity = (
            target["clip_id"],
            target["attempt_id"],
            int(target["segment_index"]),
        )
        targets_by_language[str(language)].add(target_identity)
        returned = {
            (
                result["clip_id"],
                result["attempt_id"],
                int(result["segment_index"]),
            )
            for result in results
        }
        if target_identity not in returned or case["passed"] is not True:
            raise RetrievalDeliveryError("RETRIEVAL_SELFTEST case did not pass")
    if languages != {"zh", "en"}:
        raise RetrievalDeliveryError("RETRIEVAL_SELFTEST must cover Chinese and English")
    if not targets_by_language["zh"].intersection(targets_by_language["en"]):
        raise RetrievalDeliveryError(
            "RETRIEVAL_SELFTEST Chinese and English cases must target the same segment"
        )
    return dict(payload)


def _verified_file_bytes(path: Path, *, expected_sha: str, label: str) -> bytes:
    regular = _require_regular_file(path, label=label)
    raw = regular.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise RetrievalDeliveryError(f"authority file SHA mismatch: {label}")
    return raw


def _validate_authority(mac_reference_root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for label, (path, expected_sha) in AUTHORITY_FILES.items():
        authority = _verified_file_bytes(
            path,
            expected_sha=expected_sha,
            label=label,
        )
        reference_authority = _verified_file_bytes(
            mac_reference_root / "docs" / "native-video-v9-r2" / label,
            expected_sha=expected_sha,
            label=f"Mac reference {label}",
        )
        if authority != reference_authority:
            raise RetrievalDeliveryError(
                f"workspace/Mac authority bytes differ: {label}"
            )
        snapshot[f"authority/{label}"] = authority
    schemas = {
        "retrieval_contract.schema.json": CONTRACT_SCHEMA_SHA256,
        "retrieval_selftest.schema.json": SELFTEST_SCHEMA_SHA256,
    }
    for filename, expected_sha in schemas.items():
        workspace_schema = _verified_file_bytes(
            WORKSPACE_ROOT / "contracts" / filename,
            expected_sha=expected_sha,
            label=filename,
        )
        reference_schema = _verified_file_bytes(
            mac_reference_root / "contracts" / filename,
            expected_sha=expected_sha,
            label=f"Mac reference {filename}",
        )
        if workspace_schema != reference_schema:
            raise RetrievalDeliveryError(f"contract schema SHA mismatch: {filename}")
        snapshot[f"schema/{filename}"] = workspace_schema
    for filename, expected_sha in MAC_REFERENCE_SCRIPT_SHA256.items():
        script = _verified_file_bytes(
            mac_reference_root / "scripts" / filename,
            expected_sha=expected_sha,
            label=f"Mac reference {filename}",
        )
        snapshot[f"script/{filename}"] = script
    return snapshot


def _model_contract_from_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        raw_contract = strict_json_object(
            row["contract_json"],
            label="model contract_json",
        )
    except (TypeError, ValueError) as exc:
        raise RetrievalDeliveryError("model contract_json is invalid") from exc
    try:
        frozen = freeze_model_contract(raw_contract)
    except ValueError as exc:
        raise RetrievalDeliveryError(str(exc)) from exc
    for field in MODEL_CONTRACT_FIELDS:
        actual = bool(row[field]) if field == "l2_normalized" else row[field]
        if actual != frozen[field]:
            raise RetrievalDeliveryError("model row does not mirror contract_json")
    if (
        row["model_key"] != frozen["model_key"]
        or row["contract_sha256"] != frozen["contract_sha256"]
    ):
        raise RetrievalDeliveryError("model row identity mismatch")
    return frozen


def _database_input_summary(
    database: Path,
    source_database: Path,
) -> dict[str, Any]:
    database_sha = sha256_file(database)
    source_sha = sha256_file(source_database)
    with closing(_open_readonly(source_database)) as source:
        source_base_sha = base_content_sha256(source)
        source_parsed_sha = parsed_outputs_sha256(source)
        source_non_retrieval_schema = _schema_object_inventory(
            source,
            include_retrieval=False,
        )
        source_extension_sha = _extension_content_sha256(source)
        source_run_count = int(
            source.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        )
    with closing(_open_readonly(database)) as connection:
        verify_retrieval_schema(connection)
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or foreign_keys:
            raise RetrievalDeliveryError(
                "retrieval database failed SQLite integrity/foreign-key validation"
            )
        builds = connection.execute(
            "SELECT * FROM native_video_retrieval_builds"
        ).fetchall()
        if len(builds) != 1 or builds[0]["status"] != "accepted":
            raise RetrievalDeliveryError(
                "delivery requires exactly one accepted retrieval build"
            )
        build = builds[0]
        models = connection.execute(
            "SELECT * FROM native_video_retrieval_models"
        ).fetchall()
        if len(models) != 1 or models[0]["model_key"] != build["model_key"]:
            raise RetrievalDeliveryError("delivery requires exactly one matching model")
        model = models[0]
        contract = _model_contract_from_row(model)
        if str(contract["model_id"]) == "test/fake-visual-text" or str(
            contract["model_revision"]
        ) == "contract-tests-only":
            raise RetrievalDeliveryError("fake-vector model contract is forbidden")
        if build["contract_version"] != RETRIEVAL_CONTRACT_VERSION:
            raise RetrievalDeliveryError("retrieval contract version mismatch")
        if build["model_contract_sha256"] != contract["contract_sha256"]:
            raise RetrievalDeliveryError("build/model contract identity mismatch")
        try:
            receipt_valid = build["receipt_sha256"] == build_receipt_sha256(build)
        except (TypeError, ValueError):
            receipt_valid = False
        if not receipt_valid:
            raise RetrievalDeliveryError("accepted build receipt SHA mismatch")
        try:
            validation = strict_json_object(
                build["validation_json"],
                label="accepted build validation_json",
            )
        except (TypeError, ValueError) as exc:
            raise RetrievalDeliveryError("accepted validation_json is invalid") from exc
        if not isinstance(validation, dict) or any(
            not validation_value_is_exact(validation.get(key), expected)
            for key, expected in VALIDATION_GATES.items()
        ):
            raise RetrievalDeliveryError("accepted build validation gates failed")
        if any(
            validation.get(key) is not expected
            for key, expected in PRODUCTION_VALIDATION_MARKERS.items()
        ):
            raise RetrievalDeliveryError("fake/non-production build is forbidden")
        database_base_sha = base_content_sha256(connection)
        database_parsed_sha = parsed_outputs_sha256(connection)
        if (
            _schema_object_inventory(connection, include_retrieval=False)
            != source_non_retrieval_schema
            or _extension_content_sha256(connection) != source_extension_sha
        ):
            raise RetrievalDeliveryError(
                "retrieval database did not preserve source-compatible extensions"
            )
        database_run_count = int(
            connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        )
        if not (
            build["source_database_sha256_before"] == source_sha
            and build["source_database_sha256_after"] == source_sha
            and build["base_content_sha256_before"] == source_base_sha
            and build["base_content_sha256_after"] == source_base_sha
            and database_base_sha == source_base_sha
            and build["parsed_outputs_sha256_before"] == source_parsed_sha
            and build["parsed_outputs_sha256_after"] == source_parsed_sha
            and database_parsed_sha == source_parsed_sha
            and int(build["model_run_count_before"]) == source_run_count
            and int(build["model_run_count_after"]) == source_run_count
            and database_run_count == source_run_count
        ):
            raise RetrievalDeliveryError("accepted build does not preserve source receipts")
        audit = audit_retrieval_index(
            connection,
            contract=contract,
            build_id=str(build["build_id"]),
        )
        if not audit["valid"]:
            raise RetrievalDeliveryError(
                "accepted retrieval audit failed: " + "; ".join(audit["errors"][:10])
            )
        if not (
            int(build["expected_segment_count"]) == audit["expected_segment_count"]
            and int(build["embedded_segment_count"])
            == audit["embedded_segment_count"]
            and int(build["failed_segment_count"]) == 0
            and audit["actual_embedding_count"] == audit["expected_segment_count"]
        ):
            raise RetrievalDeliveryError("accepted segment counts do not match audit")
        other_embeddings = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM native_video_segment_embeddings
                WHERE model_key!=? OR build_id!=?
                """,
                (contract["model_key"], build["build_id"]),
            ).fetchone()[0]
        )
        if other_embeddings:
            raise RetrievalDeliveryError("unknown model/build embeddings are forbidden")
        norms = []
        for row in connection.execute(
            "SELECT vector_blob FROM native_video_segment_embeddings"
        ):
            values = decode_float16_le(bytes(row[0]))
            norms.append(math.sqrt(sum(float(value) ** 2 for value in values)))
        migrations = [
            str(row[0])
            for row in connection.execute(
                "SELECT migration_id FROM schema_migrations ORDER BY applied_at,migration_id"
            )
        ]
        return {
            "database_sha256": database_sha,
            "source_database_sha256": source_sha,
            "base_content_sha256": source_base_sha,
            "parsed_outputs_sha256": source_parsed_sha,
            "model_run_count": source_run_count,
            "build": dict(build),
            "model": dict(model),
            "contract": contract,
            "validation": validation,
            "audit": audit,
            "integrity_check": integrity,
            "foreign_key_errors": len(foreign_keys),
            "vector_norm_min": min(norms) if norms else None,
            "vector_norm_max": max(norms) if norms else None,
            "schema_migrations": migrations,
        }


def _external_contract(summary: Mapping[str, Any]) -> dict[str, Any]:
    model = summary["model"]
    contract = summary["contract"]
    payload = {
        "schema_version": 1,
        "format": RETRIEVAL_CONTRACT_VERSION,
        "base_database_contract": "native-video-v9-r2",
        "base_database_sha256": summary["source_database_sha256"],
        "database_file": DATABASE_FILE,
        "build_id": summary["build"]["build_id"],
        "model": {
            "model_key": model["model_key"],
            **{field: contract[field] for field in MODEL_CONTRACT_FIELDS},
            "contract_sha256": model["contract_sha256"],
        },
    }
    payload["retrieval_contract_sha256"] = _canonical_sha256(payload)
    return payload


def _safe_delivery_relative(path: Path, root: Path) -> str:
    relative = path.relative_to(root).as_posix()
    pure = PurePosixPath(relative)
    if (
        pure.is_absolute()
        or not pure.parts
        or any(part in {"", ".", ".."} for part in pure.parts)
    ):
        raise RetrievalDeliveryError(f"unsafe delivery path: {relative}")
    if any(part.casefold() in FORBIDDEN_PATH_PARTS for part in pure.parts):
        raise RetrievalDeliveryError(f"forbidden delivery path: {relative}")
    if path.suffix.casefold() in FORBIDDEN_SUFFIXES:
        raise RetrievalDeliveryError(f"forbidden delivery file: {relative}")
    return relative


def _delivery_root_identity(root: Path) -> tuple[int, int]:
    """Return a stable directory identity while rejecting reparse roots."""

    if _is_reparse_path(root):
        raise RetrievalDeliveryError(
            f"delivery root symlink, junction, or reparse point is forbidden: {root}"
        )
    try:
        status = os.stat(root, follow_symlinks=False)
    except OSError as exc:
        raise RetrievalDeliveryError(f"delivery root is unreadable: {root}") from exc
    if not stat_module.S_ISDIR(status.st_mode):
        raise RetrievalDeliveryError(f"delivery root is not a directory: {root}")
    return int(status.st_dev), int(status.st_ino)


def _delivery_file_identity(path: Path, *, label: str) -> tuple[int, int]:
    """Return one regular, single-link file identity without following reparse points."""

    if _is_reparse_path(path):
        raise RetrievalDeliveryError(
            f"{label} symlink, junction, or reparse point is forbidden: {path}"
        )
    try:
        status = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        raise RetrievalDeliveryError(f"{label} is unreadable: {path}") from exc
    if not stat_module.S_ISREG(status.st_mode):
        raise RetrievalDeliveryError(f"{label} is not a regular file: {path}")
    if status.st_nlink != 1:
        raise RetrievalDeliveryError(f"{label} hardlink is forbidden: {path}")
    return int(status.st_dev), int(status.st_ino)


def _create_empty_delivery_file(path: Path, *, label: str) -> tuple[int, int]:
    """Exclusively create and bind an empty regular file before populating it."""

    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        status = os.fstat(descriptor)
        if not stat_module.S_ISREG(status.st_mode):
            raise RetrievalDeliveryError(f"{label} is not a regular file: {path}")
        identity = int(status.st_dev), int(status.st_ino)
    finally:
        os.close(descriptor)
    if _delivery_file_identity(path, label=label) != identity:
        raise RetrievalDeliveryError(f"{label} identity changed during creation: {path}")
    return identity


def _restore_cleanup_quarantine(
    quarantine: Path,
    original: Path,
    *,
    label: str,
) -> None:
    """Best-effort restore after a cleanup quarantine did not match its receipt."""

    if not os.path.lexists(quarantine):
        return
    if os.path.lexists(original):
        raise RetrievalDeliveryError(
            f"{label} cleanup quarantine could not be restored because the "
            f"original path is occupied: {original}"
        )
    quarantine.rename(original)


def _remove_file_if_identity_matches(
    path: Path,
    expected_identity: tuple[int, int],
    *,
    label: str,
) -> None:
    """Remove only the exact regular file created by this delivery invocation."""

    actual_identity = _delivery_file_identity(path, label=label)
    if actual_identity != expected_identity:
        raise RetrievalDeliveryError(
            f"refusing to remove replaced {label}; manual recovery is required: {path}"
        )
    quarantine = path.parent / f".{path.name}.{uuid.uuid4().hex}.cleanup"
    path.rename(quarantine)
    try:
        quarantined_identity = _delivery_file_identity(quarantine, label=label)
        if quarantined_identity != expected_identity:
            raise RetrievalDeliveryError(
                f"refusing to remove replaced {label} after quarantine; "
                f"manual recovery is required: {path}"
            )
        quarantine.unlink()
    except Exception:
        _restore_cleanup_quarantine(quarantine, path, label=label)
        raise


def _write_new_delivery_text_file(
    path: Path,
    text: str,
    *,
    label: str,
) -> tuple[int, int]:
    """Write a new text artifact while binding its identity before any write."""

    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    identity: tuple[int, int] | None = None
    try:
        status = os.fstat(descriptor)
        if not stat_module.S_ISREG(status.st_mode):
            raise RetrievalDeliveryError(f"{label} is not a regular file: {path}")
        identity = int(status.st_dev), int(status.st_ino)
        handle = os.fdopen(descriptor, "w", encoding="utf-8", newline="\n")
        descriptor = -1
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception as write_error:
        if descriptor >= 0:
            os.close(descriptor)
        if identity is not None and os.path.lexists(path):
            try:
                _remove_file_if_identity_matches(
                    path,
                    identity,
                    label=label,
                )
            except Exception as cleanup_error:
                raise RetrievalDeliveryError(
                    f"{label} write failed and identity-safe cleanup was incomplete: "
                    f"{cleanup_error}"
                ) from write_error
        raise
    if _delivery_file_identity(path, label=label) != identity:
        raise RetrievalDeliveryError(f"{label} identity changed while writing: {path}")
    return identity


def _remove_directory_if_identity_matches(
    path: Path,
    expected_identity: tuple[int, int],
    *,
    label: str,
    expected_snapshot: tuple[tuple[int, int], Mapping[str, tuple[int, str]]] | None = None,
) -> None:
    """Recursively remove only the exact directory created by this invocation."""

    actual_identity = _delivery_root_identity(path)
    if actual_identity != expected_identity:
        raise RetrievalDeliveryError(
            f"refusing to remove replaced {label}; manual recovery is required: {path}"
        )
    if expected_snapshot is not None:
        _require_unchanged_delivery(path, expected_snapshot)
    quarantine = path.parent / f".{path.name}.{uuid.uuid4().hex}.cleanup"
    path.rename(quarantine)
    try:
        quarantined_identity = _delivery_root_identity(quarantine)
        if quarantined_identity != expected_identity:
            raise RetrievalDeliveryError(
                f"refusing to remove replaced {label} after quarantine; "
                f"manual recovery is required: {path}"
            )
        if expected_snapshot is not None:
            _require_unchanged_delivery(quarantine, expected_snapshot)
        shutil.rmtree(quarantine)
    except Exception:
        _restore_cleanup_quarantine(quarantine, path, label=label)
        raise


def _delivery_inventory(root: Path) -> dict[str, Path]:
    root_identity = _delivery_root_identity(root)
    inventory: dict[str, Path] = {}
    folded: set[str] = set()
    try:
        children = sorted(root.iterdir())
    except OSError as exc:
        raise RetrievalDeliveryError(f"delivery root is unreadable: {root}") from exc
    for path in children:
        if _is_reparse_path(path):
            raise RetrievalDeliveryError(
                f"delivery symlink, junction, or reparse point is forbidden: {path}"
            )
        if path.is_dir():
            raise RetrievalDeliveryError(f"extra delivery directory is forbidden: {path}")
        if not path.is_file():
            raise RetrievalDeliveryError(f"special delivery entry is forbidden: {path}")
        relative = _safe_delivery_relative(path, root)
        key = relative.casefold()
        if key in folded:
            raise RetrievalDeliveryError(f"case-colliding delivery path: {relative}")
        folded.add(key)
        if path.stat().st_nlink != 1:
            raise RetrievalDeliveryError(f"delivery hardlink is forbidden: {relative}")
        inventory[relative] = path
    if _delivery_root_identity(root) != root_identity:
        raise RetrievalDeliveryError("delivery root changed while inventorying")
    return inventory


def _file_entry(root: Path, path: Path) -> dict[str, Any]:
    return {
        "path": path.relative_to(root).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def _delivery_snapshot(
    root: Path,
) -> tuple[tuple[int, int], dict[str, tuple[int, str]]]:
    root_identity = _delivery_root_identity(root)
    files = {
        relative: (path.stat().st_size, sha256_file(path))
        for relative, path in sorted(_delivery_inventory(root).items())
    }
    if _delivery_root_identity(root) != root_identity:
        raise RetrievalDeliveryError("delivery root changed while snapshotting")
    return root_identity, files


def _require_unchanged_delivery(
    root: Path,
    expected: tuple[tuple[int, int], Mapping[str, tuple[int, str]]],
) -> None:
    expected_identity, expected_files = expected
    actual_identity, actual_files = _delivery_snapshot(root)
    if actual_identity != expected_identity or actual_files != dict(expected_files):
        raise RetrievalDeliveryError("staged delivery changed after reference gates")


def _run_reference_command(
    command: list[str],
    *,
    cwd: Path,
    label: str,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.pop("PYTHONHOME", None)
    environment.pop("PYTHONPATH", None)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONNOUSERSITE"] = "1"
    result = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        env=environment,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RetrievalDeliveryError(f"{label} failed: {detail}")
    return result


def _create_root_zip(source: Path, archive_path: Path) -> None:
    with zipfile.ZipFile(
        archive_path,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for relative, path in sorted(_delivery_inventory(source).items()):
            archive.write(path, relative)


def build_retrieval_delivery(
    retrieval_database: str | Path,
    source_database: str | Path,
    selftest_payload: str | Path | Mapping[str, Any],
    output_directory: str | Path,
    *,
    mac_reference_root: str | Path,
    project_id: str,
    project_name: str,
    delivery_version: int = 2,
) -> dict[str, Any]:
    """Validate, package, cross-check, and publish one immutable delivery."""

    database = _require_regular_file(retrieval_database, label="retrieval database")
    source = _require_regular_file(source_database, label="source database")
    _require_closed_database(database, label="retrieval database")
    _require_closed_database(source, label="source database")
    if _same_file(database, source):
        raise RetrievalDeliveryError("retrieval and source databases must differ")
    if not isinstance(project_id, str) or not project_id.strip():
        raise RetrievalDeliveryError("project_id must be nonempty")
    if not isinstance(project_name, str) or not project_name.strip():
        raise RetrievalDeliveryError("project_name must be nonempty")
    if (
        isinstance(delivery_version, bool)
        or not isinstance(delivery_version, int)
        or delivery_version < 1
    ):
        raise RetrievalDeliveryError("delivery_version must be a positive integer")

    output = _absolute_without_following_final_symlink(output_directory)
    parent = output.parent
    _reject_symlink_components(parent, label="output parent")
    parent.mkdir(parents=True, exist_ok=True)
    archive = Path(str(output) + ".zip")
    archive_sha_path = Path(str(archive) + ".sha256")
    for path in (output, archive, archive_sha_path):
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"delivery output already exists: {path}")

    mac_root = _absolute_without_following_final_symlink(mac_reference_root)
    _reject_symlink_components(mac_root, label="Mac reference root")
    if not mac_root.is_dir():
        raise RetrievalDeliveryError(f"Mac reference root is missing: {mac_root}")
    if output == mac_root or output.is_relative_to(mac_root):
        raise RetrievalDeliveryError("output directory cannot be inside Mac reference")
    authority_snapshot = _validate_authority(mac_root)

    database_sha_before = sha256_file(database)
    source_sha_before = sha256_file(source)
    summary = _database_input_summary(database, source)
    contract = _external_contract(summary)
    raw_selftest = _load_json_payload(selftest_payload)
    selftest = _validate_selftest(
        raw_selftest,
        database_sha256=database_sha_before,
        build_id=str(summary["build"]["build_id"]),
        model_key=str(summary["model"]["model_key"]),
    )
    if sha256_file(database) != database_sha_before:
        raise RetrievalDeliveryError("self-test validation changed the retrieval database")

    staging = parent / f".{output.name}.{uuid.uuid4().hex}.tmp"
    archive_temporary = parent / f".{archive.name}.{uuid.uuid4().hex}.tmp"
    sha_temporary = parent / f".{archive_sha_path.name}.{uuid.uuid4().hex}.tmp"
    staging_identity: tuple[int, int] | None = None
    archive_temporary_identity: tuple[int, int] | None = None
    sha_temporary_identity: tuple[int, int] | None = None
    published_directory_identity: tuple[int, int] | None = None
    published_archive_identity: tuple[int, int] | None = None
    published_sha_identity: tuple[int, int] | None = None
    try:
        staging.mkdir()
        staging_identity = _delivery_root_identity(staging)
        shutil.copyfile(database, staging / DATABASE_FILE)
        if sha256_file(staging / DATABASE_FILE) != database_sha_before:
            raise RetrievalDeliveryError("database changed during delivery copy")
        _write_json(staging / "RETRIEVAL_CONTRACT.json", contract)
        _write_json(staging / "RETRIEVAL_SELFTEST.json", selftest)

        base_schema = authority_snapshot["authority/DATABASE_SCHEMA.sql"]
        retrieval_schema = authority_snapshot["authority/RETRIEVAL_V1_SCHEMA.sql"]
        (staging / "DATABASE_SCHEMA.sql").write_bytes(
            base_schema + b"\n" + retrieval_schema
        )
        (staging / "DATABASE_DICTIONARY.md").write_bytes(
            authority_snapshot["authority/DATABASE_DICTIONARY.md"]
        )
        (staging / "RETRIEVAL_V1_SCHEMA.sql").write_bytes(retrieval_schema)
        (staging / "RETRIEVAL_V1_FROZEN_CONTRACT.md").write_bytes(
            authority_snapshot["authority/RETRIEVAL_V1_FROZEN_CONTRACT.md"]
        )

        generated_at = _utc_now()
        lock = {
            "created_at": generated_at,
            "database_sha256": database_sha_before,
            "delivery_version": delivery_version,
            "immutable_delivery": True,
            "project_id": project_id,
        }
        _write_json(staging / "DELIVERY_LOCK.json", lock)
        acceptance = {
            "acceptance_version": "native-video-retrieval-v1-acceptance-1",
            "base_content_sha256": summary["base_content_sha256"],
            "build_id": summary["build"]["build_id"],
            "contract_version": RETRIEVAL_CONTRACT_VERSION,
            "database_sha256": database_sha_before,
            "dtype": summary["contract"]["dtype"],
            "embedded_segment_count": summary["audit"]["embedded_segment_count"],
            "embedding_dim": summary["contract"]["embedding_dim"],
            "expected_segment_count": summary["audit"]["expected_segment_count"],
            "foreign_key_errors": summary["foreign_key_errors"],
            "generated_at": generated_at,
            "integrity_check": summary["integrity_check"],
            "model_id": summary["contract"]["model_id"],
            "model_key": summary["model"]["model_key"],
            "model_revision": summary["contract"]["model_revision"],
            "model_run_count": summary["model_run_count"],
            "parsed_outputs_sha256": summary["parsed_outputs_sha256"],
            "passed": True,
            "retrieval_contract_sha256": contract["retrieval_contract_sha256"],
            "selftest_sha256": selftest["selftest_sha256"],
            "source_database_sha256": summary["source_database_sha256"],
            "status": "accepted",
            "validation": summary["validation"],
            "vector_norm_max": summary["vector_norm_max"],
            "vector_norm_min": summary["vector_norm_min"],
        }
        _write_json(staging / "FINAL_ACCEPTANCE_SUMMARY.json", acceptance)

        base_inventory = _delivery_inventory(staging)
        manifest_files = [
            _file_entry(staging, path)
            for relative, path in sorted(base_inventory.items())
            if relative not in MANIFEST_EXCLUSIONS
        ]
        manifest = {
            "acceptance_file": "FINAL_ACCEPTANCE_SUMMARY.json",
            "database_file": DATABASE_FILE,
            "database_sha256": database_sha_before,
            "delivery_version": delivery_version,
            "files": manifest_files,
            "generated_at": generated_at,
            "manifest_version": "native-video-mac-import-1",
            "project_id": project_id,
            "project_name": project_name,
            "retrieval_build_id": summary["build"]["build_id"],
            "retrieval_contract_file": "RETRIEVAL_CONTRACT.json",
            "retrieval_contract_sha256": contract["retrieval_contract_sha256"],
            "retrieval_model_key": summary["model"]["model_key"],
            "retrieval_selftest_file": "RETRIEVAL_SELFTEST.json",
            "schema_migrations": summary["schema_migrations"],
        }
        _write_json(staging / "IMPORT_MANIFEST.json", manifest)
        checksum_inventory = _delivery_inventory(staging)
        (staging / "CHECKSUMS.sha256").write_text(
            "".join(
                f"{sha256_file(path)}  {relative}\n"
                for relative, path in sorted(checksum_inventory.items())
                if relative != "CHECKSUMS.sha256"
            ),
            encoding="utf-8",
        )

        final_inventory = _delivery_inventory(staging)
        if set(final_inventory) != DELIVERY_FILES:
            raise RetrievalDeliveryError(
                "delivery allowlist mismatch: "
                f"expected={sorted(DELIVERY_FILES)}, actual={sorted(final_inventory)}"
            )
        if sha256_file(staging / DATABASE_FILE) != database_sha_before:
            raise RetrievalDeliveryError("staged database SHA mismatch")
        staged_snapshot = _delivery_snapshot(staging)

        with tempfile.TemporaryDirectory(prefix="retrieval-delivery-gate-") as temp:
            gate_root = Path(temp)
            private_reference = gate_root / "reference"
            private_scripts = private_reference / "scripts"
            private_contracts = private_reference / "contracts"
            private_scripts.mkdir(parents=True)
            private_contracts.mkdir()
            for filename, expected_sha in MAC_REFERENCE_SCRIPT_SHA256.items():
                private_path = private_scripts / filename
                private_path.write_bytes(authority_snapshot[f"script/{filename}"])
                if sha256_file(private_path) != expected_sha:
                    raise RetrievalDeliveryError(
                        f"private gate script SHA mismatch: {filename}"
                    )
            for filename, expected_sha in (
                ("retrieval_contract.schema.json", CONTRACT_SCHEMA_SHA256),
                ("retrieval_selftest.schema.json", SELFTEST_SCHEMA_SHA256),
            ):
                private_path = private_contracts / filename
                private_path.write_bytes(authority_snapshot[f"schema/{filename}"])
                if sha256_file(private_path) != expected_sha:
                    raise RetrievalDeliveryError(
                        f"private gate schema SHA mismatch: {filename}"
                    )
            validator_output = gate_root / "retrieval-validator.json"
            _run_reference_command(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    ISOLATED_SCRIPT_RUNNER,
                    str(private_reference),
                    str(private_scripts / "native_video_retrieval_v1_validate.py"),
                    str(staging / DATABASE_FILE),
                    "--source-database",
                    str(source),
                    "--contract",
                    str(staging / "RETRIEVAL_CONTRACT.json"),
                    "--contract-schema",
                    str(private_contracts / "retrieval_contract.schema.json"),
                    "--expected-database-sha256",
                    database_sha_before,
                    "--output",
                    str(validator_output),
                ],
                cwd=private_reference,
                label="Build43 retrieval validator",
            )
            validator_receipt = strict_json_object(
                validator_output.read_text(encoding="utf-8"),
                label="Mac validator receipt",
            )
            archive_temporary_identity = _create_empty_delivery_file(
                archive_temporary,
                label="temporary delivery archive",
            )
            _create_root_zip(staging, archive_temporary)
            if (
                _delivery_file_identity(
                    archive_temporary,
                    label="temporary delivery archive",
                )
                != archive_temporary_identity
            ):
                raise RetrievalDeliveryError(
                    "temporary delivery archive identity changed while writing"
                )
            gated_archive_sha = sha256_file(archive_temporary)
            importer_receipt = gate_root / "importer-receipt.json"
            _run_reference_command(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    ISOLATED_SCRIPT_RUNNER,
                    str(private_reference),
                    str(private_scripts / "native_video_v9_import.py"),
                    str(archive_temporary),
                    "--database-root",
                    str(gate_root / "imported"),
                    "--receipt",
                    str(importer_receipt),
                ],
                cwd=private_reference,
                label="Build43 Mac importer",
            )
            importer_result = strict_json_object(
                importer_receipt.read_text(encoding="utf-8"),
                label="Mac importer receipt",
            )
            if importer_result.get("database_sha256") != database_sha_before:
                raise RetrievalDeliveryError("Mac importer database SHA mismatch")
            importer_result.pop("database_path", None)

        _require_unchanged_delivery(staging, staged_snapshot)
        if sha256_file(archive_temporary) != gated_archive_sha:
            raise RetrievalDeliveryError("delivery archive changed after Mac importer gate")

        _require_closed_database(database, label="retrieval database")
        _require_closed_database(source, label="source database")
        if (
            sha256_file(database) != database_sha_before
            or sha256_file(source) != source_sha_before
        ):
            raise RetrievalDeliveryError("reference gates changed an input database")
        if _validate_authority(mac_root) != authority_snapshot:
            raise RetrievalDeliveryError("authority files changed during delivery build")

        archive_sha = gated_archive_sha
        sha_temporary_identity = _write_new_delivery_text_file(
            sha_temporary,
            f"{archive_sha}  {archive.name}\n",
            label="temporary archive SHA receipt",
        )
        _require_unchanged_delivery(staging, staged_snapshot)
        if sha256_file(archive_temporary) != archive_sha:
            raise RetrievalDeliveryError("delivery archive changed before publication")
        for path in (output, archive, archive_sha_path):
            if path.exists() or path.is_symlink():
                raise FileExistsError(f"delivery output appeared during build: {path}")
        assert staging_identity is not None
        staging.rename(output)
        published_directory_identity = staging_identity
        staging_identity = None
        if _delivery_root_identity(output) != published_directory_identity:
            raise RetrievalDeliveryError(
                "published delivery directory identity changed during publication"
            )
        _require_unchanged_delivery(output, staged_snapshot)
        assert archive_temporary_identity is not None
        archive_temporary.rename(archive)
        published_archive_identity = archive_temporary_identity
        archive_temporary_identity = None
        if (
            _delivery_file_identity(archive, label="published delivery archive")
            != published_archive_identity
        ):
            raise RetrievalDeliveryError(
                "published delivery archive identity changed during publication"
            )
        assert sha_temporary_identity is not None
        sha_temporary.rename(archive_sha_path)
        published_sha_identity = sha_temporary_identity
        sha_temporary_identity = None
        if (
            _delivery_file_identity(
                archive_sha_path,
                label="published archive SHA receipt",
            )
            != published_sha_identity
        ):
            raise RetrievalDeliveryError(
                "published archive SHA receipt identity changed during publication"
            )
        return {
            "status": "accepted",
            "output_directory": str(output),
            "archive_path": str(archive),
            "archive_sha256": archive_sha,
            "archive_sha256_file": str(archive_sha_path),
            "database_sha256": database_sha_before,
            "source_database_sha256": source_sha_before,
            "build_id": summary["build"]["build_id"],
            "model_key": summary["model"]["model_key"],
            "retrieval_contract_sha256": contract["retrieval_contract_sha256"],
            "selftest_sha256": selftest["selftest_sha256"],
            "delivery_version": delivery_version,
            "file_count": len(DELIVERY_FILES),
            "mac_validator": validator_receipt,
            "mac_importer": importer_result,
        }
    except Exception as delivery_error:
        cleanup_errors: list[str] = []

        def record_cleanup(action: Any) -> None:
            try:
                action()
            except Exception as cleanup_error:
                cleanup_errors.append(
                    f"{type(cleanup_error).__name__}: {cleanup_error}"
                )

        if staging_identity is not None and os.path.lexists(staging):
            record_cleanup(
                lambda: _remove_directory_if_identity_matches(
                    staging,
                    staging_identity,
                    label="temporary delivery directory",
                )
            )
        if archive_temporary_identity is not None and os.path.lexists(
            archive_temporary
        ):
            record_cleanup(
                lambda: _remove_file_if_identity_matches(
                    archive_temporary,
                    archive_temporary_identity,
                    label="temporary delivery archive",
                )
            )
        if sha_temporary_identity is not None and os.path.lexists(sha_temporary):
            record_cleanup(
                lambda: _remove_file_if_identity_matches(
                    sha_temporary,
                    sha_temporary_identity,
                    label="temporary archive SHA receipt",
                )
            )
        if published_sha_identity is not None and os.path.lexists(archive_sha_path):
            record_cleanup(
                lambda: _remove_file_if_identity_matches(
                    archive_sha_path,
                    published_sha_identity,
                    label="published archive SHA receipt",
                )
            )
        if published_archive_identity is not None and os.path.lexists(archive):
            record_cleanup(
                lambda: _remove_file_if_identity_matches(
                    archive,
                    published_archive_identity,
                    label="published delivery archive",
                )
            )
        if published_directory_identity is not None and os.path.lexists(output):
            record_cleanup(
                lambda: _remove_directory_if_identity_matches(
                    output,
                    published_directory_identity,
                    label="published delivery directory",
                    expected_snapshot=staged_snapshot,
                )
            )
        if cleanup_errors:
            raise RetrievalDeliveryError(
                "delivery failed and identity-safe cleanup was incomplete; "
                "manual recovery is required: "
                + " | ".join(cleanup_errors)
            ) from delivery_error
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--source-database", required=True, type=Path)
    parser.add_argument("--selftest", required=True, type=Path)
    parser.add_argument("--output-directory", required=True, type=Path)
    parser.add_argument("--mac-reference-root", required=True, type=Path)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--project-name", required=True)
    parser.add_argument("--delivery-version", type=int, default=2)
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()
    try:
        if args.output_json:
            output_json = _absolute_without_following_final_symlink(args.output_json)
            _reject_symlink_components(output_json.parent, label="output JSON parent")
            output_directory = _absolute_without_following_final_symlink(
                args.output_directory
            )
            archive = Path(str(output_directory) + ".zip")
            archive_sha = Path(str(archive) + ".sha256")
            if output_json.exists() or output_json.is_symlink():
                raise FileExistsError(f"output JSON already exists: {output_json}")
            if (
                output_json == output_directory
                or output_json.is_relative_to(output_directory)
                or output_json in {archive, archive_sha}
            ):
                raise RetrievalDeliveryError(
                    "output JSON must remain outside immutable delivery outputs"
                )
        result = build_retrieval_delivery(
            args.database,
            args.source_database,
            args.selftest,
            args.output_directory,
            mac_reference_root=args.mac_reference_root,
            project_id=args.project_id,
            project_name=args.project_name,
            delivery_version=args.delivery_version,
        )
        rendered = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output_json:
            _reject_symlink_components(output_json.parent, label="output JSON parent")
            resolved_receipt = output_json.resolve(strict=False)
            resolved_delivery = _absolute_without_following_final_symlink(
                args.output_directory
            ).resolve(strict=True)
            if resolved_receipt == resolved_delivery or resolved_receipt.is_relative_to(
                resolved_delivery
            ):
                raise RetrievalDeliveryError(
                    "output JSON resolved inside immutable delivery outputs"
                )
            _write_text_exclusive(output_json, rendered)
        else:
            sys.stdout.write(rendered)
    except (
        FileExistsError,
        OSError,
        RetrievalDeliveryError,
        ValueError,
        sqlite3.Error,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
