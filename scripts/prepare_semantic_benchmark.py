#!/usr/bin/env python3
"""Prepare an isolated, frame-grounded local vision benchmark."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATABASE_ROOT = PROJECT_ROOT / "semantic_databases"
LEGACY_ANALYSIS_ROOT = Path(
    os.environ.get(
        "MONTAGE_LEGACY_ANALYSIS_ROOT",
        str(Path.home() / "Documents" / "davinci-resolve-mcp-analysis"),
    )
)
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".mxf", ".mts", ".m2ts", ".mkv", ".avi", ".webm"}
DEFAULT_SAMPLE_FRACTIONS = (0.05, 0.20, 0.35, 0.50, 0.65, 0.80, 0.95)
EXPECTED_SPLITS = ("development", "validation", "holdout")
MIN_HOLDOUT_ITERATION = 91


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_benchmark_output(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if is_relative_to(resolved, DEFAULT_DATABASE_ROOT):
        raise ValueError(f"Benchmark output must not be inside the production database root: {DEFAULT_DATABASE_ROOT}")
    if is_relative_to(resolved, LEGACY_ANALYSIS_ROOT):
        raise ValueError(f"Benchmark output must not be inside the legacy Resolve analysis root: {LEGACY_ANALYSIS_ROOT}")
    expected_root = (PROJECT_ROOT / "benchmarks").resolve()
    if not is_relative_to(resolved, expected_root):
        raise ValueError(f"Benchmark output must stay under: {expected_root}")
    return resolved


def run_command(argv: list[str], *, timeout: int = 300) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def require_media_tools() -> None:
    missing = [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]
    if missing:
        raise RuntimeError(f"Missing required media tools: {', '.join(missing)}")


def probe_video(path: Path) -> dict[str, Any]:
    code, stdout, stderr = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_entries",
            "format=duration,size:stream=index,codec_type,codec_name,width,height,avg_frame_rate,color_primaries,color_transfer,color_space",
            str(path),
        ],
        timeout=180,
    )
    if code != 0:
        return {"success": False, "error": stderr.strip() or "ffprobe failed"}
    try:
        raw = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        return {"success": False, "error": f"ffprobe returned invalid JSON: {exc}"}
    video = next(
        (row for row in raw.get("streams") or [] if isinstance(row, dict) and row.get("codec_type") == "video"),
        {},
    )
    try:
        duration = float((raw.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "success": True,
        "duration_seconds": round(max(0.0, duration), 6),
        "width": video.get("width"),
        "height": video.get("height"),
        "codec": video.get("codec_name"),
        "avg_frame_rate": video.get("avg_frame_rate"),
        "color_primaries": video.get("color_primaries"),
        "color_transfer": video.get("color_transfer"),
        "color_space": video.get("color_space"),
    }


def scaled_filter(max_edge: int) -> str:
    return (
        f"scale='if(gt(iw,ih),min({max_edge},iw),-2)':"
        f"'if(gt(iw,ih),-2,min({max_edge},ih))'"
    )


def extract_frame(source: Path, output: Path, *, time_seconds: float, max_edge: int | None) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
    ]
    if time_seconds > 0:
        argv += ["-ss", f"{time_seconds:.6f}"]
    argv += ["-i", str(source), "-map_metadata", "-1"]
    if max_edge is not None:
        argv += ["-vf", scaled_filter(max_edge)]
    argv += ["-frames:v", "1", "-q:v", "3" if max_edge is not None else "2", str(output)]
    code, _stdout, stderr = run_command(argv, timeout=300)
    if code != 0 or not output.is_file():
        raise RuntimeError(stderr.strip() or f"Failed to extract frame: {source}")


def sample_times(duration: float, fractions: tuple[float, ...]) -> list[float]:
    duration = max(0.0, duration)
    if duration <= 0.05:
        return [0.0 for _ in fractions]
    inset = min(0.25, duration * 0.02)
    usable = max(0.0, duration - 2 * inset)
    return [round(min(duration, inset + usable * fraction), 6) for fraction in fractions]


def build_inventory(source_dir: Path, output: Path) -> dict[str, Any]:
    require_media_tools()
    source_dir = source_dir.expanduser().resolve()
    output = validate_benchmark_output(output)
    if not source_dir.is_dir():
        raise ValueError(f"Source directory not found: {source_dir}")
    videos: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for path in sorted(source_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        probe = probe_video(path)
        if not probe.get("success"):
            failures.append({"source_path": str(path), "error": str(probe.get("error"))})
            continue
        stat = path.stat()
        videos.append(
            {
                "source_path": str(path.resolve()),
                "file_name": path.name,
                "size_bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                **probe,
            }
        )
    manifest = {
        "schema_version": 1,
        "created_at": utc_now(),
        "source_dir": str(source_dir),
        "video_count": len(videos),
        "failure_count": len(failures),
        "videos": videos,
        "failures": failures,
    }
    manifest["inventory_sha256"] = canonical_sha256(manifest)
    write_json(output, manifest)
    return manifest


def build_preview(inventory_path: Path, output_dir: Path, *, frames_per_video: int, max_edge: int) -> dict[str, Any]:
    require_media_tools()
    inventory = read_json(inventory_path)
    output_dir = validate_benchmark_output(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    fractions = tuple((index + 1) / (frames_per_video + 1) for index in range(frames_per_video))
    videos: list[dict[str, Any]] = []
    for video in inventory.get("videos") or []:
        source = Path(str(video["source_path"]))
        clip_key = f"{source.stem}-{hashlib.sha256(str(source).encode('utf-8')).hexdigest()[:10]}"
        frames: list[dict[str, Any]] = []
        for index, timestamp in enumerate(sample_times(float(video.get("duration_seconds") or 0.0), fractions), 1):
            output = output_dir / "frames" / clip_key / f"preview_{index:02d}.jpg"
            extract_frame(source, output, time_seconds=timestamp, max_edge=max_edge)
            frames.append(
                {
                    "index": index,
                    "time_seconds": timestamp,
                    "path": str(output.resolve()),
                    "sha256": sha256_file(output),
                }
            )
        videos.append({**video, "clip_key": clip_key, "frames": frames})
    manifest = {
        "schema_version": 1,
        "created_at": utc_now(),
        "inventory_sha256": inventory.get("inventory_sha256"),
        "frames_per_video": frames_per_video,
        "max_edge": max_edge,
        "videos": videos,
    }
    manifest["preview_sha256"] = canonical_sha256(manifest)
    write_json(output_dir / "preview_manifest.json", manifest)
    return manifest


def build_dataset(selection_path: Path, output_dir: Path, *, review_max_edge: int) -> dict[str, Any]:
    require_media_tools()
    selection = read_json(selection_path)
    output_dir = validate_benchmark_output(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    selected = selection.get("videos") or []
    if not selected:
        raise ValueError("Selection contains no videos")
    paths = [str(row.get("source_path") or "") for row in selected]
    if len(paths) != len(set(paths)):
        raise ValueError("Selection contains duplicate source paths")
    videos: list[dict[str, Any]] = []
    for row in selected:
        source = Path(str(row.get("source_path") or "")).expanduser().resolve()
        if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError(f"Selected video is missing or unsupported: {source}")
        split = str(row.get("split") or "")
        if split not in set(EXPECTED_SPLITS):
            raise ValueError(f"Invalid split for {source.name}: {split}")
        probe = probe_video(source)
        if not probe.get("success"):
            raise RuntimeError(f"ffprobe failed for {source}: {probe.get('error')}")
        source_hash = sha256_file(source)
        clip_id = hashlib.sha256(f"{source_hash}:{source.stat().st_size}".encode("utf-8")).hexdigest()
        clip_key = f"clip-{len(videos) + 1:02d}-{clip_id[:12]}"
        frames: list[dict[str, Any]] = []
        times = sample_times(float(probe.get("duration_seconds") or 0.0), DEFAULT_SAMPLE_FRACTIONS)
        for index, timestamp in enumerate(times, 1):
            original = output_dir / "frames" / clip_key / "original" / f"frame_{index:02d}.jpg"
            review = output_dir / "frames" / clip_key / "review_1920" / f"frame_{index:02d}.jpg"
            extract_frame(source, original, time_seconds=timestamp, max_edge=None)
            extract_frame(original, review, time_seconds=0.0, max_edge=review_max_edge)
            frames.append(
                {
                    "frame_id": f"{clip_key}:frame-{index:02d}",
                    "index": index,
                    "time_seconds": timestamp,
                    "original_path": str(original.resolve()),
                    "original_sha256": sha256_file(original),
                    "review_path": str(review.resolve()),
                    "review_sha256": sha256_file(review),
                }
            )
        videos.append(
            {
                "clip_key": clip_key,
                "split": split,
                "source_path": str(source),
                "source_sha256": source_hash,
                "size_bytes": source.stat().st_size,
                "probe": probe,
                "frames": frames,
                "frame_set_sha256": canonical_sha256(frames),
            }
        )
    split_counts = {
        split: sum(1 for row in videos if row["split"] == split)
        for split in EXPECTED_SPLITS
    }
    manifest = {
        "schema_version": 1,
        "dataset_id": str(selection.get("dataset_id") or "local-vision-benchmark"),
        "created_at": utc_now(),
        "selection_sha256": canonical_sha256(selection),
        "review_max_edge": review_max_edge,
        "sample_fractions": list(DEFAULT_SAMPLE_FRACTIONS),
        "video_count": len(videos),
        "frame_count": sum(len(row["frames"]) for row in videos),
        "split_video_counts": split_counts,
        "videos": videos,
    }
    manifest["dataset_sha256"] = canonical_sha256(manifest)
    write_json(output_dir / "dataset_manifest.json", manifest)
    return manifest


def validate_gold(
    dataset_manifest_path: Path,
    gold_dir: Path,
    output_path: Path,
    *,
    verify_frame_files: bool = True,
) -> dict[str, Any]:
    dataset = read_json(dataset_manifest_path)
    gold_dir = gold_dir.expanduser().resolve()
    output_path = validate_benchmark_output(output_path)
    if not gold_dir.is_dir():
        raise ValueError(f"Gold directory not found: {gold_dir}")

    declared_dataset_hash = str(dataset.get("dataset_sha256") or "")
    unhashed_dataset = {key: value for key, value in dataset.items() if key != "dataset_sha256"}
    actual_dataset_hash = canonical_sha256(unhashed_dataset)
    if not declared_dataset_hash or declared_dataset_hash != actual_dataset_hash:
        raise ValueError("Dataset manifest self-hash is missing or invalid")

    dataset_clips: dict[str, dict[str, Any]] = {}
    total_frame_count = 0
    verified_frame_files = 0
    for video in dataset.get("videos") or []:
        clip_key = str(video.get("clip_key") or "")
        if not clip_key or clip_key in dataset_clips:
            raise ValueError(f"Dataset contains a missing or duplicate clip key: {clip_key!r}")
        split = str(video.get("split") or "")
        if split not in set(EXPECTED_SPLITS):
            raise ValueError(f"Dataset clip has invalid split: {clip_key} -> {split!r}")
        frames = video.get("frames") or []
        indices = [int(frame.get("index") or 0) for frame in frames]
        if indices != list(range(1, len(frames) + 1)):
            raise ValueError(f"Dataset clip has non-contiguous frame indices: {clip_key}")
        for frame in frames:
            if verify_frame_files:
                for path_key, hash_key in (
                    ("original_path", "original_sha256"),
                    ("review_path", "review_sha256"),
                ):
                    frame_path = Path(str(frame.get(path_key) or ""))
                    expected_hash = str(frame.get(hash_key) or "")
                    if not frame_path.is_file() or not expected_hash:
                        raise ValueError(f"Dataset frame evidence is missing: {clip_key} {path_key}")
                    if sha256_file(frame_path) != expected_hash:
                        raise ValueError(f"Dataset frame hash mismatch: {clip_key} {path_key}")
                    verified_frame_files += 1
        total_frame_count += len(frames)
        dataset_clips[clip_key] = video

    seen_gold_clips: set[str] = set()
    gold_files: list[dict[str, Any]] = []
    split_counts: dict[str, int] = {}
    retrieval_query_count = 0
    for split in EXPECTED_SPLITS:
        gold_path = gold_dir / f"{split}.json"
        gold = read_json(gold_path)
        if gold.get("schema_version") != 1:
            raise ValueError(f"Unsupported gold schema in {gold_path}")
        if gold.get("dataset_sha256") != declared_dataset_hash:
            raise ValueError(f"Gold dataset hash mismatch: {gold_path}")
        if gold.get("split") != split:
            raise ValueError(f"Gold split mismatch: {gold_path}")
        if gold.get("locked_before_model_runs") is not True:
            raise ValueError(f"Gold file is not marked as pre-model locked: {gold_path}")
        if split == "holdout" and int(gold.get("do_not_use_before_iteration") or 0) < MIN_HOLDOUT_ITERATION:
            raise ValueError(f"Holdout must remain locked until iteration {MIN_HOLDOUT_ITERATION}")

        split_clip_count = 0
        for clip in gold.get("clips") or []:
            clip_key = str(clip.get("clip_key") or "")
            if clip_key in seen_gold_clips:
                raise ValueError(f"Gold clip appears more than once: {clip_key}")
            dataset_clip = dataset_clips.get(clip_key)
            if dataset_clip is None:
                raise ValueError(f"Gold clip is not present in dataset: {clip_key}")
            if dataset_clip.get("split") != split:
                raise ValueError(f"Gold clip is in the wrong split: {clip_key}")
            expected_indices = [int(frame["index"]) for frame in dataset_clip.get("frames") or []]
            reviewed_indices = [int(value) for value in clip.get("reviewed_frame_indices") or []]
            annotated_frames = clip.get("frames") or []
            annotated_indices = [int(frame.get("index") or 0) for frame in annotated_frames]
            if reviewed_indices != expected_indices or annotated_indices != expected_indices:
                raise ValueError(f"Gold frame coverage is incomplete or out of order: {clip_key}")
            for frame in annotated_frames:
                if not isinstance(frame.get("required"), list) or not frame.get("summary_zh"):
                    raise ValueError(f"Gold frame lacks required concepts or summary: {clip_key} frame {frame.get('index')}")
                if not isinstance(frame.get("quality"), list):
                    raise ValueError(f"Gold frame quality labels must be a list: {clip_key} frame {frame.get('index')}")
            seen_gold_clips.add(clip_key)
            split_clip_count += 1

        for query in gold.get("retrieval_queries") or []:
            relevant = query.get("relevant_clip_keys") or []
            if not query.get("query_zh") or not relevant:
                raise ValueError(f"Gold retrieval query is incomplete: {gold_path}")
            if any(str(key) not in dataset_clips for key in relevant):
                raise ValueError(f"Gold retrieval query references an unknown clip: {gold_path}")
            retrieval_query_count += 1

        split_counts[split] = split_clip_count
        gold_files.append(
            {
                "split": split,
                "path": str(gold_path),
                "byte_sha256": sha256_file(gold_path),
                "canonical_sha256": canonical_sha256(gold),
                "clip_count": split_clip_count,
                "frame_count": sum(len(clip.get("frames") or []) for clip in gold.get("clips") or []),
            }
        )

    missing = sorted(set(dataset_clips) - seen_gold_clips)
    if missing:
        raise ValueError(f"Dataset clips missing from gold: {', '.join(missing)}")
    if int(dataset.get("video_count") or -1) != len(dataset_clips):
        raise ValueError("Dataset video_count does not match its clip rows")
    if int(dataset.get("frame_count") or -1) != total_frame_count:
        raise ValueError("Dataset frame_count does not match its frame rows")

    lock_payload = {
        "schema_version": 1,
        "dataset_manifest": str(dataset_manifest_path.expanduser().resolve()),
        "dataset_sha256": declared_dataset_hash,
        "dataset_manifest_byte_sha256": sha256_file(dataset_manifest_path),
        "gold_files": gold_files,
        "combined_gold_sha256": canonical_sha256(gold_files),
        "video_count": len(dataset_clips),
        "frame_count": total_frame_count,
        "split_video_counts": split_counts,
        "retrieval_query_count": retrieval_query_count,
        "verified_frame_file_count": verified_frame_files,
        "holdout_locked_until_iteration": MIN_HOLDOUT_ITERATION,
        "locked_before_model_runs": True,
    }
    write_json(output_path, lock_payload)
    return lock_payload


def load_sheet_rows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for video in manifest.get("videos") or []:
        frames = []
        for frame in video.get("frames") or []:
            path = frame.get("review_path") or frame.get("path")
            if path:
                frames.append({**frame, "path": path})
        rows.append(
            {
                "label": video.get("clip_key") or video.get("file_name") or Path(str(video.get("source_path"))).name,
                "frames": frames,
            }
        )
    return rows


def build_contact_sheets(
    manifest_path: Path,
    output_dir: Path,
    *,
    clips_per_sheet: int,
    frame_columns: int,
    cell_width: int,
) -> dict[str, Any]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:
        raise RuntimeError("Contact sheets require Pillow; run with a Python environment that provides PIL") from exc
    manifest = read_json(manifest_path)
    output_dir = validate_benchmark_output(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = load_sheet_rows(manifest)
    label_height = 32
    cell_height = max(1, round(cell_width * 9 / 16))
    outputs: list[str] = []
    for sheet_index, offset in enumerate(range(0, len(rows), clips_per_sheet), 1):
        clip_rows = rows[offset : offset + clips_per_sheet]
        row_counts = [max(1, math.ceil(len(row["frames"]) / frame_columns)) for row in clip_rows]
        width = frame_columns * cell_width
        height = sum(label_height + count * (cell_height + label_height) for count in row_counts)
        canvas = Image.new("RGB", (width, height), "#111111")
        draw = ImageDraw.Draw(canvas)
        font = ImageFont.load_default()
        y = 0
        for clip_row, frame_row_count in zip(clip_rows, row_counts):
            draw.text((8, y + 8), str(clip_row["label"]), fill="white", font=font)
            y += label_height
            for frame_offset, frame in enumerate(clip_row["frames"]):
                column = frame_offset % frame_columns
                row_index = frame_offset // frame_columns
                x = column * cell_width
                frame_y = y + row_index * (cell_height + label_height)
                with Image.open(frame["path"]) as image:
                    image = image.convert("RGB")
                    image.thumbnail((cell_width, cell_height))
                    paste_x = x + (cell_width - image.width) // 2
                    paste_y = frame_y + (cell_height - image.height) // 2
                    canvas.paste(image, (paste_x, paste_y))
                label = f"f{int(frame.get('index') or frame_offset + 1):02d}  {float(frame.get('time_seconds') or 0):.2f}s"
                draw.text((x + 8, frame_y + cell_height + 8), label, fill="white", font=font)
            y += frame_row_count * (cell_height + label_height)
        output = output_dir / f"contact_sheet_{sheet_index:02d}.jpg"
        canvas.save(output, quality=92)
        outputs.append(str(output.resolve()))
    result = {
        "schema_version": 1,
        "created_at": utc_now(),
        "source_manifest": str(manifest_path.resolve()),
        "sheet_count": len(outputs),
        "sheets": outputs,
    }
    write_json(output_dir / "contact_sheets.json", result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    inventory_parser = subparsers.add_parser("inventory")
    inventory_parser.add_argument("--source", required=True, type=Path)
    inventory_parser.add_argument("--output", required=True, type=Path)

    preview_parser = subparsers.add_parser("preview")
    preview_parser.add_argument("--inventory", required=True, type=Path)
    preview_parser.add_argument("--output", required=True, type=Path)
    preview_parser.add_argument("--frames-per-video", type=int, default=3)
    preview_parser.add_argument("--max-edge", type=int, default=640)

    dataset_parser = subparsers.add_parser("extract")
    dataset_parser.add_argument("--selection", required=True, type=Path)
    dataset_parser.add_argument("--output", required=True, type=Path)
    dataset_parser.add_argument("--review-max-edge", type=int, default=1920)

    sheets_parser = subparsers.add_parser("contact-sheets")
    sheets_parser.add_argument("--manifest", required=True, type=Path)
    sheets_parser.add_argument("--output", required=True, type=Path)
    sheets_parser.add_argument("--clips-per-sheet", type=int, default=6)
    sheets_parser.add_argument("--frame-columns", type=int, default=3)
    sheets_parser.add_argument("--cell-width", type=int, default=480)

    gold_parser = subparsers.add_parser("validate-gold")
    gold_parser.add_argument("--dataset", required=True, type=Path)
    gold_parser.add_argument("--gold-dir", required=True, type=Path)
    gold_parser.add_argument("--output", required=True, type=Path)
    gold_parser.add_argument("--skip-frame-file-verification", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "inventory":
            result = build_inventory(args.source, args.output)
        elif args.command == "preview":
            result = build_preview(
                args.inventory,
                args.output,
                frames_per_video=max(1, min(args.frames_per_video, 9)),
                max_edge=max(320, min(args.max_edge, 1920)),
            )
        elif args.command == "extract":
            result = build_dataset(
                args.selection,
                args.output,
                review_max_edge=max(640, min(args.review_max_edge, 3840)),
            )
        elif args.command == "contact-sheets":
            result = build_contact_sheets(
                args.manifest,
                args.output,
                clips_per_sheet=max(1, min(args.clips_per_sheet, 12)),
                frame_columns=max(1, min(args.frame_columns, 8)),
                cell_width=max(240, min(args.cell_width, 1200)),
            )
        else:
            result = validate_gold(
                args.dataset,
                args.gold_dir,
                args.output,
                verify_frame_files=not args.skip_frame_file_verification,
            )
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"success": True, **result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
