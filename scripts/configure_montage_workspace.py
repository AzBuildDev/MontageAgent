#!/usr/bin/env python3
"""Generate machine-local Claude/MCP configuration for a Montage Agent checkout."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESOLVE_SCRIPT_API = Path(
    "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
)
RESOLVE_SCRIPT_LIB = Path(
    "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
)
RESOLVE_PYTHON_MODULES = RESOLVE_SCRIPT_API / "Modules"


def discover_executable(name: str, candidates: list[Path]) -> Path:
    found = shutil.which(name)
    if found:
        return Path(os.path.abspath(found))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return Path(os.path.abspath(candidate))
    return candidates[0]


def build_documents(
    *,
    workspace: Path,
    python: Path,
    node: Path,
    resolve_mcp_root: Path,
    resolve_script_host: str = "",
    native_deepseek_vision: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    workspace = workspace.resolve()
    # Invoking the resolved base interpreter loses a venv's site-packages.
    # Keep logical paths through the managed workspace's active release too.
    python = Path(os.path.abspath(python))
    node = Path(os.path.abspath(node))
    resolve_mcp_root = Path(os.path.abspath(resolve_mcp_root))
    engine = workspace / "scripts" / "montage_engine_mcp.py"
    hook = workspace / ".claude" / "hooks" / "require_local_vision.py"

    resolve_env = {
        "RESOLVE_SCRIPT_API": str(RESOLVE_SCRIPT_API),
        "RESOLVE_SCRIPT_LIB": str(RESOLVE_SCRIPT_LIB),
        "PYTHONPATH": str(RESOLVE_PYTHON_MODULES),
    }
    if resolve_script_host.strip():
        resolve_env["RESOLVE_SCRIPT_HOST"] = resolve_script_host.strip()

    mcp = {
        "mcpServers": {
            "davinci-resolve-pro": {
                "type": "stdio",
                "alwaysLoad": True,
                "command": str(python),
                "args": [str(resolve_mcp_root / "src" / "server.py")],
                "env": resolve_env,
            },
            "davinci-resolve-advanced": {
                "type": "stdio",
                "alwaysLoad": True,
                "command": str(node),
                "args": [str(resolve_mcp_root / "bin" / "davinci-resolve-advanced-mcp.mjs")],
                "env": {"AAF_PROBE_PYTHON": str(python)},
            },
            "montage-engine": {
                "type": "stdio",
                "alwaysLoad": True,
                "command": str(python),
                "args": [str(engine)],
                "env": {
                    "MONTAGE_AGENT_WORKSPACE": str(workspace),
                    "MONTAGE_AGENT_RUN_ROOT": str(workspace / ".montage-agent-runs"),
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
            },
        }
    }
    settings = {
        "permissions": {"allow": [f"Read({workspace}/**)"]},
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Read",
                    "hooks": [
                        {
                            "type": "command",
                            "command": shlex.join([str(python), str(hook)]),
                        }
                    ],
                }
            ]
        },
    }
    if native_deepseek_vision:
        settings["model"] = "deepseek-flash"
        settings["env"] = {
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "ANTHROPIC_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash",
            "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-flash",
            "MONTAGE_NATIVE_VISION": "deepseek-flash",
            "MONTAGE_NATIVE_VISION_ROOT": str(workspace),
        }
    return mcp, settings


def write_documents(
    workspace: Path,
    mcp: dict[str, Any],
    settings: dict[str, Any],
    *,
    force: bool,
) -> tuple[Path, Path]:
    claude_dir = workspace / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    outputs = (
        (claude_dir / "montage-mcp.json", mcp),
        (claude_dir / "settings.local.json", settings),
    )
    if not force:
        existing = [path for path, _ in outputs if path.exists()]
        if existing:
            joined = ", ".join(str(path) for path in existing)
            raise FileExistsError(f"configuration already exists: {joined}; use --force to replace it")
    for path, document in outputs:
        path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return outputs[0][0], outputs[1][0]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, default=ROOT)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--node", type=Path)
    parser.add_argument("--resolve-mcp-root", type=Path)
    parser.add_argument(
        "--resolve-script-host",
        default="",
        help="Optional remote Resolve scripting host. Omit for the local Resolve instance.",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--native-deepseek-vision", action="store_true",
        help="Opt in to DeepSeek V4.1 Flash and sending selected workspace images for supplemental review.",
    )
    args = parser.parse_args()

    workspace = args.workspace.resolve()
    python = args.python or discover_executable(
        "python3",
        [workspace / ".venv" / "bin" / "python", Path("/usr/bin/python3")],
    )
    node = args.node or discover_executable(
        "node",
        [Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")],
    )
    resolve_mcp_root = Path(os.path.abspath(args.resolve_mcp_root or workspace / "vendor" / "davinci-resolve-mcp"))
    required = [
        workspace / "scripts" / "montage_engine_mcp.py",
        workspace / ".claude" / "hooks" / "require_local_vision.py",
        resolve_mcp_root / "src" / "server.py",
        resolve_mcp_root / "bin" / "davinci-resolve-advanced-mcp.mjs",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        parser.error("missing required source files: " + ", ".join(missing))
    for label, path in (("python", python), ("node", node)):
        if not path.is_file() or not os.access(path, os.X_OK):
            parser.error(f"{label} executable is unavailable: {path}")

    mcp, settings = build_documents(
        workspace=workspace,
        python=python,
        node=node,
        resolve_mcp_root=resolve_mcp_root,
        resolve_script_host=args.resolve_script_host,
        native_deepseek_vision=args.native_deepseek_vision,
    )
    paths = write_documents(workspace, mcp, settings, force=args.force)
    for path in paths:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
