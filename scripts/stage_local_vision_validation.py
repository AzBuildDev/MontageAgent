#!/usr/bin/env python3
"""Stage existing clip evidence in an isolated root for local-vision validation."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = PROJECT_ROOT / "vendor/davinci-resolve-mcp"
sys.path.insert(0, str(VENDOR_ROOT))

from src.utils import analysis_store, media_analysis  # noqa: E402


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def find_reports(analysis_root: Path, clip_names: list[str]) -> list[Path]:
    wanted = set(clip_names)
    if len(wanted) != len(clip_names):
        raise ValueError("Clip names must not be repeated")
    found: dict[str, list[Path]] = {}
    for path in sorted((analysis_root / "clips").glob("*/analysis.json")):
        try:
            report = read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        name = str((report.get("clip") or {}).get("clip_name") or "")
        if name in wanted:
            found.setdefault(name, []).append(path)
    missing = sorted(wanted - set(found))
    if missing:
        raise ValueError(f"Clip reports not found: {missing}")
    ambiguous = {name: paths for name, paths in found.items() if len(paths) > 1}
    if ambiguous:
        details = {name: [str(path) for path in paths] for name, paths in ambiguous.items()}
        raise ValueError(f"Clip names are ambiguous; use a unique identifier: {details}")
    return [found[name][0] for name in clip_names]


def link_source_frames(source_clip_dir: Path, stage_clip_dir: Path) -> Path:
    """Expose immutable source analysis frames to isolated quality audits."""
    source_frames = (source_clip_dir / "frames").resolve()
    if not source_frames.is_dir():
        raise FileNotFoundError(f"Source review frames are missing: {source_frames}")
    stage_clip_dir.mkdir(parents=True, exist_ok=True)
    stage_frames = stage_clip_dir / "frames"
    if stage_frames.is_symlink():
        if stage_frames.resolve() != source_frames:
            raise RuntimeError(
                f"Staged frames link points elsewhere: {stage_frames} -> {stage_frames.resolve()}"
            )
        return stage_frames
    if stage_frames.exists():
        raise RuntimeError(f"Refusing to replace staged frames path: {stage_frames}")
    stage_frames.symlink_to(source_frames, target_is_directory=True)
    return stage_frames


def reset_committed_stage_outputs(stage_clip_dir: Path) -> list[str]:
    """Remove stale completion artifacts before returning a staged clip to pending."""
    removed: list[str] = []
    for name in (
        "candidate_visual.json",
        "clip_analysis_markers.json",
        "detail_crop_observations.json",
        "detail_frame_observations.json",
        "local_frame_observations.json",
        "quality_verification.json",
        "visual.json",
        "vision_job.json",
    ):
        path = stage_clip_dir / name
        if path.is_file() or path.is_symlink():
            path.unlink()
            removed.append(name)
    for path in sorted(stage_clip_dir.glob("local_vision_receipt_*.json")):
        if path.is_file() or path.is_symlink():
            path.unlink()
            removed.append(path.name)
    return removed


def stage_report(
    source_path: Path, output_root: Path, *, refresh_index: bool = True
) -> dict[str, Any]:
    source = read_json(source_path)
    record = source.get("clip") if isinstance(source.get("clip"), dict) else {}
    motion = source.get("motion") if isinstance(source.get("motion"), dict) else {}
    profile = source.get("analysis_profile") if isinstance(source.get("analysis_profile"), dict) else {}
    source_clip_dir = source_path.parent
    stage_clip_dir = output_root / "clips" / source_clip_dir.name
    payload = media_analysis.build_host_chat_paths_payload(
        record=record,
        motion=motion,
        options={
            "depth": str(profile.get("depth") or "standard"),
            "vision": {"enabled": True, "provider": media_analysis.HOST_CHAT_PATHS_PROVIDER},
            "vision_nonce": time.time_ns(),
            "vision_receipt_dir": str(stage_clip_dir.resolve()),
        },
        artifacts={"clip_dir": str(source_clip_dir)},
    )
    if not payload.get("success"):
        raise RuntimeError(f"Could not build deferred vision payload for {source_path}: {payload}")

    stage_frames = link_source_frames(source_clip_dir, stage_clip_dir)
    removed_outputs = reset_committed_stage_outputs(stage_clip_dir)
    stage_analysis = stage_clip_dir / "analysis.json"
    commit_params = ((payload.get("commit_action") or {}).get("params") or {})
    commit_params["analysis_root"] = str(output_root.resolve())
    host_params = ((payload.get("host_tool_choice_hint") or {}).get("params_template") or {})
    host_params["analysis_root"] = str(output_root.resolve())
    vision_job = stage_clip_dir / "vision_job.json"

    staged = dict(source)
    staged["visual"] = payload
    staged["vision_status"] = "pending_host_analysis"
    staged["vision_token"] = payload.get("vision_token")
    staged.pop("vision_committed_at", None)
    staged["validation_stage"] = {
        "purpose": "isolated_local_ollama_vision_validation",
        "staged_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_analysis_json": str(source_path.resolve()),
        "source_verification_status": ((source.get("visual") or {}).get("verification") or {}).get("status"),
        "source_media_available": bool(
            record.get("file_path") and os.path.isfile(str(record.get("file_path")))
        ),
        "source_frames_are_referenced_read_only": True,
        "source_frames_link": str(stage_frames),
        "stale_outputs_removed": removed_outputs,
    }
    write_json(stage_analysis, staged)
    db_ingest = analysis_store.ingest_report(
        str(output_root.resolve()),
        staged,
        clip_dir=str(stage_clip_dir.resolve()),
    )
    if not db_ingest.get("success"):
        raise RuntimeError(f"Could not synchronize staged report to the canonical DB: {db_ingest}")
    write_json(vision_job, payload)
    index_status = (
        media_analysis.build_analysis_index(
            str(output_root.resolve()), update_registry=False
        )
        if refresh_index
        else {"success": True, "status": "deferred_batch_refresh"}
    )
    if not index_status.get("success"):
        raise RuntimeError(f"Could not refresh staged analysis index: {index_status}")
    return {
        "clip_name": record.get("clip_name"),
        "clip_id": record.get("clip_id"),
        "stage_analysis_json": str(stage_analysis.resolve()),
        "vision_job_json": str(vision_job.resolve()),
        "source_analysis_json": str(source_path.resolve()),
        "source_frames_link": str(stage_frames),
        "frame_count": payload.get("frame_count"),
        "frame_paths": payload.get("frame_paths"),
        "review_frame_profile": payload.get("review_frame_profile"),
        "vision_token": payload.get("vision_token"),
        "db_ingest": db_ingest,
        "index": index_status,
        "commit_action": payload.get("commit_action"),
        "frame_detail_action": payload.get("frame_detail_action"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("analysis_root", type=Path)
    parser.add_argument("output_root", type=Path)
    parser.add_argument("clip_names", nargs="+")
    args = parser.parse_args()

    analysis_root = args.analysis_root.expanduser().resolve()
    output_root = args.output_root.expanduser().resolve()
    if analysis_root == output_root:
        raise SystemExit("output_root must be separate from the source analysis root")
    if output_root in analysis_root.parents or analysis_root in output_root.parents:
        raise SystemExit("output_root and source analysis root must not contain one another")
    validation_manifest = output_root / "validation_manifest.json"
    if output_root.exists() and any(output_root.iterdir()) and not validation_manifest.is_file():
        raise SystemExit("refusing to stage into a non-empty directory without validation_manifest.json")
    reports = find_reports(analysis_root, args.clip_names)
    expected_clip_dirs = {path.parent.name for path in reports}
    existing_clip_dirs = {
        path.name for path in (output_root / "clips").iterdir() if path.is_dir()
    } if (output_root / "clips").is_dir() else set()
    unexpected_clip_dirs = sorted(existing_clip_dirs - expected_clip_dirs)
    if unexpected_clip_dirs:
        raise SystemExit(
            f"output_root contains clips outside the requested validation scope: {unexpected_clip_dirs}"
        )
    rows = [stage_report(path, output_root, refresh_index=False) for path in reports]
    index_status = media_analysis.build_analysis_index(
        str(output_root), update_registry=False
    )
    if not index_status.get("success"):
        raise RuntimeError(f"Could not refresh staged analysis index: {index_status}")
    for row in rows:
        row["index"] = index_status
    manifest = {
        "success": True,
        "status": "pending_local_vision_validation",
        "analysis_root": str(output_root),
        "clip_count": len(rows),
        "clips": rows,
    }
    manifest_path = output_root / "validation_manifest.json"
    write_json(manifest_path, manifest)
    print(json.dumps({**manifest, "manifest_path": str(manifest_path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
