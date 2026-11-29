#!/usr/bin/env python3
"""Audit persisted visual analysis, write verification sidecars, and build review batches."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List


VIDEO_SUFFIXES = {".3gp", ".avi", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mts", ".mxf", ".r3d"}
GENERIC_PATTERNS = (
    re.compile(r"\bb[_ -]?roll shot at\b", re.IGNORECASE),
    re.compile(r"\bwinter atmosphere\b", re.IGNORECASE),
    re.compile(r"\bsuitable for .*montage\b", re.IGNORECASE),
    re.compile(r"\bcheck (?:start|end) stability\b", re.IGNORECASE),
)
TECHNICAL_PATTERN = re.compile(
    r"\b(?:\d+(?:\.\d+)?\s*(?:s|fps|p)|[248]k|h\.?26[45]|hevc|rec\.?\s*709|rec\.?\s*2020|"
    r"10-bit|8-bit|4:2:[024]|apple log|bt2020nc|full range)\b",
    re.IGNORECASE,
)


def read_required_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"Could not read required JSON file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed required JSON file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Required JSON file must contain an object: {path}")
    return data


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def is_video_path(value: Any) -> bool:
    return Path(str(value or "")).suffix.lower() in VIDEO_SUFFIXES


def integral_index(value: Any, *, minimum: int = 1) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or not numeric.is_integer():
        return None
    parsed = int(numeric)
    return parsed if parsed >= minimum else None


def normalized_summary_fingerprint(text: str) -> str:
    value = str(text or "").lower()
    value = re.sub(r"\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b", " <date> ", value)
    value = re.sub(r"\b\d+(?:\.\d+)?\s*(?:seconds?|secs?|s)\b", " <duration> ", value)
    value = TECHNICAL_PATTERN.sub(" <technical> ", value)
    value = re.sub(r"\d+", " <n> ", value)
    value = re.sub(r"[^a-z0-9\u3400-\u9fff<>]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:20] if value else ""


def clip_record(clip_dir: Path) -> Dict[str, Any] | None:
    analysis_path = clip_dir / "analysis.json"
    if not analysis_path.is_file():
        return None
    analysis = read_required_json(analysis_path)
    clip = analysis.get("clip") if isinstance(analysis.get("clip"), dict) else {}
    file_path = clip.get("file_path")
    if not is_video_path(file_path):
        return None
    visual_path = clip_dir / "visual.json"
    visual = read_required_json(visual_path) if visual_path.is_file() else {}
    if not visual and isinstance(analysis.get("visual"), dict):
        candidate = analysis.get("visual") or {}
        if candidate.get("status") != "pending_host_analysis":
            visual = dict(candidate)
    frames = sorted(str(path.resolve()) for path in (clip_dir / "frames").glob("*") if path.suffix.lower() in {".jpg", ".jpeg", ".png"})
    summary = str(visual.get("clip_summary") or "").strip()
    shots = [row for row in (visual.get("shot_descriptions") or []) if isinstance(row, dict)]
    sidecar_path = clip_dir / "quality_verification.json"
    verification = read_required_json(sidecar_path) if sidecar_path.is_file() else {}
    visual_verification = visual.get("verification") if isinstance(visual.get("verification"), dict) else {}
    if not verification:
        verification = visual_verification
    strict_metrics = visual_verification.get("metrics") if isinstance(visual_verification.get("metrics"), dict) else {}
    expected_frame_count = integral_index(
        strict_metrics.get("frame_count") if "frame_count" in strict_metrics else len(frames),
        minimum=0,
    )
    if expected_frame_count is None:
        expected_frame_count = len(frames)
    return {
        "clip_dir": str(clip_dir.resolve()),
        "analysis_json": str(analysis_path.resolve()),
        "visual_json": str(visual_path.resolve()) if visual_path.is_file() else None,
        "clip_id": clip.get("clip_id"),
        "clip_name": clip.get("clip_name") or Path(str(file_path)).name,
        "file_path": file_path,
        "duration_seconds": clip.get("duration_seconds"),
        "frame_paths": frames,
        "summary": summary,
        "summary_fingerprint": normalized_summary_fingerprint(summary),
        "shots": shots,
        "visual": visual,
        "stored_verification": verification,
        "visual_verification": visual_verification,
        "expected_frame_count": expected_frame_count,
    }


def scan_records(analysis_root: Path) -> List[Dict[str, Any]]:
    clips_root = analysis_root / "clips"
    if not clips_root.is_dir():
        raise FileNotFoundError(f"No clips directory under analysis root: {clips_root}")
    records: List[Dict[str, Any]] = []
    for clip_dir in sorted(path for path in clips_root.iterdir() if path.is_dir()):
        record = clip_record(clip_dir)
        if record:
            records.append(record)
    return records


def nonempty_text(value: Any, minimum: int = 4) -> bool:
    return len(str(value or "").strip()) >= minimum


def assess_record(record: Dict[str, Any], duplicate_counts: Counter[str], duplicate_threshold: int) -> Dict[str, Any]:
    visual = record["visual"]
    reasons: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    preserved_manual_status = ""
    if not visual:
        status = "pending"
        reasons.append({"code": "NO_VISUAL_RESULT", "message": "No committed visual analysis exists."})
    else:
        status = "unverified"
        stored = record.get("stored_verification") or {}
        stored_reasons = stored.get("reasons") if isinstance(stored.get("reasons"), list) else []
        visual_verification = visual.get("verification") if isinstance(visual.get("verification"), dict) else {}
        if stored.get("status") == "verified" and stored.get("passed") is True:
            status = "verified"
        elif stored.get("status") == "semantic_mismatch" and stored.get("passed") is False:
            status = "semantic_mismatch"
            preserved_manual_status = status
            reasons.extend(stored_reasons)
        elif stored.get("status") == "rejected":
            status = "rejected"
            preserved_manual_status = status
            reasons.extend(stored_reasons)
        elif visual_verification.get("status") == "verified" and visual_verification.get("passed") is True:
            status = "verified"

        evidence = visual.get("evidence") if isinstance(visual.get("evidence"), dict) else {}
        reviewed = evidence.get("reviewed_frame_indices") if isinstance(evidence.get("reviewed_frame_indices"), list) else []
        observations = evidence.get("frame_observations") if isinstance(evidence.get("frame_observations"), list) else []
        if not reviewed or not observations:
            reasons.append({"code": "NO_FRAME_REVIEW_EVIDENCE", "message": "The result does not identify reviewed frames and concrete frame observations."})
        expected_frame_count = integral_index(record.get("expected_frame_count"), minimum=0) or 0
        expected_indices = set(range(1, expected_frame_count + 1))
        reviewed_indices = set()
        observation_indices = set()
        for value in reviewed:
            index = integral_index(value)
            if index is not None:
                reviewed_indices.add(index)
        for observation in observations:
            if not isinstance(observation, dict) or len(str(observation.get("observation") or "").strip()) < 12:
                continue
            index = integral_index(observation.get("frame_index"))
            if index is not None:
                observation_indices.add(index)
        if expected_indices and reviewed_indices != expected_indices:
            reasons.append({
                "code": "INCOMPLETE_FRAME_REVIEW",
                "message": f"Reviewed frame indices cover {len(reviewed_indices)}/{expected_frame_count} supplied frames.",
            })
        if expected_indices and observation_indices != expected_indices:
            reasons.append({
                "code": "INCOMPLETE_FRAME_OBSERVATIONS",
                "message": f"Concrete observations cover {len(observation_indices)}/{expected_frame_count} supplied frames.",
            })
        strict_verification = record.get("visual_verification") if isinstance(record.get("visual_verification"), dict) else {}
        strict_metrics = strict_verification.get("metrics") if isinstance(strict_verification.get("metrics"), dict) else {}
        receipt_frame_count = integral_index(
            strict_metrics.get("local_vision_receipt_frame_count"), minimum=0
        )
        if receipt_frame_count is None:
            receipt_frame_count = -1
        if strict_metrics.get("local_vision_receipt_required") is True and (
            strict_metrics.get("local_vision_receipt_valid") is not True
            or receipt_frame_count != expected_frame_count
        ):
            reasons.append({
                "code": "INVALID_LOCAL_VISION_RECEIPT",
                "message": "The required local vision receipt is incomplete or invalid.",
            })

        shots = record.get("shots") or []
        if not shots:
            reasons.append({"code": "NO_SHOT_DESCRIPTIONS", "message": "No shot-level descriptions were committed."})
        concrete_shots = 0
        for shot in shots:
            content = shot.get("content") if isinstance(shot.get("content"), dict) else {}
            subject = content.get("primary_subject") if isinstance(content.get("primary_subject"), dict) else {}
            visual_block = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
            if all((
                nonempty_text(shot.get("description"), 20),
                nonempty_text(subject.get("description")),
                nonempty_text(content.get("action")),
                nonempty_text(visual_block.get("composition_notes")),
            )):
                concrete_shots += 1
        if shots and concrete_shots != len(shots):
            reasons.append({"code": "INCOMPLETE_SHOT_DETAIL", "message": f"Only {concrete_shots}/{len(shots)} shots contain concrete subject, action, composition, and description fields."})

        combined = " ".join([record.get("summary") or ""] + [str(row.get("description") or "") for row in shots])
        matched = [pattern.pattern for pattern in GENERIC_PATTERNS if pattern.search(combined)]
        if matched:
            reasons.append({"code": "GENERIC_TEMPLATE_LANGUAGE", "message": "The result contains known generic template language.", "patterns": matched})

        fingerprint = record.get("summary_fingerprint") or ""
        duplicate_count = int(duplicate_counts.get(fingerprint, 0)) if fingerprint else 0
        if duplicate_count >= duplicate_threshold:
            reasons.append({"code": "DUPLICATE_SUMMARY_FAMILY", "message": f"Normalized summary is shared by {duplicate_count} clips.", "family_size": duplicate_count})

        if preserved_manual_status:
            status = preserved_manual_status
        elif reasons:
            status = "rejected_template" if any(row["code"] in {"GENERIC_TEMPLATE_LANGUAGE", "DUPLICATE_SUMMARY_FAMILY"} for row in reasons) else "unverified"
        elif status != "verified":
            warnings.append({"code": "NO_STRICT_VERIFICATION", "message": "Content appears detailed but has no successful strict verification record."})

    if not record.get("frame_paths"):
        reasons.append({"code": "NO_REVIEW_FRAMES", "message": "No reusable JPG/PNG review frames exist in this analysis root; resample before strict review."})
        status = "requires_resample"

    return {
        "status": status,
        "passed": status == "verified",
        "reasons": reasons,
        "warnings": warnings,
        "metrics": {
            "frame_count": len(record.get("frame_paths") or []),
            "shot_count": len(record.get("shots") or []),
            "duplicate_family_size": int(duplicate_counts.get(record.get("summary_fingerprint") or "", 0)),
        },
    }


def safe_cell(value: Any) -> str:
    return str(value or "").replace("|", "\\|").replace("\n", " ").strip()


def shot_time(row: Dict[str, Any]) -> str:
    start = row.get("time_seconds_start")
    end = row.get("time_seconds_end")
    if start is None and end is None:
        return "unknown"
    return f"{start if start is not None else '?'}-{end if end is not None else '?'}s"


def report_markdown(records: List[Dict[str, Any]], audit_rows: List[Dict[str, Any]], analysis_root: Path) -> str:
    counts = Counter(row["quality"]["status"] for row in audit_rows)
    lines = [
        "# Visual Analysis Quality Report",
        "",
        f"Analysis root: `{analysis_root}`",
        "",
        "## Coverage",
        "",
        "| Status | Clips |",
        "|---|---:|",
    ]
    for status, count in sorted(counts.items()):
        lines.append(f"| {status} | {count} |")
    lines.extend(["", "## Clip index", "", "| Clip | Status | Frames | Summary |", "|---|---|---:|---|"])
    by_dir = {row["clip_dir"]: row for row in audit_rows}
    for record in records:
        audit = by_dir[record["clip_dir"]]
        lines.append(f"| {safe_cell(record['clip_name'])} | {audit['quality']['status']} | {len(record['frame_paths'])} | {safe_cell(record['summary']) or 'No visual summary'} |")

    lines.extend(["", "## Verified clip detail", ""])
    verified = [record for record in records if by_dir[record["clip_dir"]]["quality"]["status"] == "verified"]
    if not verified:
        lines.append("No clip currently passes strict visual verification.")
    for record in verified:
        visual = record["visual"]
        lines.extend([
            "",
            f"### {record['clip_name']}",
            "",
            safe_cell(record["summary"]),
            "",
            "| Time | Visible content | Camera / light | Editorial / QC |",
            "|---|---|---|---|",
        ])
        for shot in record.get("shots") or []:
            content = shot.get("content") if isinstance(shot.get("content"), dict) else {}
            visual_block = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
            editorial = shot.get("editorial") if isinstance(shot.get("editorial"), dict) else {}
            visible = "; ".join(filter(None, [safe_cell(shot.get("description")), safe_cell(content.get("action")), safe_cell(content.get("location"))]))
            camera = "; ".join(filter(None, [safe_cell(visual_block.get("shot_size")), safe_cell(visual_block.get("camera_motion")), safe_cell(visual_block.get("lighting")), safe_cell(visual_block.get("composition_notes"))]))
            edit_qc = "; ".join(filter(None, [safe_cell(editorial.get("editorial_role")), safe_cell(editorial.get("select_potential")), safe_cell(", ".join(shot.get("qc_flags") or []))]))
            lines.append(f"| {shot_time(shot)} | {visible} | {camera} | {edit_qc} |")
        notes = visual.get("editing_notes") if isinstance(visual.get("editing_notes"), dict) else {}
        if notes.get("best_moments"):
            lines.extend(["", f"Best moments: {safe_cell('; '.join(str(item) for item in notes['best_moments']))}"])
        if notes.get("search_tags"):
            lines.extend(["", f"Tags: {safe_cell(', '.join(str(item) for item in notes['search_tags']))}"])
    lines.append("")
    return "\n".join(lines)


def build_batches(
    records: List[Dict[str, Any]],
    audit_rows: List[Dict[str, Any]],
    output_dir: Path,
    batch_size: int,
    path_contains: Iterable[str] = (),
) -> List[str]:
    by_dir = {row["clip_dir"]: row for row in audit_rows}
    pending = [
        record for record in records
        if by_dir[record["clip_dir"]]["quality"]["status"] not in {"verified", "requires_resample"}
    ]
    filters = [str(value).strip().lower() for value in path_contains if str(value).strip()]
    if filters:
        pending = [record for record in pending if any(value in str(record.get("file_path") or "").lower() for value in filters)]
    batches_dir = output_dir / "review_batches"
    batches_dir.mkdir(parents=True, exist_ok=True)
    written: List[str] = []
    for offset in range(0, len(pending), batch_size):
        batch_records = pending[offset:offset + batch_size]
        batch_index = offset // batch_size + 1
        path = batches_dir / f"batch_{batch_index:03d}.json"
        payload = {
            "schema_version": "1.0",
            "batch_index": batch_index,
            "clip_count": len(batch_records),
            "instructions": (
                "First run restage_visual_review.py --apply for this manifest. Then use each pending payload's "
                "local_vision_actions to inspect every generated review_1920 frame; frame_paths in this manifest "
                "identify preserved full-resolution sources and are not the normal inspection input. "
                "Produce an independent frame-grounded visual result for each clip. "
                "Do not infer visible content from file, directory, bin, date, camera, or technical metadata. "
                "Do not submit a clip until its strict quality check passes."
            ),
            "clips": [
                {
                    "clip_id": record.get("clip_id"),
                    "clip_name": record.get("clip_name"),
                    "analysis_json": record.get("analysis_json"),
                    "clip_dir": record.get("clip_dir"),
                    "frame_paths": record.get("frame_paths"),
                    "previous_status": by_dir[record["clip_dir"]]["quality"]["status"],
                    "previous_reasons": by_dir[record["clip_dir"]]["quality"]["reasons"],
                }
                for record in batch_records
            ],
        }
        write_json(path, payload)
        written.append(str(path.resolve()))
    return written


def run(args: argparse.Namespace) -> Dict[str, Any]:
    analysis_root = Path(args.analysis_root).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    clips_root = analysis_root / "clips"
    try:
        output_dir.relative_to(clips_root)
    except ValueError:
        pass
    else:
        raise ValueError("output_dir must not be inside the analysis clips directory")
    if not 1 <= int(args.batch_size) <= 15:
        raise ValueError("batch_size must be between 1 and 15 clips")
    output_dir.mkdir(parents=True, exist_ok=True)
    records = scan_records(analysis_root)
    duplicate_counts = Counter(record["summary_fingerprint"] for record in records if record["summary_fingerprint"])
    audit_rows: List[Dict[str, Any]] = []
    for record in records:
        quality = assess_record(record, duplicate_counts, args.duplicate_threshold)
        row = {
            "clip_dir": record["clip_dir"],
            "clip_id": record.get("clip_id"),
            "clip_name": record.get("clip_name"),
            "file_path": record.get("file_path"),
            "summary_fingerprint": record.get("summary_fingerprint"),
            "quality": quality,
        }
        audit_rows.append(row)
        if args.write_sidecars:
            write_json(Path(record["clip_dir"]) / "quality_verification.json", {
                "schema_version": "1.0",
                "source": "visual_analysis_quality_audit",
                **quality,
            })

    counts = Counter(row["quality"]["status"] for row in audit_rows)
    audit_payload = {
        "schema_version": "1.0",
        "analysis_root": str(analysis_root),
        "clip_count": len(records),
        "counts": dict(sorted(counts.items())),
        "duplicate_threshold": args.duplicate_threshold,
        "clips": audit_rows,
    }
    audit_json = output_dir / "visual_quality_audit.json"
    audit_md = output_dir / "visual_quality_audit.md"
    report_md = output_dir / "verified_visual_report.md"
    write_json(audit_json, audit_payload)
    audit_md.write_text(report_markdown(records, audit_rows, analysis_root), encoding="utf-8")
    report_md.write_text(report_markdown(records, audit_rows, analysis_root), encoding="utf-8")
    batches = build_batches(
        records,
        audit_rows,
        output_dir,
        args.batch_size,
        getattr(args, "batch_path_contains", []) or [],
    ) if args.build_batches else []
    quality_by_dir = {row["clip_dir"]: row["quality"] for row in audit_rows}
    resample_required = [
        {
            "clip_id": record.get("clip_id"),
            "clip_name": record.get("clip_name"),
            "file_path": record.get("file_path"),
            "analysis_json": record.get("analysis_json"),
            "clip_dir": record.get("clip_dir"),
        }
        for record in records
        if quality_by_dir[record["clip_dir"]]["status"] == "requires_resample"
    ]
    resample_path = output_dir / "resample_required.json"
    write_json(resample_path, {
        "schema_version": "1.0",
        "clip_count": len(resample_required),
        "instructions": "Run a fresh visual analyze action for these clips to recreate frame_paths and a current vision_token before strict review.",
        "clips": resample_required,
    })
    return {
        "success": True,
        "analysis_root": str(analysis_root),
        "clip_count": len(records),
        "counts": dict(sorted(counts.items())),
        "audit_json": str(audit_json),
        "audit_markdown": str(audit_md),
        "verified_report": str(report_md),
        "resample_required": str(resample_path),
        "resample_required_count": len(resample_required),
        "batch_count": len(batches),
        "batches": batches,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("analysis_root", help="Project analysis root containing clips/*/analysis.json")
    parser.add_argument("--output-dir", required=True, help="Directory for audit, report, and optional batch manifests")
    parser.add_argument("--duplicate-threshold", type=int, default=3, help="Reject normalized summary families at or above this size")
    parser.add_argument("--write-sidecars", action="store_true", help="Write quality_verification.json beside each clip without changing visual.json")
    parser.add_argument("--build-batches", action="store_true", help="Create review batch manifests for every non-verified video clip")
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--batch-path-contains", action="append", default=[], help="When building batches, include only source paths containing this text; repeat for multiple groups")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    if args.batch_size > 15:
        parser.error("--batch-size must be at most 15")
    if args.duplicate_threshold < 2:
        parser.error("--duplicate-threshold must be at least 2")
    try:
        result = run(args)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
