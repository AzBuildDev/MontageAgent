#!/usr/bin/env python3
"""Permit scoped supplemental images only on the opted-in native vision route."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
NATIVE_FORMATS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def native_image_allowed(path: Path, environment: dict[str, str]) -> bool:
    """Project opt-in does not bypass Claude's separate Read permission policy."""
    if environment.get("MONTAGE_NATIVE_VISION") != "deepseek-flash":
        return False
    if environment.get("ANTHROPIC_MODEL") != "deepseek-flash":
        return False
    if environment.get("ANTHROPIC_BASE_URL", "").rstrip("/") != "https://api.deepseek.com/anthropic":
        return False
    root = environment.get("MONTAGE_NATIVE_VISION_ROOT", "")
    if not root or not Path(root).is_absolute() or not path.is_absolute():
        return False
    try:
        resolved = path.resolve(strict=True)
        return (
            resolved.is_relative_to(Path(root).resolve(strict=True))
            and resolved.is_file()
            and resolved.suffix.lower() in NATIVE_FORMATS
            and resolved.stat().st_size <= 32 * 1024 * 1024
        )
    except OSError:
        return False


def main() -> int:
    if os.environ.get("RESOLVE_ALLOW_DIRECT_IMAGE_READ") == "1":
        return 0
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return 0
    if payload.get("tool_name") != "Read":
        return 0
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "")
    if Path(raw_path).suffix.lower() not in IMAGE_EXTENSIONS:
        return 0
    if native_image_allowed(Path(raw_path), dict(os.environ)):
        return 0
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "Native image Read is not enabled for this model, endpoint, format or path. "
                "Do not claim image visibility. Use the configured local vision workflow, "
                "or call mcp__davinci-resolve-pro__media_analysis with "
                "action='inspect_local_frame' or action='inspect_local_frames'; the local "
                "vision model will read the pixels and return auditable observations."
            ),
        }
    }
    json.dump(output, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
