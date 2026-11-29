#!/usr/bin/env python3
"""Restage selected clips for strict host-chat visual review using existing frames."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src.utils import analysis_store, media_analysis  # noqa: E402


def read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def parse_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def parse_integral(value: Any, *, minimum: int = 0) -> int | None:
    parsed = parse_float(value)
    if parsed is None or not parsed.is_integer():
        return None
    integer = int(parsed)
    return integer if integer >= minimum else None


def available_frames(clip_dir: Path) -> List[Path]:
    frames_root = clip_dir / "frames"
    sampled = sorted(
        path.resolve()
        for path in frames_root.glob("sampled_*")
        if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png"}
    )
    if sampled:
        return sampled
    return sorted(
        path.resolve()
        for path in frames_root.glob("*")
        if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png"}
    )


def frame_metadata(report: Dict[str, Any], frames: List[Path]) -> List[Dict[str, Any]]:
    motion = report.get("motion") if isinstance(report.get("motion"), dict) else {}
    existing_rows = motion.get("analysis_keyframes") if isinstance(motion.get("analysis_keyframes"), list) else []
    by_name: Dict[str, Dict[str, Any]] = {}
    for row in existing_rows:
        if not isinstance(row, dict):
            continue
        path = row.get("frame_path")
        if path:
            by_name[Path(str(path)).name] = row
    rows: List[Dict[str, Any]] = []
    for index, path in enumerate(frames, 1):
        source = by_name.get(path.name, {})
        row: Dict[str, Any] = {
            "frame_index": index,
            "frame_path": str(path),
            "time_seconds": parse_float(source.get("time_seconds")),
            "selection_reason": source.get("selection_reason") or "restaged_existing_frame",
        }
        for key in ("shot_index", "boundary_role", "cut_index", "cut_time_seconds", "delta_from_previous"):
            if source.get(key) not in (None, ""):
                row[key] = source.get(key)
        rows.append(row)
    return rows


def shot_table(report: Dict[str, Any], metadata: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    readthrough = report.get("readthrough") if isinstance(report.get("readthrough"), dict) else {}
    cut_analysis = readthrough.get("cut_analysis") if isinstance(readthrough.get("cut_analysis"), dict) else {}
    if not cut_analysis:
        motion = report.get("motion") if isinstance(report.get("motion"), dict) else {}
        cut_analysis = motion.get("cut_analysis") if isinstance(motion.get("cut_analysis"), dict) else {}
    ranges = [row for row in (cut_analysis.get("shot_ranges") or []) if isinstance(row, dict)]
    if not ranges:
        clip = report.get("clip") if isinstance(report.get("clip"), dict) else {}
        duration = parse_float(clip.get("duration_seconds"))
        if duration is None:
            times = [row.get("time_seconds") for row in metadata if row.get("time_seconds") is not None]
            duration = max(times) if times else 0.0
        ranges = [{"index": 1, "start": 0.0, "end": duration}]
    table: List[Dict[str, Any]] = []
    for position, row in enumerate(ranges, 1):
        index = parse_integral(row.get("index", position))
        if index is None:
            index = position
        start = parse_float(row.get("start"))
        end = parse_float(row.get("end"))
        if start is None:
            start = 0.0
        if end is None:
            end = start
        frame_indices: List[int] = []
        for item in metadata:
            seconds = parse_float(item.get("time_seconds"))
            if seconds is None:
                continue
            if start <= seconds < end or (seconds == end and position == len(ranges)):
                frame_indices.append(int(item["frame_index"]))
        if not frame_indices and len(ranges) == 1:
            frame_indices = [int(item["frame_index"]) for item in metadata]
        table.append({
            "shot_index": index,
            "time_seconds_start": start,
            "time_seconds_end": end,
            "duration_seconds": max(0.0, end - start),
            "frame_indices": frame_indices,
            "has_in_shot_frame": bool(frame_indices),
        })
    return table


def restage_payload(report: Dict[str, Any], clip_dir: Path, frames: List[Path]) -> Dict[str, Any]:
    metadata = frame_metadata(report, frames)
    motion = dict(report.get("motion") or {}) if isinstance(report.get("motion"), dict) else {}
    motion["analysis_keyframes"] = [
        {
            **{key: value for key, value in row.items() if key != "frame_index"},
            "index": row["frame_index"],
        }
        for row in metadata
    ]
    if not isinstance(motion.get("cut_analysis"), dict):
        readthrough = report.get("readthrough") if isinstance(report.get("readthrough"), dict) else {}
        cut_analysis = readthrough.get("cut_analysis") if isinstance(readthrough.get("cut_analysis"), dict) else {}
        if cut_analysis:
            motion["cut_analysis"] = cut_analysis
    profile = report.get("analysis_profile") if isinstance(report.get("analysis_profile"), dict) else {}
    payload = media_analysis.build_host_chat_paths_payload(
        record=report.get("clip") if isinstance(report.get("clip"), dict) else {},
        motion=motion,
        options={
            "depth": str(profile.get("depth") or "standard"),
            "vision": {"enabled": True, "provider": media_analysis.HOST_CHAT_PATHS_PROVIDER},
            "vision_nonce": time.time_ns(),
        },
        artifacts={"clip_dir": str(clip_dir.resolve())},
    )
    if not payload.get("success"):
        return payload
    payload["restaged_from_existing_frames"] = True
    payload["clip_dir"] = str(clip_dir.resolve())
    return payload


def _validated_clip_context(entry: Dict[str, Any]) -> tuple[Path | None, Path | None, str | None]:
    raw_clip_dir = str(entry.get("clip_dir") or "").strip()
    if not raw_clip_dir:
        return None, None, "clip_dir is required"
    clip_dir = Path(raw_clip_dir).expanduser().resolve()
    if clip_dir.parent.name != "clips":
        return None, None, "clip_dir must be a direct child of an analysis root's clips directory"
    analysis_root = clip_dir.parent.parent
    expected_analysis = clip_dir / "analysis.json"
    listed_analysis = entry.get("analysis_json")
    if listed_analysis and Path(str(listed_analysis)).expanduser().resolve() != expected_analysis:
        return None, None, "analysis_json does not match clip_dir"
    return clip_dir, analysis_root, None


def _remove_stale_review_outputs(clip_dir: Path) -> List[str]:
    removed: List[str] = []
    for name in (
        "candidate_visual.json",
        "clip_analysis_markers.json",
        "detail_crop_observations.json",
        "detail_frame_observations.json",
        "local_frame_observations.json",
        "visual.json",
    ):
        path = clip_dir / name
        if path.is_file() or path.is_symlink():
            path.unlink()
            removed.append(name)
    for path in sorted(clip_dir.glob("local_vision_receipt_*.json")):
        if path.is_file() or path.is_symlink():
            path.unlink()
            removed.append(path.name)
    return removed


def restage_clip(
    entry: Dict[str, Any], *, apply: bool, refresh_index: bool = True
) -> Dict[str, Any]:
    clip_dir, analysis_root, context_error = _validated_clip_context(entry)
    if context_error or clip_dir is None or analysis_root is None:
        return {"success": False, "clip_dir": str(entry.get("clip_dir") or ""), "error": context_error}
    analysis_path = clip_dir / "analysis.json"
    if not analysis_path.is_file():
        return {"success": False, "clip_dir": str(clip_dir), "error": "analysis.json not found"}
    report = read_json(analysis_path)
    if not report or not isinstance(report.get("clip"), dict):
        return {"success": False, "clip_dir": str(clip_dir), "error": "analysis.json is invalid or missing its clip record"}
    entry_clip_id = entry.get("clip_id")
    report_clip_id = (report.get("clip") or {}).get("clip_id")
    if entry_clip_id and str(entry_clip_id) != str(report_clip_id or ""):
        return {"success": False, "clip_dir": str(clip_dir), "error": "batch clip_id does not match analysis.json"}
    frames = available_frames(clip_dir)
    if not frames:
        return {"success": False, "clip_dir": str(clip_dir), "error": "no existing review frames"}
    preview_metadata = frame_metadata(report, frames)
    preview_shots = shot_table(report, preview_metadata)
    result = {
        "success": True,
        "applied": apply,
        "clip_id": (report.get("clip") or {}).get("clip_id") if isinstance(report.get("clip"), dict) else None,
        "clip_name": (report.get("clip") or {}).get("clip_name") if isinstance(report.get("clip"), dict) else entry.get("clip_name"),
        "clip_dir": str(clip_dir),
        "frame_count": len(frames),
        "shot_count": len(preview_shots),
        "vision_token": None,
    }
    if not apply:
        return result

    pending = restage_payload(report, clip_dir, frames)
    if not pending.get("success"):
        return {
            **result,
            "success": False,
            "error": pending.get("error") or "could not build bounded review payload",
            "payload_status": pending.get("status"),
        }
    result["shot_count"] = len(pending["shot_table"])
    result["vision_token"] = pending["vision_token"]

    analysis_backup = clip_dir / "analysis.pre_strict_restage.json"
    if not analysis_backup.exists():
        shutil.copy2(analysis_path, analysis_backup)
    visual_path = clip_dir / "visual.json"
    visual_backup = clip_dir / "visual.unverified_pre_strict_restage.json"
    if visual_path.exists():
        if not visual_backup.exists():
            shutil.copy2(visual_path, visual_backup)

    report["visual"] = pending
    report["vision_status"] = "pending_host_analysis"
    report["vision_token"] = pending["vision_token"]
    report.pop("vision_committed_at", None)
    db_ingest = analysis_store.ingest_report(
        str(analysis_root), report, clip_dir=str(clip_dir)
    )
    if not db_ingest.get("success"):
        return {
            **result,
            "success": False,
            "error": "could not synchronize pending restage to the canonical analysis DB",
            "db_ingest": db_ingest,
        }

    removed_outputs = _remove_stale_review_outputs(clip_dir)
    write_json(analysis_path, report)
    write_json(clip_dir / "quality_verification.json", {
        "schema_version": "1.0",
        "source": "strict_visual_restage",
        "status": "pending_reanalysis",
        "passed": False,
        "vision_token": pending["vision_token"],
        "frame_count": len(frames),
        "shot_count": len(pending["shot_table"]),
        "previous_visual_backup": str(visual_backup) if visual_backup.exists() else None,
        "previous_analysis_backup": str(analysis_backup),
    })
    index_status = (
        media_analysis.build_analysis_index(str(analysis_root))
        if refresh_index
        else {"success": True, "status": "deferred_batch_refresh"}
    )
    if not index_status.get("success"):
        return {
            **result,
            "success": False,
            "error": "pending restage was written but the derived analysis index could not be refreshed",
            "db_ingest": db_ingest,
            "index": index_status,
        }
    result.update({
        "analysis_json": str(analysis_path),
        "analysis_backup": str(analysis_backup),
        "visual_backup": str(visual_backup) if visual_backup.exists() else None,
        "review_frame_profile": pending.get("review_frame_profile"),
        "removed_outputs": removed_outputs,
        "db_ingest": db_ingest,
        "index": index_status,
    })
    return result


def run(batch_manifest: Path, output_path: Path, *, apply: bool) -> Dict[str, Any]:
    batch_manifest = batch_manifest.expanduser().resolve()
    output_path = output_path.expanduser().resolve()
    if batch_manifest == output_path:
        raise ValueError("output path must not overwrite the input batch manifest")
    batch = read_json(batch_manifest)
    clips = batch.get("clips")
    if not isinstance(clips, list) or not clips:
        raise ValueError("batch manifest requires a non-empty clips list")
    if len(clips) > 15:
        raise ValueError("batch manifest may contain at most 15 clips")
    identities = set()
    for offset, entry in enumerate(clips):
        if not isinstance(entry, dict):
            raise ValueError(f"clips[{offset}] must be a JSON object")
        identity = str(entry.get("clip_dir") or "").strip()
        if not identity:
            raise ValueError(f"clips[{offset}] requires clip_dir")
        normalized_identity = str(Path(identity).expanduser().resolve())
        if normalized_identity in identities:
            raise ValueError(f"clips[{offset}] duplicates an earlier clip target")
        identities.add(normalized_identity)

    def _invoke(
        entry: Dict[str, Any], *, should_apply: bool, refresh_index: bool = True
    ) -> Dict[str, Any]:
        try:
            return restage_clip(
                entry, apply=should_apply, refresh_index=refresh_index
            )
        except Exception as exc:  # noqa: BLE001 - preserve one result per validated clip
            return {
                "success": False,
                "clip_dir": str(entry.get("clip_dir") or ""),
                "error": f"{type(exc).__name__}: {exc}",
            }

    preflight = [_invoke(entry, should_apply=False) for entry in clips]
    results = (
        [_invoke(entry, should_apply=True, refresh_index=False) for entry in clips]
        if apply and all(row.get("success") for row in preflight)
        else preflight
    )
    if apply:
        rows_by_root: Dict[Path, List[Dict[str, Any]]] = {}
        for row in results:
            if row.get("success") and row.get("applied"):
                root = Path(str(row["clip_dir"])).resolve().parent.parent
                rows_by_root.setdefault(root, []).append(row)
        for root, root_rows in rows_by_root.items():
            try:
                index_status = media_analysis.build_analysis_index(str(root))
            except Exception as exc:  # noqa: BLE001 - report batch refresh failure per clip
                index_status = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
            for row in root_rows:
                row["index"] = index_status
                if not index_status.get("success"):
                    row["success"] = False
                    row["error"] = (
                        "pending restage was written but the shared derived analysis index "
                        "could not be refreshed"
                    )
    payload = {
        "schema_version": "1.0",
        "success": all(row.get("success") for row in results),
        "mode": "apply" if apply else "dry_run",
        "batch_manifest": str(batch_manifest.resolve()),
        "clip_count": len(results),
        "successful_clip_count": sum(1 for row in results if row.get("success")),
        "failed_clip_count": sum(1 for row in results if not row.get("success")),
        "clips": results,
    }
    write_json(output_path, payload)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_manifest", help="Review batch JSON created by visual_analysis_quality.py")
    parser.add_argument("--output", required=True, help="Path for the restage result manifest")
    parser.add_argument("--apply", action="store_true", help="Back up old analysis and visual JSON, then write pending strict-review payloads")
    args = parser.parse_args()
    batch_manifest = Path(args.batch_manifest).expanduser().resolve()
    if not batch_manifest.is_file():
        parser.error(f"batch manifest not found: {batch_manifest}")
    try:
        result = run(batch_manifest, Path(args.output).expanduser().resolve(), apply=args.apply)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
