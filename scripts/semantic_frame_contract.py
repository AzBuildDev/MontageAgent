#!/usr/bin/env python3
"""Shared frame identity and batching contract for local vision models."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any


CONTRACT_VERSION = "semantic-frame-contract-v1"
DEFAULT_MAX_BATCH_FRAMES = 15


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _normalized_time(value: Any) -> float | None:
    if value is None:
        return None
    return round(float(value), 3)


def frame_manifest(
    frames: list[dict[str, Any]],
    *,
    verify_files: bool = False,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    rows: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    for offset, frame in enumerate(frames):
        try:
            index = int(frame["index"])
            path = Path(str(frame["review_path"])).expanduser().resolve()
            digest = str(frame["review_sha256"]).lower()
            timestamp = _normalized_time(frame.get("time_seconds"))
        except (KeyError, TypeError, ValueError) as exc:
            return None, f"invalid frame identity at offset {offset}: {exc}"
        if index < 1 or index in seen_indices:
            return None, f"frame indices must be unique positive integers: {index}"
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            return None, f"invalid review frame SHA-256 at frame {index}"
        if verify_files:
            if not path.is_file():
                return None, f"review frame is missing at frame {index}: {path}"
            if sha256_file(path) != digest:
                return None, f"review frame SHA-256 changed at frame {index}: {path}"
        seen_indices.add(index)
        rows.append(
            {
                "index": index,
                "time_seconds": timestamp,
                "review_path": str(path),
                "review_sha256": digest,
            }
        )
    return rows, None


def frame_manifest_sha256(
    frames: list[dict[str, Any]],
    *,
    verify_files: bool = False,
) -> tuple[str | None, str | None]:
    rows, error = frame_manifest(frames, verify_files=verify_files)
    if rows is None:
        return None, error
    payload = {"contract_version": CONTRACT_VERSION, "frames": rows}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest(), None


def validate_vision_receipt(
    frames: list[dict[str, Any]],
    receipt: dict[str, Any],
    *,
    verify_files: bool = False,
) -> dict[str, Any]:
    manifest, manifest_error = frame_manifest(frames, verify_files=verify_files)
    if manifest is None:
        return {"success": False, "error": manifest_error}
    manifest_digest, _ = frame_manifest_sha256(frames, verify_files=False)
    actual_rows = receipt.get("frames") if isinstance(receipt.get("frames"), list) else []
    if not receipt.get("success"):
        return {
            "success": False,
            "error": receipt.get("error") or "vision receipt is incomplete",
            "frame_manifest_sha256": manifest_digest,
        }
    if len(actual_rows) != len(manifest):
        return {
            "success": False,
            "error": f"vision receipt frame count differs: expected {len(manifest)}, got {len(actual_rows)}",
            "frame_manifest_sha256": manifest_digest,
        }
    for expected, actual in zip(manifest, actual_rows):
        if not isinstance(actual, dict) or not actual.get("success"):
            return {
                "success": False,
                "error": f"vision receipt has an unsuccessful row at frame {expected['index']}",
                "frame_manifest_sha256": manifest_digest,
            }
        try:
            actual_index = int(actual.get("frame_index"))
            actual_path = str(Path(str(actual.get("image_path"))).expanduser().resolve())
            actual_digest = str(actual.get("image_sha256") or "").lower()
            actual_time = _normalized_time(actual.get("time_seconds"))
        except (TypeError, ValueError) as exc:
            return {
                "success": False,
                "error": f"invalid vision receipt row for frame {expected['index']}: {exc}",
                "frame_manifest_sha256": manifest_digest,
            }
        if actual_index != expected["index"]:
            return {
                "success": False,
                "error": f"vision receipt frame order differs: expected {expected['index']}, got {actual_index}",
                "frame_manifest_sha256": manifest_digest,
            }
        if actual_path != expected["review_path"]:
            return {
                "success": False,
                "error": f"vision receipt path differs at frame {expected['index']}",
                "frame_manifest_sha256": manifest_digest,
            }
        if actual_digest != expected["review_sha256"]:
            return {
                "success": False,
                "error": f"vision receipt SHA-256 differs at frame {expected['index']}",
                "frame_manifest_sha256": manifest_digest,
            }
        if actual_time != expected["time_seconds"]:
            return {
                "success": False,
                "error": f"vision receipt timestamp differs at frame {expected['index']}",
                "frame_manifest_sha256": manifest_digest,
            }
    return {
        "success": True,
        "contract_version": CONTRACT_VERSION,
        "frame_count": len(manifest),
        "frame_indices": [row["index"] for row in manifest],
        "frame_manifest_sha256": manifest_digest,
    }


def inspect_frame_batches(
    local_vision: Any,
    frames: list[dict[str, Any]],
    *,
    model: str | None,
    timeout_per_frame: int,
    parallelism: int,
) -> dict[str, Any]:
    if not frames:
        return {"success": False, "error": "frame contract requires at least one frame", "frames": []}
    max_batch = int(getattr(local_vision, "MAX_BATCH_FRAMES", DEFAULT_MAX_BATCH_FRAMES) or DEFAULT_MAX_BATCH_FRAMES)
    max_batch = max(1, max_batch)
    started = time.perf_counter()
    all_rows: list[dict[str, Any]] = []
    all_failures: list[dict[str, Any]] = []
    batch_summaries: list[dict[str, Any]] = []
    for batch_index, start in enumerate(range(0, len(frames), max_batch), 1):
        batch = frames[start : start + max_batch]
        receipt = local_vision.inspect_frames(
            [str(frame["review_path"]) for frame in batch],
            timestamps=[frame.get("time_seconds") for frame in batch],
            frame_indices=[int(frame["index"]) for frame in batch],
            model=model,
            timeout_per_frame=timeout_per_frame,
            parallelism=parallelism,
        )
        rows = receipt.get("frames") if isinstance(receipt.get("frames"), list) else []
        failures = receipt.get("failures") if isinstance(receipt.get("failures"), list) else []
        all_rows.extend(rows)
        all_failures.extend(failures)
        batch_summaries.append(
            {
                "batch_index": batch_index,
                "requested_frame_indices": [int(frame["index"]) for frame in batch],
                "success": bool(receipt.get("success")),
                "returned_frame_count": len(rows),
                "failure_count": len(failures),
            }
        )
    success = not all_failures and len(all_rows) == len(frames) and all(row["success"] for row in batch_summaries)
    return {
        "success": success,
        "status": "complete" if success else "incomplete",
        "model": str(model or getattr(local_vision, "DEFAULT_VISION_MODEL", "")),
        "frame_count": len(frames),
        "batch_count": len(batch_summaries),
        "max_batch_frames": max_batch,
        "reviewed_frame_indices": [int(row.get("frame_index") or 0) for row in all_rows if row.get("success")],
        "frames": all_rows,
        "failures": all_failures,
        "batches": batch_summaries,
        "metrics": {"wall_time_ms": round((time.perf_counter() - started) * 1000, 3)},
    }
