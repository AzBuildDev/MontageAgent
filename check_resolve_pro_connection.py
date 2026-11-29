#!/usr/bin/env python3
"""Check the official DaVinci Resolve scripting connection used by the new MCP."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


RESOLVE_API = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
RESOLVE_LIB = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
MCP_CONFIG = Path(__file__).resolve().parent / ".claude" / "montage-mcp.json"
SUPPORTED_RESOLVE_MAJORS = {20, 21}


def configured_host() -> str:
    host = os.environ.get("RESOLVE_SCRIPT_HOST", "").strip()
    if host:
        return host
    config = json.loads(MCP_CONFIG.read_text(encoding="utf-8"))
    return str(
        config["mcpServers"]["davinci-resolve-pro"].get("env", {}).get(
            "RESOLVE_SCRIPT_HOST", ""
        )
    ).strip()


def connect() -> dict[str, object]:
    os.environ.setdefault("RESOLVE_SCRIPT_API", RESOLVE_API)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", RESOLVE_LIB)
    modules = os.path.join(os.environ["RESOLVE_SCRIPT_API"], "Modules")
    if modules not in sys.path:
        sys.path.insert(0, modules)

    try:
        import DaVinciResolveScript as dvr
    except Exception as exc:
        return {"ok": False, "stage": "import", "error": f"{type(exc).__name__}: {exc}"}

    host = configured_host()
    resolve = dvr.scriptapp("Resolve", host) if host else dvr.scriptapp("Resolve")
    if not resolve:
        return {
            "ok": False,
            "stage": "connect",
            "error": "Resolve is not ready for the official scripting API yet.",
        }

    manager = resolve.GetProjectManager()
    project = manager.GetCurrentProject() if manager else None
    timeline = project.GetCurrentTimeline() if project else None
    version = resolve.GetVersion() or []
    major = version[0] if version and isinstance(version[0], int) else None
    compatibility = (
        "supported"
        if major in SUPPORTED_RESOLVE_MAJORS
        else "unverified_newer"
        if isinstance(major, int) and major > max(SUPPORTED_RESOLVE_MAJORS)
        else "unsupported"
    )
    return {
        "ok": True,
        "product_name": resolve.GetProductName(),
        "version_fields": version,
        "version": resolve.GetVersionString(),
        "compatibility": compatibility,
        "current_project": project.GetName() if project else None,
        "current_timeline": timeline.GetName() if timeline else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launch", action="store_true", help="Open Resolve before checking.")
    parser.add_argument("--wait", type=int, default=0, help="Seconds to wait for a connection.")
    args = parser.parse_args()

    if args.launch:
        subprocess.run(["open", "-gja", "DaVinci Resolve"], check=False)

    deadline = time.monotonic() + max(args.wait, 0)
    while True:
        result = connect()
        if result["ok"] or time.monotonic() >= deadline:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ok"] else 1
        time.sleep(2)


if __name__ == "__main__":
    raise SystemExit(main())
