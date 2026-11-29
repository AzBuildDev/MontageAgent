#!/usr/bin/env python3
"""Check the loopback Ollama vision service and optionally inspect one image."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = PROJECT_ROOT / "vendor/davinci-resolve-mcp"
sys.path.insert(0, str(VENDOR_ROOT))

from src.utils import local_vision  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=local_vision.DEFAULT_VISION_MODEL)
    parser.add_argument("--wait", type=int, default=0, help="Wait up to N seconds for Ollama/model readiness.")
    parser.add_argument("--probe-image", help="Run one real local vision inference on an absolute image path.")
    parser.add_argument("--prompt", help="Optional focus for --probe-image.")
    args = parser.parse_args()

    deadline = time.monotonic() + max(0, args.wait)
    result = local_vision.status(model=args.model)
    while not result.get("success") and time.monotonic() < deadline:
        time.sleep(1)
        result = local_vision.status(model=args.model)
    if not result.get("success"):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    if args.probe_image:
        result = local_vision.inspect_image(
            args.probe_image,
            model=args.model,
            prompt=args.prompt,
            timeout=300,
            frame_index=1,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
