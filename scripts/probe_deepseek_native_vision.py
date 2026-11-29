#!/usr/bin/env python3
"""Explicit live smoke test: send one selected image to official DeepSeek Flash.

The JSON output is diagnostic only, never a canonical visual-review receipt.
Credentials and base64 image bytes are never printed.
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--question", default="Describe the left half and right half of this image. Answer only about what is visible.")
    args = parser.parse_args()
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("DEEPSEEK_API_KEY")
    if not token:
        parser.error("no existing DeepSeek credential in environment")
    media_type = mimetypes.guess_type(args.image.name)[0]
    if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        parser.error("unsupported image format")
    image_bytes = args.image.read_bytes()
    if len(image_bytes) > 32 * 1024 * 1024:
        parser.error("image exceeds the 32 MiB inline limit")
    payload = {
        "model": "deepseek-flash",
        "max_tokens": 1024,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": args.question},
            {"type": "image", "source": {
                "type": "base64", "media_type": media_type,
                "data": base64.b64encode(image_bytes).decode("ascii"),
            }},
        ]}],
    }
    request = Request(
        "https://api.deepseek.com/anthropic/v1/messages",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-api-key": token, "anthropic-version": "2023-06-01"},
    )
    try:
        with urlopen(request, timeout=90) as response:
            result = json.load(response)
    except HTTPError as exc:
        print(json.dumps({"ok": False, "http_status": exc.code, "error": exc.read().decode()[:2000]}))
        return 1
    print(json.dumps({
        "ok": result.get("type") == "message",
        "model": result.get("model"), "content": result.get("content"),
        "usage": result.get("usage"), "image": str(args.image.resolve()),
        "canonical_review": False,
    }, ensure_ascii=False, indent=2))
    return 0 if result.get("type") == "message" else 1


if __name__ == "__main__":
    raise SystemExit(main())
