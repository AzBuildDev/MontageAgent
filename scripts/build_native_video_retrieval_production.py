"""Build an accepted Retrieval v1 index from replayed local RGB24 pixels.

This is deliberately separate from ``build_native_video_retrieval_index``.
The phase-one builder remains a fake-vector structural test whose SQLite build
can never be accepted.  This module's public entry point constructs the only
production encoder from a verified, already-local bundle lock; it has no
download path and accepts no arbitrary vector callback.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any, Mapping

import numpy as np

try:
    from scripts.build_native_video_retrieval_index import (
        FROZEN_VALIDATION_GATES,
        RETRIEVAL_TABLES,
        _build_id,
        _check_resume_identity,
        _check_resume_row_scope,
        _current_segment_rows,
        _database_families_overlap,
        _database_snapshot,
        _embedding_reusable,
        _extension_content_sha256,
        _model_row_matches,
        _open_readonly,
        _path_overlaps_database_family,
        _receipt_is_valid,
        _remove_output_database,
        _require_closed_database,
        _retrieval_schema_errors,
        _schema_object_inventory,
        _strict_expected_segment_count,
        _table_names,
        _upsert_model_contract,
        _validate_source_database,
        _verify_fresh_migration_delta,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from scripts.native_video_contract import strict_json_loads
    from scripts.native_video_editing_evidence import decode_chunk_frames
    from scripts.native_video_editing_contract import EDITING_POLICY_VERSION, editing_policy_sha256
    from scripts.native_video_migrations import (
        backup_closed_database,
        sha256_file,
    )
    from scripts.native_video_mlx_runner import (
        sample_pixels_sha256,
        sample_plan_sha256,
    )
    from scripts.native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        SHA256_RE,
        build_receipt_sha256,
        canonical_json,
        encode_float16_le,
        freeze_model_contract,
        migrate_retrieval_schema,
        utc_now,
        validate_vector_blob,
        vector_sha256,
    )
    from scripts.native_video_retrieval_documents import (
        build_retrieval_contract_document,
    )
    from scripts.native_video_progress import emit_progress_marker
except ModuleNotFoundError:
    from build_native_video_retrieval_index import (
        FROZEN_VALIDATION_GATES,
        RETRIEVAL_TABLES,
        _build_id,
        _check_resume_identity,
        _check_resume_row_scope,
        _current_segment_rows,
        _database_families_overlap,
        _database_snapshot,
        _embedding_reusable,
        _extension_content_sha256,
        _model_row_matches,
        _open_readonly,
        _path_overlaps_database_family,
        _receipt_is_valid,
        _remove_output_database,
        _require_closed_database,
        _retrieval_schema_errors,
        _schema_object_inventory,
        _strict_expected_segment_count,
        _table_names,
        _upsert_model_contract,
        _validate_source_database,
        _verify_fresh_migration_delta,
        audit_retrieval_index,
        validation_value_is_exact,
    )
    from native_video_contract import strict_json_loads
    from native_video_editing_evidence import decode_chunk_frames
    from native_video_editing_contract import EDITING_POLICY_VERSION, editing_policy_sha256
    from native_video_migrations import backup_closed_database, sha256_file
    from native_video_mlx_runner import (
        sample_pixels_sha256,
        sample_plan_sha256,
    )
    from native_video_retrieval_contract import (
        RETRIEVAL_CONTRACT_VERSION,
        SHA256_RE,
        build_receipt_sha256,
        canonical_json,
        encode_float16_le,
        freeze_model_contract,
        migrate_retrieval_schema,
        utc_now,
        validate_vector_blob,
        vector_sha256,
    )
    from native_video_retrieval_documents import build_retrieval_contract_document
    from native_video_progress import emit_progress_marker


SQLITE_SIDECAR_SUFFIXES = ("-wal", "-journal", "-shm")
PRODUCTION_VALIDATION_MARKERS: dict[str, Any] = {
    "accepted": True,
    "fake_vectors": False,
    "non_production": False,
    "production_vectors": True,
    "pixel_replay_verified": True,
    "structural_pass": True,
}


@dataclass(frozen=True)
class SegmentMediaBinding:
    clip_id: str
    attempt_id: str
    segment_index: int
    chunk_id: str
    generator_run_id: str
    video_path: Path
    source_sha256: str
    sample_plan_sha256: str
    sample_count: int
    sample_pixels_sha256: str
    chunk: dict[str, Any]
    generator_run: dict[str, Any]

    @property
    def identity(self) -> str:
        return f"{self.clip_id}:{self.attempt_id}:{self.segment_index}"


class SourceVideoMismatchError(RuntimeError):
    """Actual source media bytes do not match the accepted database."""


def _same_file(first: Path, second: Path) -> bool:
    if first == second:
        return True
    if first.exists() and second.exists():
        try:
            return os.path.samefile(first, second)
        except OSError:
            return False
    return False


def _reject_sqlite_sidecar_nodes(database: Path, *, label: str) -> None:
    """Production accepts no sidecar node, including broken reparse points."""

    for suffix in SQLITE_SIDECAR_SUFFIXES:
        sidecar = Path(str(database) + suffix)
        try:
            os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError(
                f"cannot safely inspect {label} SQLite sidecar: {sidecar}"
            ) from exc
        raise RuntimeError(
            f"{label} SQLite sidecar node is forbidden in production: {sidecar}"
        )


def _require_production_closed_database(database: Path, *, label: str) -> None:
    _reject_sqlite_sidecar_nodes(database, label=label)
    _require_closed_database(database, label=label)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _bundle_inventory_paths(lock: Path) -> tuple[Path, ...]:
    """Read only enough of a lock to reject path collisions before loading."""

    try:
        payload = strict_json_loads(lock.read_bytes())
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("bundle lock is not strict JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        raise ValueError("bundle lock must contain a files array")
    root = lock.parent.resolve(strict=True)
    inventory: list[Path] = [lock]
    seen: set[Path] = {lock}
    for index, entry in enumerate(payload["files"]):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError(f"bundle lock files[{index}] path is invalid")
        relative = Path(entry["path"])
        if (
            not entry["path"]
            or relative.is_absolute()
            or relative.drive
            or ".." in relative.parts
        ):
            raise ValueError(f"bundle lock files[{index}] path is unsafe")
        try:
            member = (root / relative).resolve(strict=True)
        except OSError as exc:
            raise ValueError(
                f"bundle lock files[{index}] is not an existing local file"
            ) from exc
        if not member.is_file() or not _is_within(member, root):
            raise ValueError(f"bundle lock files[{index}] escapes the bundle root")
        if member in seen:
            raise ValueError("bundle lock contains duplicate resolved file paths")
        seen.add(member)
        inventory.append(member)
    return tuple(inventory)


def _write_new_text_atomic(path: Path, text_value: str) -> None:
    """Publish a fully-written text file without ever replacing a target."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"output JSON already exists: {path}")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text_value)
            handle.flush()
            os.fsync(handle.fileno())
        # A hard-link publish is atomic and has create-new/no-clobber semantics
        # on both Windows and POSIX when the temporary is on the same volume.
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_retrieval_contract(
    summary: Mapping[str, Any],
    output_contract: Path | None,
) -> dict[str, Any]:
    result = dict(summary)
    if output_contract is None:
        return result
    if result.get("production_accepted") is not True:
        raise RuntimeError("retrieval contract can only describe an accepted build")
    document = build_retrieval_contract_document(
        base_database_sha256=str(result["source_database_sha256_before"]),
        build_id=str(result["build_id"]),
        model_contract=result["model_contract"],
    )
    rendered = json.dumps(
        document,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    )
    _write_new_text_atomic(output_contract, rendered + "\n")
    result["retrieval_contract"] = str(output_contract)
    result["retrieval_contract_sha256"] = document["retrieval_contract_sha256"]
    result["retrieval_contract_file_sha256"] = sha256_file(output_contract)
    return result


def _load_encoder(
    bundle_lock: Path,
    *,
    device: str,
    dtype: str | None,
    expected_bundle_sha256: str,
):
    """Construct the sole public production encoder from a verified lock."""

    try:
        from scripts.native_video_retrieval_encoder import (
            LocalTransformersVisionTextEncoder,
            VisionTextEncoder,
        )
    except ModuleNotFoundError:
        from native_video_retrieval_encoder import (
            LocalTransformersVisionTextEncoder,
            VisionTextEncoder,
        )

    encoder = LocalTransformersVisionTextEncoder.from_bundle_lock(
        bundle_lock,
        device=device,
        dtype=dtype,
        expected_bundle_sha256=expected_bundle_sha256,
    )
    if not isinstance(encoder, VisionTextEncoder):
        close = getattr(encoder, "close", None)
        if callable(close):
            close()
        raise TypeError("verified bundle loader did not return a VisionTextEncoder")
    return encoder


def _encoder_contract(encoder: Any) -> dict[str, Any]:
    raw = getattr(encoder, "model_contract", None)
    if not isinstance(raw, Mapping):
        raise TypeError("production encoder model_contract must be a mapping")
    contract = freeze_model_contract(raw)
    expected_attributes = {
        "model_id": contract["model_id"],
        "model_revision": contract["model_revision"],
        "processor_sha256": contract["processor_sha256"],
        "embedding_dim": int(contract["embedding_dim"]),
    }
    for name, expected in expected_attributes.items():
        actual = getattr(encoder, name, None)
        if name == "embedding_dim":
            try:
                actual = int(actual)
            except (TypeError, ValueError) as exc:
                raise TypeError("production encoder embedding_dim is invalid") from exc
        if actual != expected:
            raise ValueError(f"production encoder {name} does not match model_contract")
    if not callable(getattr(encoder, "encode_images", None)):
        raise TypeError("production encoder must implement encode_images(frames)")
    return contract


def _parse_object(raw: Any, *, label: str) -> dict[str, Any]:
    try:
        value = strict_json_loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} is invalid JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{label} must be a JSON object")
    return value


def _parse_sample_times(raw: Any, *, identity: str) -> tuple[float, ...]:
    try:
        values = strict_json_loads(raw)
        times = tuple(float(value) for value in values)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{identity}: sample_times_json is invalid") from exc
    if (
        not isinstance(values, list)
        or not times
        or any(not math.isfinite(value) or value < 0 for value in times)
        or any(current <= previous for previous, current in zip(times, times[1:]))
    ):
        raise RuntimeError(f"{identity}: sample times are invalid")
    return times


def _receipt_tuple(row: sqlite3.Row, *, identity: str) -> tuple[Any, ...]:
    try:
        count = int(row["sample_count"])
        fps = float(row["sample_fps"])
        width = int(row["sample_width"])
        height = int(row["sample_height"])
        plan_sha = str(row["sample_plan_sha256"])
        pixel_sha = str(row["sample_pixels_sha256"])
        times = _parse_sample_times(row["sample_times_json"], identity=identity)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{identity}: sample receipt is incomplete") from exc
    if (
        count <= 0
        or count != len(times)
        or not math.isfinite(fps)
        or fps <= 0
        or width < 2
        or height < 2
        or SHA256_RE.fullmatch(plan_sha) is None
        or SHA256_RE.fullmatch(pixel_sha) is None
    ):
        raise RuntimeError(f"{identity}: sample receipt values are invalid")
    if sample_plan_sha256(times, fps) != plan_sha:
        raise RuntimeError(f"{identity}: sample receipt plan SHA mismatch")
    return (
        count,
        tuple(round(value, 9) for value in times),
        round(fps, 9),
        plan_sha,
        width,
        height,
        pixel_sha,
    )


def _safe_video_path(root: Path, relative_path: str, *, identity: str) -> Path:
    relative = Path(relative_path)
    if (
        not relative_path
        or relative.is_absolute()
        or relative.drive
        or ".." in relative.parts
    ):
        raise RuntimeError(f"{identity}: relative media path is unsafe")
    try:
        resolved_root = root.expanduser().resolve(strict=True)
        video_path = (resolved_root / relative).resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"{identity}: source video path is not readable") from exc
    if not resolved_root.is_dir() or not video_path.is_file():
        raise RuntimeError(f"{identity}: source root or video path is invalid")
    try:
        video_path.relative_to(resolved_root)
    except ValueError as exc:
        raise RuntimeError(f"{identity}: source video escaped its source root") from exc
    return video_path


def _validate_role_run(
    row: sqlite3.Row,
    *,
    role: str,
    identity: str,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
    source_sha256: str,
    relative_path: str,
    source_root_id: str,
) -> tuple[Any, ...]:
    checks = {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "chunk_id": chunk_id,
        "role": role,
        "source_sha256": source_sha256,
        "relative_path": relative_path,
        "source_root_id": source_root_id,
        "status": "parsed",
    }
    for column, expected in checks.items():
        if str(row[column]) != str(expected):
            raise RuntimeError(f"{identity}: {role} run {column} identity mismatch")
    return _receipt_tuple(row, identity=f"{identity}:{role}")


def _resolve_segment_media_binding(
    connection: sqlite3.Connection,
    segment: Mapping[str, Any],
    *,
    source_root_override: Path | None,
) -> SegmentMediaBinding:
    clip_id = str(segment["clip_id"])
    attempt_id = str(segment["attempt_id"])
    segment_index = int(segment["segment_index"])
    identity = f"{clip_id}:{attempt_id}:{segment_index}"
    row = connection.execute(
        """
        SELECT
            s.start_seconds AS segment_start_seconds,
            s.end_seconds AS segment_end_seconds,
            s.provenance_json,
            i.source_sha256 AS index_source_sha256,
            i.editing_status,
            i.is_current,
            i.editing_policy_version,
            i.editing_policy_sha256,
            a.clip_id AS attempt_clip_id,
            a.source_sha256 AS attempt_source_sha256,
            a.source_size,
            a.relative_path,
            a.source_root_id,
            sr.host_root_path
        FROM native_video_editing_segments AS s
        JOIN native_video_editing_indexes AS i
          ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
        JOIN native_video_attempts AS a ON a.attempt_id=s.attempt_id
        JOIN native_video_reports AS report
          ON report.clip_id=i.clip_id
         AND report.attempt_id=i.attempt_id
         AND report.is_current=1
        JOIN source_roots AS sr ON sr.source_root_id=a.source_root_id
        WHERE s.clip_id=? AND s.attempt_id=? AND s.segment_index=?
          AND i.is_current=1 AND i.editing_status!='technical_failure'
        """,
        (clip_id, attempt_id, segment_index),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"{identity}: eligible segment identity disappeared")
    source_sha256 = str(segment["source_sha256"])
    if not (
        row["is_current"] == 1
        and row["editing_status"] != "technical_failure"
        and str(row["editing_policy_version"]) == EDITING_POLICY_VERSION
        and str(row["editing_policy_sha256"]) == editing_policy_sha256()
        and str(row["attempt_clip_id"]) == clip_id
        and str(row["index_source_sha256"]) == source_sha256
        and str(row["attempt_source_sha256"]) == source_sha256
        and SHA256_RE.fullmatch(source_sha256) is not None
    ):
        raise RuntimeError(f"{identity}: segment/source identity mismatch")

    provenance = _parse_object(
        row["provenance_json"],
        label=f"{identity}: provenance_json",
    )
    chunk_id = provenance.get("chunk_id")
    run_ids = provenance.get("run_ids")
    if not isinstance(chunk_id, str) or not chunk_id:
        raise RuntimeError(f"{identity}: provenance chunk_id is invalid")
    if chunk_id != str(segment["chunk_id"]):
        raise RuntimeError(f"{identity}: provenance chunk_id changed")
    if not isinstance(run_ids, dict):
        raise RuntimeError(f"{identity}: provenance run_ids is invalid")
    expected_roles = ("generator", "blind_reviewer", "adjudicator")
    for role in expected_roles:
        if not isinstance(run_ids.get(role), str) or not run_ids[role]:
            raise RuntimeError(f"{identity}: provenance lacks current {role} run")
    if str(provenance.get("attempt_id")) != attempt_id:
        raise RuntimeError(f"{identity}: provenance attempt_id mismatch")

    chunk = connection.execute(
        "SELECT * FROM native_video_chunks WHERE chunk_id=?",
        (chunk_id,),
    ).fetchone()
    if chunk is None:
        raise RuntimeError(f"{identity}: provenance chunk is missing")
    try:
        chunk_identity_matches = (
            str(chunk["attempt_id"]) == attempt_id
            and str(chunk["clip_id"]) == clip_id
            and int(chunk["chunk_index"]) == segment_index
            and abs(float(chunk["start_seconds"]) - float(row["segment_start_seconds"]))
            <= 1e-6
            and abs(float(chunk["end_seconds"]) - float(row["segment_end_seconds"]))
            <= 1e-6
        )
    except (TypeError, ValueError):
        chunk_identity_matches = False
    if not chunk_identity_matches:
        raise RuntimeError(f"{identity}: chunk/segment identity mismatch")
    current_run_columns = {
        "generator": "generator_run_id",
        "blind_reviewer": "reviewer_run_id",
        "adjudicator": "adjudicator_run_id",
    }
    for role, column in current_run_columns.items():
        if str(chunk[column]) != str(run_ids[role]):
            raise RuntimeError(
                f"{identity}: provenance {role} run is not the current chunk run"
            )

    relative_path = str(row["relative_path"])
    source_root_id = str(row["source_root_id"])
    role_receipts: dict[str, tuple[Any, ...]] = {}
    role_rows: dict[str, sqlite3.Row] = {}
    for role in expected_roles:
        role_row = connection.execute(
            "SELECT * FROM native_video_runs WHERE run_id=?",
            (run_ids[role],),
        ).fetchone()
        if role_row is None:
            raise RuntimeError(f"{identity}: current {role} run is missing")
        role_rows[role] = role_row
        role_receipts[role] = _validate_role_run(
            role_row,
            role=role,
            identity=identity,
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            source_sha256=source_sha256,
            relative_path=relative_path,
            source_root_id=source_root_id,
        )
    if len(set(role_receipts.values())) != 1:
        raise RuntimeError(f"{identity}: current role sample receipts differ")

    all_receipts = {
        _receipt_tuple(run, identity=f"{identity}:recorded-run")
        for run in connection.execute(
            """
            SELECT * FROM native_video_runs
            WHERE chunk_id=?
              AND sample_plan_sha256 IS NOT NULL
              AND sample_count IS NOT NULL
            """,
            (chunk_id,),
        )
    }
    if len(all_receipts) != 1 or next(iter(all_receipts)) != next(
        iter(role_receipts.values())
    ):
        raise RuntimeError(f"{identity}: recorded sample receipt is not unique")

    generator_run = role_rows["generator"]
    runtime = _parse_object(
        generator_run["runtime_config_json"],
        label=f"{identity}: generator runtime_config_json",
    )
    try:
        runtime_matches = (
            math.isfinite(float(runtime["fps"]))
            and float(runtime["fps"]) > 0
            and abs(
                float(runtime["chunk_start_seconds"]) - float(chunk["start_seconds"])
            )
            <= 1e-6
            and abs(float(runtime["chunk_end_seconds"]) - float(chunk["end_seconds"]))
            <= 1e-6
            and int(runtime["model_input_max_edge"])
            >= max(
                int(generator_run["sample_width"]),
                int(generator_run["sample_height"]),
            )
        )
    except (KeyError, TypeError, ValueError):
        runtime_matches = False
    if not runtime_matches:
        raise RuntimeError(f"{identity}: generator runtime/receipt mismatch")

    root = (
        source_root_override
        if source_root_override is not None
        else Path(str(row["host_root_path"]))
    )
    video_path = _safe_video_path(root, relative_path, identity=identity)
    actual_size = video_path.stat().st_size
    if actual_size != int(row["source_size"]) or actual_size != int(
        generator_run["source_size"]
    ):
        raise SourceVideoMismatchError(
            f"{identity}: source video size does not match database"
        )
    receipt = role_receipts["generator"]
    if (
        str(segment["sample_plan_sha256"]) != receipt[3]
        or int(segment["sample_count"]) != receipt[0]
    ):
        raise RuntimeError(f"{identity}: segment sample binding mismatch")
    return SegmentMediaBinding(
        clip_id=clip_id,
        attempt_id=attempt_id,
        segment_index=segment_index,
        chunk_id=chunk_id,
        generator_run_id=str(run_ids["generator"]),
        video_path=video_path,
        source_sha256=source_sha256,
        sample_plan_sha256=str(receipt[3]),
        sample_count=int(receipt[0]),
        sample_pixels_sha256=str(receipt[6]),
        chunk=dict(chunk),
        generator_run=dict(generator_run),
    )


def _resolve_all_media_bindings(
    connection: sqlite3.Connection,
    segments: list[dict[str, Any]],
    *,
    source_root_override: Path | None,
) -> list[SegmentMediaBinding]:
    bindings = [
        _resolve_segment_media_binding(
            connection,
            segment,
            source_root_override=source_root_override,
        )
        for segment in segments
    ]
    identities = {
        (item.clip_id, item.attempt_id, item.segment_index) for item in bindings
    }
    if len(identities) != len(bindings):
        raise RuntimeError("duplicate production segment media binding")
    return bindings


def _video_identity_map(
    bindings: list[SegmentMediaBinding],
) -> dict[Path, str]:
    result: dict[Path, str] = {}
    for binding in bindings:
        existing = result.get(binding.video_path)
        if existing is not None and existing != binding.source_sha256:
            raise SourceVideoMismatchError(
                f"{binding.identity}: one source path has conflicting SHA identities"
            )
        result[binding.video_path] = binding.source_sha256
    return result


def _hash_source_videos(
    videos: Mapping[Path, str],
) -> dict[Path, str]:
    actual: dict[Path, str] = {}
    for path, expected in sorted(videos.items(), key=lambda item: str(item[0])):
        digest = sha256_file(path)
        actual[path] = digest
        if digest != expected:
            raise SourceVideoMismatchError(
                f"source video SHA mismatch: {path.name}: {digest} != {expected}"
            )
    return actual


def _replay_rgb24(
    binding: SegmentMediaBinding,
    *,
    decoder: Any,
) -> np.ndarray:
    frames, receipt = decoder(
        binding.video_path,
        chunk=binding.chunk,
        run=binding.generator_run,
    )
    if not isinstance(frames, np.ndarray):
        raise ValueError(f"{binding.identity}: decoded frames must be a numpy array")
    if (
        frames.dtype != np.uint8
        or frames.ndim != 4
        or frames.shape[1] != 3
        or int(frames.shape[0]) != binding.sample_count
    ):
        raise ValueError(f"{binding.identity}: decoded frames must be uint8 NCHW RGB24")
    if not isinstance(receipt, Mapping):
        raise ValueError(f"{binding.identity}: decoder receipt must be a mapping")
    try:
        receipt_matches = (
            int(receipt["sample_count"]) == binding.sample_count
            and str(receipt["sample_plan_sha256"]) == binding.sample_plan_sha256
            and str(receipt["sample_pixels_sha256"]) == binding.sample_pixels_sha256
            and int(receipt["sample_width"]) == int(frames.shape[3])
            and int(receipt["sample_height"]) == int(frames.shape[2])
        )
    except (KeyError, TypeError, ValueError):
        receipt_matches = False
    if not receipt_matches:
        raise ValueError(f"{binding.identity}: decoded receipt binding mismatch")
    pixel_sha = sample_pixels_sha256(frames)
    if pixel_sha != binding.sample_pixels_sha256:
        raise ValueError(f"{binding.identity}: decoded RGB24 pixel SHA mismatch")
    return frames


def _encode_rgb24_vector(
    encoder: Any,
    frames: np.ndarray,
    *,
    contract: Mapping[str, Any],
    identity: str,
) -> tuple[bytes, str]:
    # The production encoder receives pixels only.  It cannot see paths,
    # filenames, database text, or segment metadata through this call.
    values = encoder.encode_images(frames)
    if not isinstance(values, np.ndarray):
        raise TypeError(f"{identity}: encoder result must be a numpy array")
    dimension = int(contract["embedding_dim"])
    if values.dtype != np.float32 or values.shape != (dimension,):
        raise ValueError(f"{identity}: encoder must return float32 [{dimension}]")
    if not np.isfinite(values).all():
        raise ValueError(f"{identity}: encoder result contains NaN or Inf")
    norm = float(np.linalg.norm(values.astype(np.float32, copy=False)))
    if not math.isfinite(norm) or norm == 0.0:
        raise ValueError(f"{identity}: encoder result must be finite and nonzero")
    if abs(norm - 1.0) > 1e-5:
        raise ValueError(
            f"{identity}: encoder pooled vector is not float32 L2-normalized"
        )
    blob = encode_float16_le(values.tolist())
    digest = vector_sha256(blob)
    errors = validate_vector_blob(
        blob,
        embedding_dim=dimension,
        expected_sha256=digest,
    )
    if errors:
        raise ValueError(f"{identity}: " + "; ".join(errors))
    return blob, digest


def _insert_production_build_row(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source_sha256: str,
    source_snapshot: Mapping[str, Any],
    contract: Mapping[str, Any],
    expected_segment_count: int,
) -> None:
    connection.execute(
        """
        INSERT INTO native_video_retrieval_builds(
            build_id,contract_version,source_database_sha256_before,
            source_database_sha256_after,base_content_sha256_before,
            base_content_sha256_after,model_key,model_contract_sha256,
            expected_segment_count,embedded_segment_count,failed_segment_count,
            model_run_count_before,model_run_count_after,
            parsed_outputs_sha256_before,parsed_outputs_sha256_after,
            validation_json,status,receipt_sha256,created_at,finished_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            build_id,
            RETRIEVAL_CONTRACT_VERSION,
            source_sha256,
            source_sha256,
            source_snapshot["base_content_sha256"],
            source_snapshot["base_content_sha256"],
            contract["model_key"],
            contract["contract_sha256"],
            expected_segment_count,
            0,
            0,
            source_snapshot["model_run_count"],
            source_snapshot["model_run_count"],
            source_snapshot["parsed_outputs_sha256"],
            source_snapshot["parsed_outputs_sha256"],
            canonical_json(
                {
                    "accepted": False,
                    "fake_vectors": False,
                    "non_production": False,
                    "phase": "pixel_embedding",
                    "pixel_replay_verified": False,
                    "production_vectors": True,
                    "structural_pass": False,
                }
            ),
            "building",
            None,
            utc_now(),
            None,
        ),
    )


def _set_production_build_building(
    connection: sqlite3.Connection,
    build_id: str,
) -> None:
    connection.execute(
        """
        UPDATE native_video_retrieval_builds
        SET status='building',receipt_sha256=NULL,finished_at=NULL,
            validation_json=?
        WHERE build_id=?
        """,
        (
            canonical_json(
                {
                    "accepted": False,
                    "fake_vectors": False,
                    "non_production": False,
                    "phase": "resume_pixel_embedding",
                    "pixel_replay_verified": False,
                    "production_vectors": True,
                    "structural_pass": False,
                }
            ),
            build_id,
        ),
    )


def _build_validation_object(row: sqlite3.Row) -> dict[str, Any]:
    try:
        value = strict_json_loads(row["validation_json"])
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("production build validation_json is invalid") from exc
    if not isinstance(value, dict):
        raise RuntimeError("production build validation_json must be an object")
    return value


def _production_resume_marker_is_valid(row: sqlite3.Row) -> bool:
    validation = _build_validation_object(row)
    return (
        validation.get("production_vectors") is True
        and validation.get("non_production") is False
        and validation.get("fake_vectors") is False
    )


def _accepted_candidate_errors(
    candidate: Mapping[str, Any],
    validation: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    for key, expected in FROZEN_VALIDATION_GATES.items():
        if not validation_value_is_exact(validation.get(key), expected):
            errors.append(f"accepted validation gate failed: {key}")
    for key, expected in PRODUCTION_VALIDATION_MARKERS.items():
        if not validation_value_is_exact(validation.get(key), expected):
            errors.append(f"accepted production marker failed: {key}")
    equality_checks = (
        ("source_database_sha256_before", "source_database_sha256_after"),
        ("base_content_sha256_before", "base_content_sha256_after"),
        ("model_run_count_before", "model_run_count_after"),
        ("parsed_outputs_sha256_before", "parsed_outputs_sha256_after"),
        ("expected_segment_count", "embedded_segment_count"),
    )
    for before, after in equality_checks:
        if candidate[before] != candidate[after]:
            errors.append(f"accepted build {before} != {after}")
    if int(candidate["failed_segment_count"]) != 0:
        errors.append("accepted build failed_segment_count must be zero")
    return errors


def _finalize_production_build_row(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    status: str,
    source_sha256_after: str,
    base_sha256_after: str,
    embedded_segment_count: int,
    failed_segment_count: int,
    run_count_after: int,
    parsed_sha256_after: str,
    validation: Mapping[str, Any],
) -> sqlite3.Row:
    if status not in {"accepted", "failed"}:
        raise ValueError("production build final status must be accepted or failed")
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("production build row is missing during finalization")
    validation_json = canonical_json(dict(validation))
    finished_at = utc_now()
    candidate = dict(row)
    candidate.update(
        {
            "source_database_sha256_after": source_sha256_after,
            "base_content_sha256_after": base_sha256_after,
            "embedded_segment_count": embedded_segment_count,
            "failed_segment_count": failed_segment_count,
            "model_run_count_after": run_count_after,
            "parsed_outputs_sha256_after": parsed_sha256_after,
            "validation_json": validation_json,
            "status": status,
            "receipt_sha256": None,
            "finished_at": finished_at,
        }
    )
    if status == "accepted":
        errors = _accepted_candidate_errors(candidate, validation)
        if errors:
            raise RuntimeError("; ".join(errors))
    receipt = build_receipt_sha256(candidate)
    connection.execute(
        """
        UPDATE native_video_retrieval_builds
        SET source_database_sha256_after=?,base_content_sha256_after=?,
            embedded_segment_count=?,failed_segment_count=?,
            model_run_count_after=?,parsed_outputs_sha256_after=?,
            validation_json=?,status=?,receipt_sha256=?,finished_at=?
        WHERE build_id=?
        """,
        (
            source_sha256_after,
            base_sha256_after,
            embedded_segment_count,
            failed_segment_count,
            run_count_after,
            parsed_sha256_after,
            validation_json,
            status,
            receipt,
            finished_at,
            build_id,
        ),
    )
    finalized = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if finalized is None or not _receipt_is_valid(finalized):
        raise RuntimeError("failed to write canonical production build receipt")
    if finalized["status"] != status:
        raise RuntimeError("production build final status did not persist")
    return finalized


def _failure_gate_defaults(connection: sqlite3.Connection) -> dict[str, Any]:
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    except sqlite3.Error:
        integrity = "error"
    try:
        foreign_keys = len(connection.execute("PRAGMA foreign_key_check").fetchall())
    except sqlite3.Error:
        foreign_keys = 1
    return {
        **FROZEN_VALIDATION_GATES,
        "integrity_check": integrity,
        "foreign_key_errors": foreign_keys,
    }


def _record_failed_production_build(
    connection: sqlite3.Connection,
    *,
    build_id: str,
    source: Path,
    source_sha256_before: str,
    contract: Mapping[str, Any],
    error: BaseException,
) -> None:
    connection.rollback()
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        return
    try:
        audit = audit_retrieval_index(
            connection,
            contract=contract,
            build_id=build_id,
        )
    except Exception as audit_error:
        audit = {
            **_failure_gate_defaults(connection),
            "valid": False,
            "errors": [f"failure audit error: {audit_error}"],
            "embedded_segment_count": int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM native_video_segment_embeddings
                    WHERE model_key=? AND build_id=?
                    """,
                    (contract["model_key"], build_id),
                ).fetchone()[0]
            ),
            "failed_segment_count": max(int(row["expected_segment_count"]), 1),
        }
    try:
        snapshot = _database_snapshot(connection)
    except Exception:
        snapshot = {
            "base_content_sha256": str(row["base_content_sha256_after"]),
            "model_run_count": int(row["model_run_count_after"]),
            "parsed_outputs_sha256": str(row["parsed_outputs_sha256_after"]),
        }
    try:
        source_after = sha256_file(source)
    except OSError:
        source_after = source_sha256_before
    source_mismatch = int(audit.get("source_video_mismatch_count", 0))
    if isinstance(error, SourceVideoMismatchError):
        source_mismatch = max(source_mismatch, 1)
    validation = {
        **audit,
        "accepted": False,
        "fake_vectors": False,
        "non_production": False,
        "pixel_replay_verified": False,
        "production_vectors": True,
        "source_video_mismatch_count": source_mismatch,
        "structural_pass": False,
        "valid": False,
        "error_type": type(error).__name__,
        "error": str(error),
    }
    embedded = int(audit.get("embedded_segment_count", 0))
    failed = max(int(audit.get("failed_segment_count", 0)), 1)
    with connection:
        _finalize_production_build_row(
            connection,
            build_id=build_id,
            status="failed",
            source_sha256_after=source_after,
            base_sha256_after=str(snapshot["base_content_sha256"]),
            embedded_segment_count=embedded,
            failed_segment_count=failed,
            run_count_after=int(snapshot["model_run_count"]),
            parsed_sha256_after=str(snapshot["parsed_outputs_sha256"]),
            validation=validation,
        )


def _accepted_build_is_valid(row: sqlite3.Row) -> bool:
    if row["status"] != "accepted" or not _receipt_is_valid(row):
        return False
    validation = _build_validation_object(row)
    candidate = dict(row)
    return not _accepted_candidate_errors(candidate, validation)


def _production_summary(
    *,
    source: Path,
    destination: Path,
    source_sha256: str,
    build_id: str,
    contract: Mapping[str, Any],
    source_snapshot: Mapping[str, Any],
    validation: Mapping[str, Any],
    exclusions: Mapping[str, Any],
    built_count: int,
    reused_count: int,
    source_video_count: int,
    resume_noop: bool,
) -> dict[str, Any]:
    return {
        "artifact": "NATIVE_VIDEO_RETRIEVAL_V1_PRODUCTION_BUILD",
        "build_id": build_id,
        "status": "accepted",
        "sqlite_build_status": "accepted",
        "production_accepted": True,
        "source_database": str(source),
        "output_database": str(destination),
        "source_database_sha256_before": source_sha256,
        "source_database_sha256_after": source_sha256,
        "source_database_unchanged": True,
        "output_database_sha256": sha256_file(destination),
        "base_content_sha256_before": source_snapshot["base_content_sha256"],
        "base_content_sha256_after": source_snapshot["base_content_sha256"],
        "model_contract": dict(contract),
        "expected_segment_count": int(validation["expected_segment_count"]),
        "embedded_segment_count": int(validation["embedded_segment_count"]),
        "failed_segment_count": 0,
        "reused_segment_count": reused_count,
        "built_segment_count": built_count,
        "source_video_count": source_video_count,
        "source_videos_unchanged": True,
        "model_run_count_before": int(source_snapshot["model_run_count"]),
        "model_run_count_after": int(source_snapshot["model_run_count"]),
        "parsed_outputs_sha256_before": source_snapshot["parsed_outputs_sha256"],
        "parsed_outputs_sha256_after": source_snapshot["parsed_outputs_sha256"],
        "validation": {**dict(validation), **dict(exclusions)},
        "resume_noop": resume_noop,
    }


def _recovery_upsert_model_contract(
    connection: sqlite3.Connection,
    contract: Mapping[str, Any],
) -> None:
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_models WHERE model_key=?",
        (contract["model_key"],),
    ).fetchone()
    if row is not None:
        if not _model_row_matches(row, contract):
            raise RuntimeError("failed-receipt model contract identity mismatch")
        return
    connection.execute(
        """
        INSERT INTO native_video_retrieval_models(
            model_key,model_id,model_revision,processor_sha256,
            embedding_dim,dtype,pooling,l2_normalized,language_profile,
            similarity,contract_json,contract_sha256,created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            contract["model_key"],
            contract["model_id"],
            contract["model_revision"],
            contract["processor_sha256"],
            int(contract["embedding_dim"]),
            contract["dtype"],
            contract["pooling"],
            1,
            contract["language_profile"],
            contract["similarity"],
            contract["contract_json"],
            contract["contract_sha256"],
            utc_now(),
        ),
    )


def _ensure_failed_receipt_after_copy(
    connection: sqlite3.Connection,
    *,
    source: Path,
    source_sha256_before: str,
    source_snapshot: Mapping[str, Any],
    build_id: str,
    contract: Mapping[str, Any],
    error: BaseException,
) -> None:
    """Bootstrap the receipt tables if an early post-copy phase failed."""

    connection.rollback()
    try:
        from scripts.native_video_retrieval_contract import (
            migrate_retrieval_schema as authoritative_migrate,
        )
    except ModuleNotFoundError:
        from native_video_retrieval_contract import (
            migrate_retrieval_schema as authoritative_migrate,
        )

    authoritative_migrate(connection)
    connection.execute("BEGIN IMMEDIATE")
    _recovery_upsert_model_contract(connection, contract)
    row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if row is None:
        _insert_production_build_row(
            connection,
            build_id=build_id,
            source_sha256=source_sha256_before,
            source_snapshot=source_snapshot,
            contract=contract,
            expected_segment_count=_strict_expected_segment_count(connection),
        )
    connection.commit()
    _record_failed_production_build(
        connection,
        build_id=build_id,
        source=source,
        source_sha256_before=source_sha256_before,
        contract=contract,
        error=error,
    )
    final_row = connection.execute(
        "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
        (build_id,),
    ).fetchone()
    if (
        final_row is None
        or final_row["status"] != "failed"
        or not _receipt_is_valid(final_row)
    ):
        raise RuntimeError("canonical failed production receipt was not persisted")


def _remove_fresh_copy_after_recovery_failure(destination: Path) -> None:
    try:
        _remove_output_database(destination)
    except OSError as exc:
        raise RuntimeError(
            "failed-receipt recovery failed and the fresh output copy "
            "could not be removed safely"
        ) from exc
    family = (destination,) + tuple(
        Path(str(destination) + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES
    )
    leftovers: list[str] = []
    for path in family:
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError(
                "cannot verify cleanup of the fresh output copy"
            ) from exc
        leftovers.append(str(path))
    if leftovers:
        raise RuntimeError(
            "failed-receipt recovery left fresh output nodes: " + ", ".join(leftovers)
        )


@contextmanager
def _guarded_destination_probe(
    destination: Path,
    *,
    copied: bool,
    source: Path,
    source_sha256_before: str,
    source_snapshot: Mapping[str, Any],
    build_id: str,
    contract: Mapping[str, Any],
) -> Iterator[sqlite3.Connection]:
    """Protect the post-copy/read-only-probe gap with a failed receipt."""

    try:
        with closing(_open_readonly(destination)) as probe:
            yield probe
    except BaseException as probe_error:
        if not copied:
            # An existing resume artifact is user-owned.  A transient or
            # validation failure during its read-only probe must not delete or
            # mutate it, especially if it is already accepted.
            raise
        recovery: sqlite3.Connection | None = None
        try:
            recovery = sqlite3.connect(destination, timeout=30)
            recovery.row_factory = sqlite3.Row
            recovery.execute("PRAGMA foreign_keys=ON")
            _ensure_failed_receipt_after_copy(
                recovery,
                source=source,
                source_sha256_before=source_sha256_before,
                source_snapshot=source_snapshot,
                build_id=build_id,
                contract=contract,
                error=probe_error,
            )
        except BaseException as recovery_error:
            if recovery is not None:
                recovery.close()
                recovery = None
            _remove_fresh_copy_after_recovery_failure(destination)
            raise RuntimeError(
                "destination probe failed and canonical failed-receipt "
                "recovery also failed; the fresh output copy was removed "
                f"({type(recovery_error).__name__}: {recovery_error})"
            ) from probe_error
        finally:
            if recovery is not None:
                recovery.close()
        try:
            _require_production_closed_database(destination, label="output")
        except BaseException as closed_error:
            _remove_fresh_copy_after_recovery_failure(destination)
            raise RuntimeError(
                "failed receipt could not be verified as a closed SQLite "
                "artifact; the fresh output copy was removed "
                f"({type(closed_error).__name__}: {closed_error})"
            ) from probe_error
        raise


def _downgrade_final_failure(
    destination: Path,
    *,
    source: Path,
    source_sha256_before: str,
    build_id: str,
    contract: Mapping[str, Any],
    error: BaseException,
) -> None:
    connection = sqlite3.connect(destination, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        _record_failed_production_build(
            connection,
            build_id=build_id,
            source=source,
            source_sha256_before=source_sha256_before,
            contract=contract,
            error=error,
        )
    finally:
        connection.close()


def _build_production_retrieval_index_copy(
    source_database: str | Path,
    output_database: str | Path,
    *,
    encoder: Any,
    source_root_override: str | Path | None = None,
    resume: bool = False,
    decoder: Any = decode_chunk_frames,
) -> dict[str, Any]:
    """Private orchestration seam; tests may inject an RGB-only encoder."""

    source = Path(source_database).expanduser().resolve()
    destination = Path(output_database).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"source database does not exist: {source}")
    if _database_families_overlap(source, destination):
        raise ValueError(
            "output database and SQLite sidecars must differ from the source "
            "database and SQLite sidecars"
        )
    _reject_sqlite_sidecar_nodes(destination, label="output")
    if destination.exists() and not resume:
        raise FileExistsError(f"output database already exists: {destination}")
    if source_root_override is not None:
        root_override = Path(source_root_override).expanduser().resolve()
        if not root_override.is_dir():
            raise ValueError("source root override must be an existing directory")
    else:
        root_override = None

    contract = _encoder_contract(encoder)
    _require_production_closed_database(source, label="source")
    _validate_source_database(source)
    source_sha_before = sha256_file(source)
    with closing(_open_readonly(source)) as source_connection:
        source_snapshot = _database_snapshot(source_connection)
        source_non_retrieval_schema = _schema_object_inventory(
            source_connection,
            include_retrieval=False,
        )
        source_extension_sha256 = _extension_content_sha256(source_connection)
    if sha256_file(source) != source_sha_before:
        raise RuntimeError("source database changed while it was inspected")

    copied = False
    if not destination.exists():
        backup_closed_database(source, destination)
        copied = True
    else:
        _require_production_closed_database(destination, label="output")
    if _database_families_overlap(source, destination):
        if copied:
            _remove_fresh_copy_after_recovery_failure(destination)
        raise ValueError(
            "output database and SQLite sidecars must differ from the source "
            "database and SQLite sidecars"
        )
    if sha256_file(source) != source_sha_before:
        if copied:
            _remove_fresh_copy_after_recovery_failure(destination)
        raise RuntimeError("source database changed while preparing its closed copy")

    build_id = _build_id(source_sha_before, str(contract["contract_sha256"]))
    existing_build: sqlite3.Row | None = None
    with _guarded_destination_probe(
        destination,
        copied=copied,
        source=source,
        source_sha256_before=source_sha_before,
        source_snapshot=source_snapshot,
        build_id=build_id,
        contract=contract,
    ) as probe:
        output_preflight_sha = sha256_file(destination)
        output_snapshot = _database_snapshot(probe)
        if (
            _schema_object_inventory(probe, include_retrieval=False)
            != source_non_retrieval_schema
        ):
            raise RuntimeError(
                "output non-retrieval schema does not match the source database"
            )
        if _extension_content_sha256(probe) != source_extension_sha256:
            raise RuntimeError(
                "output future-compatible table content does not match the source database"
            )
        tables = _table_names(probe)
        retrieval_present = RETRIEVAL_TABLES & tables
        if retrieval_present and retrieval_present != RETRIEVAL_TABLES:
            raise RuntimeError("output contains a partial retrieval v1 schema")
        if retrieval_present:
            schema_errors = _retrieval_schema_errors(probe)
            if schema_errors:
                raise RuntimeError("; ".join(schema_errors))
            model_row = probe.execute(
                "SELECT * FROM native_video_retrieval_models WHERE model_key=?",
                (contract["model_key"],),
            ).fetchone()
            if model_row is None or not _model_row_matches(model_row, contract):
                raise RuntimeError("resume model contract identity mismatch")
            existing_build = probe.execute(
                "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
                (build_id,),
            ).fetchone()
            if existing_build is None:
                raise RuntimeError(
                    "resume build identity does not match source or model"
                )
            expected_count = _strict_expected_segment_count(probe)
            _check_resume_identity(
                existing_build,
                build_id=build_id,
                source_sha256=source_sha_before,
                source_snapshot=source_snapshot,
                output_snapshot=output_snapshot,
                contract=contract,
                expected_segment_count=expected_count,
            )
            _check_resume_row_scope(
                probe,
                contract=contract,
                build_id=build_id,
            )
            if not _production_resume_marker_is_valid(existing_build):
                raise RuntimeError("resume output is not a production pixel build")
            if existing_build["status"] == "accepted":
                if not _accepted_build_is_valid(existing_build):
                    raise RuntimeError("accepted production build receipt is invalid")
                validation = audit_retrieval_index(
                    probe,
                    contract=contract,
                    build_id=build_id,
                )
                if not validation["valid"]:
                    raise RuntimeError(
                        "accepted production build failed resume validation: "
                        + "; ".join(validation["errors"][:10])
                    )
                segments, exclusions = _current_segment_rows(probe)
                bindings = _resolve_all_media_bindings(
                    probe,
                    segments,
                    source_root_override=root_override,
                )
                videos = _video_identity_map(bindings)
                before_video_hashes = _hash_source_videos(videos)
                after_video_hashes = _hash_source_videos(videos)
                if before_video_hashes != after_video_hashes:
                    raise SourceVideoMismatchError(
                        "source video changed during accepted read-only resume"
                    )
                if sha256_file(source) != source_sha_before:
                    raise RuntimeError(
                        "source database changed during read-only resume"
                    )
                if sha256_file(destination) != output_preflight_sha:
                    raise RuntimeError("read-only resume changed the output database")
                stored_validation = _build_validation_object(existing_build)
                resume_validation = {**validation, **stored_validation}
                probe.close()
                _require_production_closed_database(destination, label="output")
                return _production_summary(
                    source=source,
                    destination=destination,
                    source_sha256=source_sha_before,
                    build_id=build_id,
                    contract=contract,
                    source_snapshot=source_snapshot,
                    validation=resume_validation,
                    exclusions=exclusions,
                    built_count=0,
                    reused_count=int(validation["expected_segment_count"]),
                    source_video_count=len(videos),
                    resume_noop=True,
                )
        elif output_snapshot != source_snapshot:
            raise RuntimeError("closed output copy does not match source base content")

    connection = sqlite3.connect(destination, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    build_row_committed = False
    bindings: list[SegmentMediaBinding] = []
    videos: dict[Path, str] = {}
    validation_receipt: dict[str, Any] = {}
    exclusions: dict[str, Any] = {}
    built_count = 0
    reused_count = 0
    try:
        tables = _table_names(connection)
        fresh_migration = not (RETRIEVAL_TABLES & tables)
        schema_before_migration = _schema_object_inventory(connection)
        migrate_retrieval_schema(connection)
        if fresh_migration:
            _verify_fresh_migration_delta(
                schema_before_migration,
                _schema_object_inventory(connection),
            )
        schema_errors = _retrieval_schema_errors(connection)
        if schema_errors:
            raise RuntimeError("; ".join(schema_errors))
        if (
            _schema_object_inventory(connection, include_retrieval=False)
            != source_non_retrieval_schema
        ):
            raise RuntimeError("retrieval migration changed the non-retrieval schema")
        if _extension_content_sha256(connection) != source_extension_sha256:
            raise RuntimeError(
                "retrieval migration changed future-compatible table content"
            )
        if _database_snapshot(connection) != source_snapshot:
            raise RuntimeError("retrieval migration changed frozen base content")

        connection.execute("BEGIN IMMEDIATE")
        _upsert_model_contract(connection, contract)
        expected_count = _strict_expected_segment_count(connection)
        row = connection.execute(
            "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
            (build_id,),
        ).fetchone()
        if row is None:
            _insert_production_build_row(
                connection,
                build_id=build_id,
                source_sha256=source_sha_before,
                source_snapshot=source_snapshot,
                contract=contract,
                expected_segment_count=expected_count,
            )
        else:
            _set_production_build_building(connection, build_id)
        connection.commit()
        build_row_committed = True

        segments, exclusions = _current_segment_rows(
            connection,
            require_current_editing_policy=True,
        )
        if len(segments) != expected_count:
            raise RuntimeError(
                "eligible segment cohort changed during production build"
            )
        bindings = _resolve_all_media_bindings(
            connection,
            segments,
            source_root_override=root_override,
        )
        videos = _video_identity_map(bindings)
        before_video_hashes = _hash_source_videos(videos)
        binding_by_identity = {
            (item.clip_id, item.attempt_id, item.segment_index): item
            for item in bindings
        }
        total_segments = len(segments)
        for segment_number, segment in enumerate(segments, start=1):
            segment_started = time.monotonic()
            key = (
                str(segment["clip_id"]),
                str(segment["attempt_id"]),
                int(segment["segment_index"]),
            )
            binding = binding_by_identity[key]
            if resume and _embedding_reusable(
                connection,
                segment,
                contract,
                build_id=build_id,
            ):
                reused_count += 1
                emit_progress_marker(
                    stage="retrieval_index",
                    role="retrieval",
                    completed=segment_number,
                    total=total_segments,
                    wall_time_ms=max(
                        0, round((time.monotonic() - segment_started) * 1000)
                    ),
                    current_file=binding.video_path.name,
                    chunk_index=int(binding.chunk["chunk_index"]),
                )
                continue
            frames = _replay_rgb24(binding, decoder=decoder)
            try:
                blob, digest = _encode_rgb24_vector(
                    encoder,
                    frames,
                    contract=contract,
                    identity=binding.identity,
                )
            finally:
                del frames
            with connection:
                connection.execute(
                    """
                    INSERT INTO native_video_segment_embeddings(
                        clip_id,attempt_id,segment_index,model_key,build_id,
                        source_sha256,sample_plan_sha256,sample_count,
                        vector_blob,vector_sha256,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(clip_id,attempt_id,segment_index,model_key)
                    DO UPDATE SET
                        build_id=excluded.build_id,
                        source_sha256=excluded.source_sha256,
                        sample_plan_sha256=excluded.sample_plan_sha256,
                        sample_count=excluded.sample_count,
                        vector_blob=excluded.vector_blob,
                        vector_sha256=excluded.vector_sha256,
                        created_at=excluded.created_at
                    """,
                    (
                        binding.clip_id,
                        binding.attempt_id,
                        binding.segment_index,
                        contract["model_key"],
                        build_id,
                        binding.source_sha256,
                        binding.sample_plan_sha256,
                        binding.sample_count,
                        sqlite3.Binary(blob),
                        digest,
                        utc_now(),
                    ),
                )
            emit_progress_marker(
                stage="retrieval_index",
                role="retrieval",
                completed=segment_number,
                total=total_segments,
                wall_time_ms=max(
                    0, round((time.monotonic() - segment_started) * 1000)
                ),
                current_file=binding.video_path.name,
                chunk_index=int(binding.chunk["chunk_index"]),
            )
            built_count += 1

        after_video_hashes = _hash_source_videos(videos)
        if before_video_hashes != after_video_hashes:
            raise SourceVideoMismatchError(
                "source video changed during production pixel embedding"
            )
        validation = audit_retrieval_index(
            connection,
            contract=contract,
            build_id=build_id,
        )
        after_snapshot = _database_snapshot(connection)
        source_sha_after = sha256_file(source)
        if source_sha_after != source_sha_before:
            raise RuntimeError("source database changed during production build")
        if after_snapshot != source_snapshot:
            raise RuntimeError("production retrieval build changed frozen base content")
        if (
            _schema_object_inventory(connection, include_retrieval=False)
            != source_non_retrieval_schema
        ):
            raise RuntimeError("production build changed the non-retrieval schema")
        if _extension_content_sha256(connection) != source_extension_sha256:
            raise RuntimeError(
                "production build changed future-compatible table content"
            )
        if not validation["valid"]:
            raise RuntimeError(
                "production retrieval validation failed: "
                + "; ".join(validation["errors"][:10])
            )
        validation_receipt = {
            **validation,
            **exclusions,
            **PRODUCTION_VALIDATION_MARKERS,
            "pixel_replay_built_segment_count": built_count,
            "pixel_replay_reused_segment_count": reused_count,
            "source_video_verified_count": len(videos),
        }
        with connection:
            finalized = _finalize_production_build_row(
                connection,
                build_id=build_id,
                status="accepted",
                source_sha256_after=source_sha_after,
                base_sha256_after=str(after_snapshot["base_content_sha256"]),
                embedded_segment_count=int(validation["embedded_segment_count"]),
                failed_segment_count=0,
                run_count_after=int(after_snapshot["model_run_count"]),
                parsed_sha256_after=str(after_snapshot["parsed_outputs_sha256"]),
                validation=validation_receipt,
            )
        if not _accepted_build_is_valid(finalized):
            raise RuntimeError("final accepted production receipt is invalid")
        accepted_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM native_video_retrieval_builds "
                "WHERE status='accepted'"
            ).fetchone()[0]
        )
        if accepted_count != 1:
            raise RuntimeError("production output must contain one accepted build")
    except BaseException as exc:
        receipt_error: Exception | None = None
        try:
            if build_row_committed:
                _record_failed_production_build(
                    connection,
                    build_id=build_id,
                    source=source,
                    source_sha256_before=source_sha_before,
                    contract=contract,
                    error=exc,
                )
            else:
                _ensure_failed_receipt_after_copy(
                    connection,
                    source=source,
                    source_sha256_before=source_sha_before,
                    source_snapshot=source_snapshot,
                    build_id=build_id,
                    contract=contract,
                    error=exc,
                )
        except Exception as failure_receipt_error:
            receipt_error = failure_receipt_error
        connection.close()
        _require_production_closed_database(destination, label="output")
        if receipt_error is not None:
            raise RuntimeError(
                "production build failed and its failed receipt could not be written"
            ) from receipt_error
        raise
    finally:
        connection.close()

    try:
        _require_production_closed_database(destination, label="output")
        _require_production_closed_database(source, label="source")
        if sha256_file(source) != source_sha_before:
            raise RuntimeError("source database changed after production receipt")
        _hash_source_videos(videos)
        with closing(_open_readonly(destination)) as final_output:
            if (
                _schema_object_inventory(final_output, include_retrieval=False)
                != source_non_retrieval_schema
                or _extension_content_sha256(final_output) != source_extension_sha256
            ):
                raise RuntimeError(
                    "final production output did not preserve source extensions"
                )
            final_row = final_output.execute(
                "SELECT * FROM native_video_retrieval_builds WHERE build_id=?",
                (build_id,),
            ).fetchone()
            if final_row is None or not _accepted_build_is_valid(final_row):
                raise RuntimeError("closed production output is not accepted")
    except BaseException as final_error:
        _downgrade_final_failure(
            destination,
            source=source,
            source_sha256_before=source_sha_before,
            build_id=build_id,
            contract=contract,
            error=final_error,
        )
        _require_production_closed_database(destination, label="output")
        raise

    return _production_summary(
        source=source,
        destination=destination,
        source_sha256=source_sha_before,
        build_id=build_id,
        contract=contract,
        source_snapshot=source_snapshot,
        validation=validation_receipt,
        exclusions=exclusions,
        built_count=built_count,
        reused_count=reused_count,
        source_video_count=len(videos),
        resume_noop=False,
    )


def _validate_public_paths(
    source_database: str | Path,
    output_database: str | Path,
    bundle_lock: str | Path,
    *,
    expected_bundle_sha256: str,
    resume: bool,
    output_json: str | Path | None = None,
    output_contract: str | Path | None = None,
) -> tuple[Path, Path, Path, Path | None, Path | None]:
    source = Path(source_database).expanduser().resolve()
    destination = Path(output_database).expanduser().resolve()
    lock = Path(bundle_lock).expanduser().resolve()
    output_json_path = (
        Path(output_json).expanduser().resolve() if output_json is not None else None
    )
    output_contract_path = (
        Path(output_contract).expanduser().resolve()
        if output_contract is not None
        else None
    )
    if not source.is_file():
        raise ValueError(f"source database does not exist: {source}")
    if not lock.is_file():
        raise ValueError(f"verified local bundle lock does not exist: {lock}")
    if SHA256_RE.fullmatch(expected_bundle_sha256) is None:
        raise ValueError("expected bundle SHA-256 must be 64 lowercase hex")
    _require_production_closed_database(source, label="source")
    _reject_sqlite_sidecar_nodes(destination, label="output")
    # This is the canonical unsigned bundle digest recorded by the lock, not
    # the byte digest of the JSON lock file.  The encoder's verified loader is
    # the authority that validates it and every inventoried file.
    bundle_root = lock.parent.resolve(strict=True)
    inventory_paths = _bundle_inventory_paths(lock)
    if _is_within(destination, bundle_root):
        raise ValueError("output database must be outside the verified bundle root")
    if _database_families_overlap(source, destination):
        raise ValueError(
            "output database and SQLite sidecars must differ from the source "
            "database and SQLite sidecars"
        )
    if destination.exists() and not resume:
        raise FileExistsError(f"output database already exists: {destination}")
    if destination.exists():
        _require_production_closed_database(destination, label="output")
    for bundle_path in inventory_paths:
        if _path_overlaps_database_family(bundle_path, source) or (
            _path_overlaps_database_family(bundle_path, destination)
        ):
            raise ValueError(
                "bundle files must differ from all source/output SQLite family paths"
            )
    if output_json_path is not None:
        if _is_within(output_json_path, bundle_root):
            raise ValueError("output JSON must be outside the verified bundle root")
        if _path_overlaps_database_family(output_json_path, source) or (
            _path_overlaps_database_family(output_json_path, destination)
        ):
            raise ValueError(
                "output JSON must differ from all source/output SQLite family paths"
            )
        if output_json_path.exists():
            raise FileExistsError(f"output JSON already exists: {output_json_path}")
        if any(_same_file(output_json_path, path) for path in inventory_paths):
            raise ValueError("output JSON must differ from every bundle file")
    if output_contract_path is not None:
        if _is_within(output_contract_path, bundle_root):
            raise ValueError("output contract must be outside the verified bundle root")
        if _path_overlaps_database_family(output_contract_path, source) or (
            _path_overlaps_database_family(output_contract_path, destination)
        ):
            raise ValueError(
                "output contract must differ from all source/output SQLite family paths"
            )
        if output_contract_path.exists():
            raise FileExistsError(
                f"output contract already exists: {output_contract_path}"
            )
        if any(_same_file(output_contract_path, path) for path in inventory_paths):
            raise ValueError("output contract must differ from every bundle file")
        if output_json_path is not None and _same_file(
            output_contract_path,
            output_json_path,
        ):
            raise ValueError("output contract and output JSON must differ")
    return source, destination, lock, output_json_path, output_contract_path


def build_production_retrieval_index_copy(
    source_database: str | Path,
    output_database: str | Path,
    *,
    bundle_lock: str | Path,
    expected_bundle_sha256: str,
    source_root_override: str | Path | None = None,
    resume: bool = False,
    device: str = "cuda",
    dtype: str | None = None,
    output_contract: str | Path | None = None,
) -> dict[str, Any]:
    """Public production API: verified local bundle to accepted pixel index."""

    source, destination, lock, _, output_contract_path = _validate_public_paths(
        source_database,
        output_database,
        bundle_lock,
        expected_bundle_sha256=expected_bundle_sha256,
        resume=resume,
        output_contract=output_contract,
    )
    encoder = _load_encoder(
        lock,
        device=device,
        dtype=dtype,
        expected_bundle_sha256=expected_bundle_sha256,
    )
    try:
        summary = _build_production_retrieval_index_copy(
            source,
            destination,
            encoder=encoder,
            source_root_override=source_root_override,
            resume=resume,
            decoder=decode_chunk_frames,
        )
    finally:
        close = getattr(encoder, "close", None)
        if callable(close):
            close()
    return _publish_retrieval_contract(summary, output_contract_path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Closed accepted v9-r2 database")
    parser.add_argument("--output-database", required=True)
    parser.add_argument(
        "--bundle-lock",
        required=True,
        help="Verified already-local model bundle lock; no downloads are performed",
    )
    parser.add_argument(
        "--expected-bundle-sha256",
        required=True,
        help="Canonical bundle_sha256 recorded by the verified local lock",
    )
    parser.add_argument("--source-root-override")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--dtype")
    parser.add_argument("--output-json")
    parser.add_argument(
        "--output-contract",
        help="Create-new RETRIEVAL_CONTRACT.json after an accepted build",
    )
    args = parser.parse_args()

    try:
        source, destination, lock, output_json, output_contract = (
            _validate_public_paths(
                args.database,
                args.output_database,
                args.bundle_lock,
                expected_bundle_sha256=args.expected_bundle_sha256,
                resume=args.resume,
                output_json=args.output_json,
                output_contract=args.output_contract,
            )
        )
        encoder = _load_encoder(
            lock,
            device=args.device,
            dtype=args.dtype,
            expected_bundle_sha256=args.expected_bundle_sha256,
        )
        try:
            summary = _build_production_retrieval_index_copy(
                source,
                destination,
                encoder=encoder,
                source_root_override=args.source_root_override,
                resume=args.resume,
                decoder=decode_chunk_frames,
            )
        finally:
            close = getattr(encoder, "close", None)
            if callable(close):
                close()
        summary = _publish_retrieval_contract(summary, output_contract)
        rendered = json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        print(rendered)
        if output_json is not None:
            _write_new_text_atomic(output_json, rendered + "\n")
        return 0 if summary["production_accepted"] else 2
    except Exception as exc:
        print(
            f"production retrieval build failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
