"""Build an importable Retrieval v2 index from a user-selected read-only folder."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from scripts.native_video_pipeline import _discover_videos, _is_reparse_path
from scripts.native_video_retrieval_v2 import load_retrieval_v2_contract


def run_script(name: str, *args: str | Path) -> None:
    subprocess.run(
        [sys.executable, "-B", "-u", str(APP_ROOT / "scripts" / name), *map(str, args)],
        check=True,
        cwd=APP_ROOT,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()

    source = args.media.resolve(strict=True)
    work = args.work.resolve()
    if not source.is_dir() or _is_reparse_path(args.media):
        raise ValueError("Select a regular local or mounted footage folder.")
    if work.is_relative_to(source) or source.is_relative_to(work):
        raise ValueError("The footage folder and index output must be separate.")
    if work.exists():
        raise FileExistsError("The index output already exists. Start a new index.")

    profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
    ffmpeg = Path(profile["FFmpeg"]).resolve(strict=True)
    ffprobe = Path(profile["FFprobe"]).resolve(strict=True)
    model_cache = Path(profile["ModelCacheRoot"]).resolve(strict=True)
    bundle_lock = Path(profile["ModelBundleLock"]).resolve(strict=True)
    if not ffmpeg.is_file() or not ffprobe.is_file():
        raise ValueError("Select the FFmpeg folder containing ffmpeg.exe and ffprobe.exe.")
    if not model_cache.is_dir() or not bundle_lock.is_file():
        raise ValueError("Configure the local Qwen cache and the SigLIP2 bundle lock.")
    encoder_device = profile["EncoderDevice"]
    if encoder_device not in {"cpu", "cuda"}:
        raise ValueError("Choose CPU or CUDA for the retrieval encoder.")

    model = json.loads(
        (APP_ROOT / "contracts/mac-retrieval-v2-authority/contracts/siglip2_model_lock_metadata.json")
        .read_text(encoding="utf-8-sig")
    )
    expected_bundle = model["bundle_sha256"]
    lock = json.loads(bundle_lock.read_text(encoding="utf-8-sig"))
    if lock.get("bundle_sha256") != expected_bundle:
        raise ValueError("The SigLIP2 lock does not match the revision supported by Montage Agent.")

    os.environ.update(
        NATIVE_VIDEO_FFMPEG_PATH=str(ffmpeg),
        NATIVE_VIDEO_FFPROBE_PATH=str(ffprobe),
        HF_HOME=str(model_cache),
        HF_HUB_CACHE=str(model_cache / "hub"),
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        NATIVE_VIDEO_QUANTIZATION="4bit",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        TOKENIZERS_PARALLELISM="false",
    )

    print("STAGE:discover", flush=True)
    videos = _discover_videos(source, max_videos=None, max_discovered_videos=10_000)
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError("The selected Python environment has no working CUDA support.")

    work.mkdir(parents=True, exist_ok=False)
    analysis = work / "analysis.sqlite"
    edit_index = work / "editing-index.sqlite"
    edit_receipt = work / "editing-index.json"
    build_receipt = work / "retrieval-build.json"
    staging = work / ".building-delivery"
    staging.mkdir()
    db = staging / "semantic-index.sqlite"
    contract_path = staging / "RETRIEVAL_V2_CONTRACT.json"

    print(f"STAGE:analyze:{len(videos)}", flush=True)
    run_script(
        "native_video_pipeline.py", "--backend", "cuda",
        "--input", source, "--output", analysis,
        "--primary-model", "Qwen/Qwen3.5-9B",
        "--primary-revision", "c202236235762e1c871ad0ccb60c8ee5ba337b9a",
        "--review-model", "google/gemma-4-12B-it",
        "--review-revision", "707f0a3b8a3c7ad586ed01e27eafbad8a27dd0f7",
        "--review-mode", "fast", "--max-edge", "320",
        "--max-discovered-videos", "10000",
    )
    print("STAGE:edit", flush=True)
    run_script(
        "build_native_video_editing_index.py", analysis,
        "--output-database", edit_index, "--source-root-override", source,
        "--output-json", edit_receipt,
    )
    print("STAGE:encode", flush=True)
    run_script(
        "build_native_video_retrieval_v2.py", edit_index,
        "--output-database", db, "--bundle-lock", bundle_lock,
        "--expected-bundle-sha256", expected_bundle, "--review-mode", "fast",
        "--v9-acceptance-receipt", edit_receipt, "--source-root-override", source,
        "--device", encoder_device, "--output-json", build_receipt,
        "--output-contract", contract_path,
    )
    print("STAGE:verify", flush=True)
    receipt = json.loads(build_receipt.read_text(encoding="utf-8"))
    contract = load_retrieval_v2_contract(contract_path)
    if not receipt["production_accepted"] or not receipt["validation"]["production_vectors"]:
        raise ValueError("Retrieval v2 did not produce accepted vectors.")
    if contract["database_file"] != db.name or set(staging.iterdir()) != {db, contract_path}:
        raise ValueError("The Mac delivery does not contain a closed database and contract.")
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("The retrieval database failed SQLite integrity checks.")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("The retrieval database contains invalid references.")

    staging.rename(work / "Mac Import")
    print("STAGE:ready", flush=True)


if __name__ == "__main__":
    main()
