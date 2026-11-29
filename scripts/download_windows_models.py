"""Download and pin the two accepted Windows CUDA model snapshots."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path

from huggingface_hub import snapshot_download


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest",
        default=str(
            Path(__file__).resolve().parents[1]
            / "config"
            / "windows_runtime.json"
        ),
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=8,
        help="Maximum concurrent file downloads per model.",
    )
    parser.add_argument(
        "--serial-models",
        action="store_true",
        help="Download the two model snapshots one after the other.",
    )
    args = parser.parse_args()
    manifest = json.loads(
        Path(args.manifest).read_text(encoding="utf-8")
    )
    roles = ("primary_model", "review_model")

    def download_role(role: str) -> dict[str, str]:
        model = manifest[role]
        snapshot_path = snapshot_download(
            repo_id=model["id"],
            revision=model["revision"],
            max_workers=args.max_workers,
        )
        result = {
            "role": role,
            "model_id": model["id"],
            "revision": model["revision"],
            "snapshot_path": snapshot_path,
        }
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return result

    if args.serial_models:
        results = [download_role(role) for role in roles]
    else:
        results = []
        with ThreadPoolExecutor(max_workers=len(roles)) as executor:
            futures = {
                executor.submit(download_role, role): role for role in roles
            }
            for future in as_completed(futures):
                results.append(future.result())
        results.sort(key=lambda item: roles.index(item["role"]))
    print(
        json.dumps(
            {
                "hf_home": os.environ.get("HF_HOME"),
                "models": results,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
