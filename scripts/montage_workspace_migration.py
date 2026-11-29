"""Copy user data into a fresh install without rebasing immutable project receipts.

History is separate from live jobs and private launch configuration. No model,
media hash scan, provider request, Resolve call or App preference write occurs.
"""
from __future__ import annotations

from contextlib import nullcontext
import filecmp
import json
import os
from pathlib import Path
import shutil
import stat
import uuid

FORMAT = "montage-workspace-migration-1"
RECEIPT = ".montage-migration.json"
HISTORY = "migration-history"
DATA_NAMES = ("config", "work", "semantic_databases", "music_library", "audio_separation", ".montage-agent-runs", HISTORY)
PRIVATE_NAMES = (".claude/montage-mcp.json", ".claude/settings.local.json", ".montage-installation.json", RECEIPT)
TEXT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".yaml", ".yml", ".srt", ".vtt", ".drx"}


def inventory(root: Path, names: tuple[str, ...]) -> dict:
    """Metadata of the selected data only; nested links are preserved, not followed."""
    rows = {}
    for name in names:
        path = root / name
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink():
            raise ValueError("migration data root must not be redirected: " + name)
        paths = [path, *path.rglob("*")] if path.is_dir() else [path]
        for item in paths:
            value = item.lstat()
            relative = str(item.relative_to(root))
            if stat.S_ISLNK(value.st_mode):
                rows[relative] = {"kind": "link", "target": os.readlink(item)}
            elif stat.S_ISREG(value.st_mode):
                rows[relative] = {"kind": "file", "bytes": value.st_size, "mtime_ns": value.st_mtime_ns}
            elif stat.S_ISDIR(value.st_mode):
                rows[relative] = {"kind": "directory"}
            else:
                raise ValueError("migration cannot copy a device, socket or FIFO: " + relative)
    return rows


def copy_history(source: Path, archive: Path, names: tuple[str, ...], expected: dict) -> None:
    archive.mkdir(mode=0o700, parents=True)
    for name in names:
        path = source / name
        if not path.exists():
            continue
        destination = archive / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            shutil.copytree(path, destination, symlinks=True)
        else:
            shutil.copy2(path, destination)
        if name in PRIVATE_NAMES and destination.is_file():
            destination.chmod(0o600)
    if inventory(archive, names) != expected:
        raise ValueError("migration history copy is incomplete or changed")
    # Small evidence/configuration files must remain exact. Source video/model
    # data are copied normally, not read again to invent another hash gate.
    for name, row in expected.items():
        if row["kind"] == "file" and Path(name).suffix.lower() in TEXT_SUFFIXES:
            if not filecmp.cmp(source / name, archive / name, shallow=False):
                raise ValueError("migration changed a history/configuration record: " + name)


def active_bundle(source: Path) -> tuple[Path, dict, bytes]:
    pointer_path = source / "semantic_databases/native-video-retrieval-v2-active.json"
    if pointer_path.is_symlink():
        raise ValueError("active retrieval pointer must not be redirected")
    raw = pointer_path.read_bytes()
    pointer = json.loads(raw)
    if pointer.get("format") != "native-video-retrieval-v2-active-database-1":
        raise ValueError("migration activation requires a Retrieval v2 active pointer")
    database = Path(pointer["database_path"])
    storage = source / "semantic_databases"
    if not database.is_absolute() or not database.resolve().is_relative_to(storage.resolve()) or database.is_symlink():
        raise ValueError("active retrieval database must belong to the source workspace")
    return database.resolve(strict=True).parent, pointer, raw


def migration_status(workspace: Path) -> dict | None:
    path = workspace / RECEIPT
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink():
        raise ValueError("migration receipt must not be redirected")
    document = json.loads(path.read_text(encoding="utf-8"))
    marker = json.loads((workspace / ".montage-installation.json").read_text(encoding="utf-8"))
    relative = Path(document["history_relative_path"])
    archive = workspace / relative
    if (document.get("format") != FORMAT or document.get("status") != "copied"
            or document.get("workspace_root") != str(workspace)
            or document.get("installation_id") != marker.get("installation_id")
            or len(relative.parts) != 2 or relative.parts[0] != HISTORY or relative.name in {".", ".."}
            or (workspace / HISTORY).is_symlink() or archive.is_symlink() or not archive.is_dir()
            or not archive.resolve().is_relative_to((workspace / HISTORY).resolve())
            or document.get("approvals_transferred") is not False):
        raise ValueError("migration receipt does not match this installation and history")
    return {key: document[key] for key in (
        "format", "status", "source_workspace", "history_relative_path", "source_preserved",
        "private_configuration", "live_jobs_restored", "approvals_transferred", "runtime_bindings_copied",
        "external_media_copied", "retrieval_activated", "retrieval_database_sha256", "next_steps")}


def migrate_workspace(release: Path, source: Path, workspace: Path, python: Path, node: Path,
                      *, activate_retrieval: bool = False, app_pid: int | None = None) -> dict:
    from scripts import montage_release as installer
    from scripts.native_video_v9_import import import_retrieval_v2_delivery, retrieval_v2_active_payload

    source = Path(os.path.abspath(source))
    workspace = Path(os.path.abspath(workspace))
    if workspace.exists() or workspace.is_symlink():
        raise FileExistsError("migration requires a new destination; existing paths are never overwritten")
    workspace = workspace.resolve()
    if source.is_symlink():
        raise ValueError("migration source must not be redirected")
    source = source.resolve(strict=True)
    if source == workspace or source.is_relative_to(workspace) or workspace.is_relative_to(source):
        raise ValueError("migration requires disjoint source and destination workspaces")
    managed = (source / installer.MARKER).exists()
    if managed:
        installer.managed_workspace(source)
    elif not ((source / "scripts/macos_app_bridge.py").is_file() and (source / "work").is_dir()
              and (source / "semantic_databases").is_dir()):
        raise ValueError("source is neither a managed installation nor a Montage development workspace")
    if (source / ".claude").is_symlink():
        raise ValueError("source private configuration directory must not be redirected")
    lock = installer.update_lock(source) if managed else nullcontext()
    with lock:
        if managed:
            installer.managed_workspace(source)
        installer.ensure_idle(source, app_pid=app_pid)
        names = tuple(name for name in DATA_NAMES + PRIVATE_NAMES if (source / name).exists() or (source / name).is_symlink())
        before = inventory(source, names)
        bundle = active_bundle(source) if activate_retrieval else None
        history_name = "migration-" + uuid.uuid4().hex

        def populate(staging: Path, final: Path) -> None:
            archive = staging / HISTORY / history_name
            copy_history(source, archive, names, before)
            retrieval = None
            if bundle is not None:
                original_bundle, pointer, pointer_bytes = bundle
                copied_bundle = archive / original_bundle.relative_to(source)
                retrieval = import_retrieval_v2_delivery(copied_bundle, staging / "semantic_databases", activate=False)
                for key in ("database_sha256", "base_database_sha256", "build_id", "review_mode", "capabilities"):
                    if retrieval[key] != pointer[key]:
                        raise ValueError("active source pointer differs from its verified Retrieval v2 bundle: " + key)
                if (source / "semantic_databases/native-video-retrieval-v2-active.json").read_bytes() != pointer_bytes:
                    raise ValueError("active source pointer changed during migration")
                retrieval["database_path"] = str(final / Path(retrieval["database_path"]).relative_to(staging))
                installer.write_json(staging / "semantic_databases/native-video-retrieval-v2-active.json",
                                     retrieval_v2_active_payload(retrieval))
            installer.ensure_idle(source, app_pid=app_pid)
            if inventory(source, names) != before:
                raise ValueError("source data changed during migration; destination was not published")
            marker = json.loads((staging / installer.MARKER).read_text(encoding="utf-8"))
            installer.write_json(staging / RECEIPT, {
                "format": FORMAT, "status": "copied", "workspace_root": str(final),
                "installation_id": marker["installation_id"], "source_workspace": str(source),
                "history_relative_path": str(Path(HISTORY) / history_name), "inventory": before,
                "source_preserved": True, "private_configuration": "archived_not_activated",
                "live_jobs_restored": False, "approvals_transferred": False,
                "runtime_bindings_copied": False, "external_media_copied": False,
                "retrieval_activated": retrieval is not None,
                "retrieval_database_sha256": retrieval["database_sha256"] if retrieval else None,
                "next_steps": ["prepare_or_verify_runtimes", "configure_engine_media_and_provider",
                               "choose_semantic_policy", "review_history_before_project_recovery"],
            })
        return installer.install(release, workspace, python, node, populate_data=populate)
