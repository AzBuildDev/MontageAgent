#!/usr/bin/env python3
"""Compare a local semantic index with the current Resolve media pool."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


RESOLVE_API = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
RESOLVE_LIB = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
LEGACY_RESOLVE_ANALYSIS_ROOT = Path(
    os.environ.get(
        "MONTAGE_LEGACY_ANALYSIS_ROOT",
        str(Path.home() / "Documents" / "davinci-resolve-mcp-analysis"),
    )
)
INDEX_FILENAME = "semantic-index.sqlite"
STATUS_THRESHOLDS = {
    "verified": {"verified"},
    "machine_reviewed": {"machine_reviewed", "verified"},
    "unverified": {"unverified", "machine_reviewed", "verified"},
}


def is_relative_to_path(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_semantic_index_path(index_path: Path) -> None:
    resolved = index_path.expanduser().resolve()
    if is_relative_to_path(resolved, LEGACY_RESOLVE_ANALYSIS_ROOT):
        raise ValueError(
            f"Legacy Resolve/MCP analysis databases are disabled for this workflow: {LEGACY_RESOLVE_ANALYSIS_ROOT}"
        )
    if resolved.name != INDEX_FILENAME:
        raise ValueError(f"Expected a new semantic index named {INDEX_FILENAME}, got: {resolved.name}")


def normalize_path(value: str) -> str:
    path = Path(str(value)).expanduser()
    try:
        return str(path.resolve())
    except OSError:
        return str(path.absolute())


def read_index(index_path: Path) -> list[dict[str, Any]]:
    validate_semantic_index_path(index_path)
    conn = sqlite3.connect(index_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT clip_id, file_path, file_name, media_type, size_bytes,
                   verification_status, source_status
            FROM media_files
            ORDER BY file_path
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def clip_property(clip: Any, key: str) -> Any:
    if not hasattr(clip, "GetClipProperty"):
        return None
    try:
        value = clip.GetClipProperty(key)
        if value not in (None, ""):
            return value
    except Exception:
        pass
    try:
        props = clip.GetClipProperty()
    except Exception:
        return None
    if isinstance(props, dict):
        return props.get(key)
    return None


def clip_name(clip: Any) -> str | None:
    if hasattr(clip, "GetName"):
        try:
            value = clip.GetName()
            if value:
                return str(value)
        except Exception:
            pass
    value = clip_property(clip, "Clip Name") or clip_property(clip, "File Name")
    return str(value) if value else None


def walk_folder(folder: Any, folder_path: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        clips = folder.GetClipList() or []
    except Exception:
        clips = []
    for clip in clips:
        file_path = clip_property(clip, "File Path")
        if not file_path:
            continue
        unique_id = None
        if hasattr(clip, "GetUniqueId"):
            try:
                unique_id = clip.GetUniqueId()
            except Exception:
                unique_id = None
        rows.append(
            {
                "file_path": normalize_path(str(file_path)),
                "clip_name": clip_name(clip),
                "media_pool_id": unique_id,
                "bin_path": folder_path,
            }
        )
    try:
        subfolders = folder.GetSubFolderList() or []
    except Exception:
        subfolders = []
    for subfolder in subfolders:
        name = ""
        if hasattr(subfolder, "GetName"):
            try:
                name = str(subfolder.GetName() or "")
            except Exception:
                name = ""
        child_path = f"{folder_path}/{name}".strip("/")
        rows.extend(walk_folder(subfolder, child_path))
    return rows


def connect_resolve(*, launch: bool, wait: int) -> tuple[Any | None, dict[str, Any]]:
    os.environ.setdefault("RESOLVE_SCRIPT_API", RESOLVE_API)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", RESOLVE_LIB)
    modules = os.path.join(os.environ["RESOLVE_SCRIPT_API"], "Modules")
    if modules not in sys.path:
        sys.path.insert(0, modules)
    if launch:
        subprocess.run(["open", "-gja", "DaVinci Resolve"], check=False)
    deadline = time.monotonic() + max(0, wait)
    last_error = "Resolve is not ready"
    while True:
        try:
            import DaVinciResolveScript as dvr
        except Exception as exc:
            return None, {"ok": False, "stage": "import", "error": f"{type(exc).__name__}: {exc}"}
        resolve = dvr.scriptapp("Resolve")
        if resolve:
            manager = resolve.GetProjectManager()
            project = manager.GetCurrentProject() if manager else None
            if project:
                return project, {
                    "ok": True,
                    "project": project.GetName(),
                    "product_name": resolve.GetProductName(),
                    "version": resolve.GetVersionString(),
                }
            last_error = "Resolve is open but no current project is loaded"
        if time.monotonic() >= deadline:
            return None, {"ok": False, "stage": "connect", "error": last_error}
        time.sleep(2)


def resolve_inventory_from_live(*, launch: bool, wait: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    project, status = connect_resolve(launch=launch, wait=wait)
    if not project:
        return [], status
    media_pool = project.GetMediaPool() if hasattr(project, "GetMediaPool") else None
    root = media_pool.GetRootFolder() if media_pool and hasattr(media_pool, "GetRootFolder") else None
    if not root:
        return [], {**status, "ok": False, "stage": "media_pool", "error": "Could not read Resolve media pool root"}
    return walk_folder(root), status


def read_inventory_json(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    rows = payload.get("clips") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Resolve inventory JSON must be a list or an object with clips[]")
    normalized = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("file_path"):
            continue
        normalized.append({**row, "file_path": normalize_path(str(row["file_path"]))})
    return normalized, {"ok": True, "source": str(path)}


def compare(
    index_rows: list[dict[str, Any]],
    resolve_rows: list[dict[str, Any]],
    *,
    required_status: str,
    allow_extra_resolve: bool,
) -> dict[str, Any]:
    indexed_by_path = {normalize_path(str(row["file_path"])): row for row in index_rows}
    resolve_by_path = {normalize_path(str(row["file_path"])): row for row in resolve_rows}
    indexed_paths = set(indexed_by_path)
    resolve_paths = set(resolve_by_path)
    matched = sorted(indexed_paths & resolve_paths)
    missing_in_resolve = sorted(indexed_paths - resolve_paths)
    extra_in_resolve = sorted(resolve_paths - indexed_paths)
    bad_status = []
    if required_status != "any":
        if required_status not in STATUS_THRESHOLDS:
            raise ValueError(f"unsupported required status: {required_status}")
        allowed = STATUS_THRESHOLDS[required_status]
        for path in matched:
            row = indexed_by_path[path]
            if row.get("verification_status") not in allowed:
                bad_status.append(
                    {
                        "file_path": path,
                        "verification_status": row.get("verification_status"),
                        "source_status": row.get("source_status"),
                    }
                )
    missing_files = [
        path for path, row in indexed_by_path.items()
        if row.get("source_status") == "missing" or not Path(path).exists()
    ]
    ok = not missing_in_resolve and not bad_status and not missing_files
    if extra_in_resolve and not allow_extra_resolve:
        ok = False
    return {
        "success": ok,
        "required_status": required_status,
        "allow_extra_resolve": allow_extra_resolve,
        "counts": {
            "indexed": len(indexed_paths),
            "resolve_imported": len(resolve_paths),
            "matched": len(matched),
            "missing_in_resolve": len(missing_in_resolve),
            "extra_in_resolve": len(extra_in_resolve),
            "bad_status": len(bad_status),
            "missing_files": len(missing_files),
        },
        "matched": [{"file_path": path, "index": indexed_by_path[path], "resolve": resolve_by_path[path]} for path in matched],
        "missing_in_resolve": [{"file_path": path, "index": indexed_by_path[path]} for path in missing_in_resolve],
        "extra_in_resolve": [{"file_path": path, "resolve": resolve_by_path[path]} for path in extra_in_resolve],
        "bad_status": bad_status,
        "missing_files": missing_files,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", required=True, type=Path, help="Path to semantic-index.sqlite.")
    parser.add_argument("--resolve-inventory-json", type=Path, help="Use a pre-exported Resolve inventory JSON instead of live Resolve.")
    parser.add_argument("--launch-resolve", action="store_true", help="Open Resolve before reading the media pool.")
    parser.add_argument("--wait", type=int, default=30, help="Seconds to wait for Resolve when using live mode.")
    parser.add_argument(
        "--required-status",
        choices=["verified", "machine_reviewed", "unverified", "any"],
        default="machine_reviewed",
        help="Minimum semantic review level required for every matched item.",
    )
    parser.add_argument("--allow-extra-resolve", action="store_true", help="Allow Resolve to contain media not present in the semantic index.")
    args = parser.parse_args()

    try:
        index_rows = read_index(args.index.expanduser().resolve())
        if args.resolve_inventory_json:
            resolve_rows, resolve_status = read_inventory_json(args.resolve_inventory_json.expanduser().resolve())
        else:
            resolve_rows, resolve_status = resolve_inventory_from_live(
                launch=args.launch_resolve,
                wait=args.wait,
            )
            if not resolve_status.get("ok"):
                print(json.dumps({"success": False, "resolve": resolve_status}, ensure_ascii=False, indent=2))
                return 1
        result = compare(
            index_rows,
            resolve_rows,
            required_status=args.required_status,
            allow_extra_resolve=args.allow_extra_resolve,
        )
        result["index_path"] = str(args.index.expanduser().resolve())
        result["resolve"] = resolve_status
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
