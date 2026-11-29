#!/usr/bin/env python3
"""Commit frame-grounded visual payloads through the strict quality gate without Resolve metadata writeback."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.media_analysis import commit_visual_analysis


def read_json(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("batch payload must be a JSON object")
    return data


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _validated_entries(batch: Dict[str, Any]) -> List[Dict[str, Any]]:
    entries = batch.get("clips")
    if not isinstance(entries, list) or not entries:
        raise ValueError("batch payload requires a non-empty clips list")
    if len(entries) > 15:
        raise ValueError("batch payload may contain at most 15 clips")

    validated: List[Dict[str, Any]] = []
    identities = set()
    for offset, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"clips[{offset - 1}] must be a JSON object")
        clip_id = str(entry.get("clip_id") or "").strip()
        clip_dir = str(entry.get("clip_dir") or "").strip()
        if not clip_id and not clip_dir:
            raise ValueError(f"clips[{offset - 1}] requires clip_id or clip_dir")
        vision_token = str(entry.get("vision_token") or "").strip()
        if not re.fullmatch(r"[0-9a-f]{16}", vision_token):
            raise ValueError(f"clips[{offset - 1}] requires the current 16-character hex vision_token")
        if not isinstance(entry.get("visual"), dict):
            raise ValueError(f"clips[{offset - 1}] requires a visual JSON object")
        identity = (clip_id, clip_dir)
        if identity in identities:
            raise ValueError(f"clips[{offset - 1}] duplicates an earlier clip target")
        identities.add(identity)
        validated.append(entry)
    return validated


def run(batch_path: Path, output_path: Path) -> Dict[str, Any]:
    batch_path = batch_path.expanduser().resolve()
    output_path = output_path.expanduser().resolve()
    if batch_path == output_path:
        raise ValueError("output path must not overwrite the input batch")
    batch = read_json(batch_path)
    raw_analysis_root = str(batch.get("analysis_root") or "").strip()
    if not raw_analysis_root:
        raise ValueError("batch payload requires analysis_root")
    root_path = Path(raw_analysis_root)
    if not root_path.is_absolute():
        raise ValueError("analysis_root must be an absolute path")
    try:
        root_path = root_path.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"analysis_root does not exist: {raw_analysis_root}") from exc
    if not root_path.is_dir() or not (root_path / "clips").is_dir():
        raise ValueError("analysis_root must be an existing analysis directory containing clips/")
    analysis_root = str(root_path)
    entries = _validated_entries(batch)

    results = []
    for entry in entries:
        try:
            result = commit_visual_analysis(
                project_root=analysis_root,
                clip_id=entry.get("clip_id"),
                clip_dir=entry.get("clip_dir"),
                vision_token=entry.get("vision_token"),
                visual=entry.get("visual"),
                options={"quality_gate": "strict"},
            )
        except Exception as exc:  # noqa: BLE001 - preserve a result for every validated clip
            result = {
                "success": False,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        results.append({
            "clip_id": entry.get("clip_id"),
            "clip_name": entry.get("clip_name"),
            "success": bool(result.get("success")),
            "status": result.get("status") or ("verified" if result.get("success") else "failed"),
            "analysis_json": result.get("analysis_json"),
            "visual_json": result.get("visual_json"),
            "quality": result.get("quality"),
            "error": result.get("error"),
        })
    payload = {
        "schema_version": "1.0",
        "success": all(row["success"] for row in results),
        "metadata_writeback": "not_performed_use_mcp_publish_after_restart",
        "clip_count": len(results),
        "successful_clip_count": sum(1 for row in results if row["success"]),
        "failed_clip_count": sum(1 for row in results if not row["success"]),
        "clips": results,
    }
    write_json(output_path, payload)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", help="JSON payload containing analysis_root and clips with visual results")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        result = run(Path(args.batch).expanduser().resolve(), Path(args.output).expanduser().resolve())
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
