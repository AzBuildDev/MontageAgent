#!/usr/bin/env python3
"""Local release packaging, recoverable activation and explicit copy-only migration.

Only code and an already signed App enter a release. A managed workspace has a
stable data root and a single atomic active-code pointer. Python and Node setup
require separate explicit commands/flags. Migration validates SQLite only through
the existing read-only importer. No provider calls, Resolve operations or App
preference writes occur here.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.configure_montage_workspace import build_documents, write_documents
from scripts.export_public_source import export, scan_tree
from scripts.verify_contract_set import verify
from scripts import montage_node_runtime as node_runtime
from scripts import montage_python_runtime as python_runtime

FORMAT = "montage-local-release-1"
APP = "Montage Agent.app"
STORE = ".montage-release"
MARKER = ".montage-installation.json"
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
# These are code, not mutable configuration or stored project state.
LINKS = {
    "scripts": "support/scripts", "contracts": "support/contracts",
    "vendor": "support/vendor", "docs": "support/docs",
    ".agents": "support/.agents", ".claude/hooks": "support/.claude/hooks",
    ".claude/skills": "support/.claude/skills",
    "AGENTS.md": "support/.agents/skills/resolve-agent-editor/SKILL.md", "CLAUDE.md": "support/CLAUDE.md",
    "README.md": "support/README.md", "LICENSE": "support/LICENSE",
    "THIRD_PARTY_NOTICES.md": "support/THIRD_PARTY_NOTICES.md",
    "full_story_hdr_workflow_prompt.md": "support/full_story_hdr_workflow_prompt.md",
    "style_and_repair_workflow.md": "support/style_and_repair_workflow.md",
    "visual_analysis_workflow.md": "support/visual_analysis_workflow.md",
    "requirements-macos-app.txt": "support/requirements-macos-app.txt",
    "requirements-macos-beats.txt": "support/requirements-macos-beats.txt",
    "requirements-macos-separation.txt": "support/requirements-macos-separation.txt",
    "requirements-native-video.lock": "support/requirements-native-video.lock",
    "package.json": "support/vendor/davinci-resolve-mcp/package.json",
    "package-lock.json": "support/vendor/davinci-resolve-mcp/package-lock.json",
    APP: APP,
}
REQUIRED = (
    "scripts/__init__.py", "scripts/macos_app_bridge.py",
    "scripts/montage_engine_mcp.py", ".claude/hooks/require_local_vision.py",
    "vendor/davinci-resolve-mcp/src/server.py",
    "vendor/davinci-resolve-mcp/bin/davinci-resolve-advanced-mcp.mjs",
)
APP_LICENSE_MANIFEST = "packaging/app-license-files.txt"


class ReleaseError(ValueError):
    pass


def checked_version(value: str) -> str:
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ReleaseError("version must be a simple release name, not a path")
    return value


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def verify_app(app: Path) -> None:
    if not (app / "Contents/MacOS/MontageAgent").is_file():
        raise ReleaseError("release has no MontageAgent executable")
    result = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise ReleaseError("App signature verification failed: " + result.stderr.strip())


def validate_release(release: Path, *, installed_workspace: Path | None = None) -> dict:
    entries = set(path.name for path in release.iterdir())
    allowed = {"RELEASE.json", "support", APP}
    if installed_workspace is not None:
        node_runtime.validate_binding(release, installed_workspace)
        if (release / node_runtime.RECEIPT).is_file():
            allowed |= {node_runtime.RECEIPT, "node_modules"}
        python_runtime.validate_binding(release, installed_workspace)
        if (release / python_runtime.RECEIPT).is_file():
            allowed |= {python_runtime.RECEIPT, "python"}
    if release.is_symlink() or entries != allowed:
        raise ReleaseError("release must contain only metadata, clean support and the signed App")
    document = json.loads((release / "RELEASE.json").read_text(encoding="utf-8"))
    if document.get("format") != FORMAT:
        raise ReleaseError("unsupported local release format")
    checked_version(document.get("version"))
    support = release / "support"
    if support.is_symlink() or any(path.is_symlink() for path in support.rglob("*")):
        raise ReleaseError("release support must not contain redirected files")
    missing = [name for name in REQUIRED if not (support / name).is_file()]
    missing += [value for value in LINKS.values() if not (release / value).exists()]
    if missing:
        raise ReleaseError("release is incomplete: " + ", ".join(missing))
    # The installer owns the frozen contract authority, not the incoming ZIP.
    expected = (ROOT / "contracts/CONTRACT_SET.json").read_bytes()
    if (support / "contracts/CONTRACT_SET.json").read_bytes() != expected:
        raise ReleaseError("release changes the frozen contract set")
    errors = verify(support / "contracts/CONTRACT_SET.json", support)
    errors += scan_tree(support)
    if errors:
        raise ReleaseError("release support rejected: " + "; ".join(errors))
    manifest = support / "packaging/macos-runtime-files.txt"
    for raw in manifest.read_text(encoding="utf-8").splitlines():
        relative = raw.strip()
        if not relative or relative.startswith("#"):
            continue
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ReleaseError("invalid runtime manifest path")
        bundled = release / APP / "Contents/Resources/bridge" / relative
        source = support / relative
        if not source.is_file() or not bundled.is_file() or source.read_bytes() != bundled.read_bytes():
            raise ReleaseError("App/support runtime differs: " + relative)
    license_manifest = support / APP_LICENSE_MANIFEST
    bundled_licenses = release / APP / "Contents/Resources/licenses"
    bundled_manifest = bundled_licenses / "APP_LICENSE_FILES.txt"
    if (not license_manifest.is_file() or not bundled_manifest.is_file()
            or bundled_manifest.read_bytes() != license_manifest.read_bytes()):
        raise ReleaseError("App license manifest is missing or differs from support source")
    license_entries = set()
    for raw in license_manifest.read_text(encoding="utf-8").splitlines():
        relative = raw.strip()
        if not relative or relative.startswith("#"):
            continue
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or relative in license_entries:
            raise ReleaseError("invalid App license manifest path")
        license_entries.add(relative)
        source = support / relative
        bundled = bundled_licenses / relative
        if (not source.is_file() or source.is_symlink() or not bundled.is_file()
                or bundled.is_symlink() or source.read_bytes() != bundled.read_bytes()):
            raise ReleaseError("App/support license evidence differs: " + relative)
    if not license_entries:
        raise ReleaseError("App license manifest is empty")
    actual_license_files = {
        str(path.relative_to(bundled_licenses)) for path in bundled_licenses.rglob("*") if path.is_file()
    }
    if actual_license_files != license_entries | {"APP_LICENSE_FILES.txt"}:
        raise ReleaseError("App license bundle contains unlisted files")
    verify_app(release / APP)
    return document


def package_release(source: Path, app: Path, destination: Path, version: str) -> Path:
    checked_version(version)
    destination = Path(os.path.abspath(destination))
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("release destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".montage-package-", dir=destination.parent))
    try:
        export(source, staging / "support", source / "packaging/public-source-roots.txt")
        shutil.copytree(app, staging / APP, symlinks=True)
        write_json(staging / "RELEASE.json", {"format": FORMAT, "version": version,
                   "distribution": "local_development", "minimum_macos": "14.0",
                   "external_dependencies": ["Python environment", "Node dependencies", "FFmpeg",
                                             "Claude CLI", "OpenMontage", "Resolve", "retrieval model bundle"]})
        validate_release(staging)
        # Rename a complete payload only. Never replace an existing release.
        staging.rename(destination)
        return destination
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def link_target(name: str) -> str:
    return os.path.relpath(Path(STORE) / "active" / LINKS[name], Path(name).parent)


def install(release: Path, workspace: Path, python: Path, node: Path, *, populate_data=None) -> dict:
    document = validate_release(release)
    workspace = Path(os.path.abspath(workspace))
    if workspace.exists() or workspace.is_symlink():
        raise FileExistsError("install requires a new workspace; existing folders are never overwritten")
    workspace = workspace.resolve()
    for label, executable in (("Python", python), ("Node", node)):
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ReleaseError(label + " executable is missing")
    # Probe the selected binaries before creating staging or copying history.
    # Dependencies and npm are prepared separately; this is not route readiness.
    python_runtime.python_info(python)
    node_runtime.node_info(node)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".montage-install-", dir=workspace.parent))
    try:
        store = staging / STORE
        versions = store / "versions"
        versions.mkdir(parents=True)
        version = document["version"]
        target = versions / version
        shutil.copytree(release, target, symlinks=True)
        validate_release(target)
        (store / "active").symlink_to("versions/" + version)
        for name in LINKS:
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(link_target(name))
        for name in ("config", "work", "semantic_databases", "music_library", "audio_separation", ".montage-agent-runs"):
            (staging / name).mkdir()
        mcp, settings = build_documents(workspace=workspace, python=python, node=node,
                                       resolve_mcp_root=workspace / "vendor/davinci-resolve-mcp")
        write_documents(staging, mcp, settings, force=False)
        write_json(staging / MARKER, {"format": FORMAT, "workspace_root": str(workspace),
                                      "installation_id": str(uuid.uuid4())})
        if populate_data is not None:
            populate_data(staging, workspace)
        # Data paths deliberately use the final root, never this temporary root.
        staging.rename(workspace)
        return status(workspace)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def managed_workspace(workspace: Path) -> Path:
    workspace = Path(os.path.abspath(workspace))
    if workspace.is_symlink():
        raise ReleaseError("managed workspace must not be redirected")
    workspace = workspace.resolve()
    document = json.loads((workspace / MARKER).read_text(encoding="utf-8"))
    if document.get("format") != FORMAT or document.get("workspace_root") != str(workspace):
        raise ReleaseError("not a managed workspace at its original stable path; do not rebase project receipts")
    if (workspace / STORE).is_symlink() or (workspace / STORE / "versions").is_symlink():
        raise ReleaseError("managed storage must not be redirected")
    for name in LINKS:
        path = workspace / name
        if not path.is_symlink() or os.readlink(path) != link_target(name):
            raise ReleaseError("managed code link changed: " + name)
    active = workspace / STORE / "active"
    if not active.is_symlink():
        raise ReleaseError("active release pointer is missing")
    target = Path(os.readlink(active))
    if len(target.parts) != 2 or target.parts[0] != "versions":
        raise ReleaseError("active pointer escapes release storage")
    checked_version(target.name)
    if not active.is_dir() or active.resolve().parent != (workspace / STORE / "versions").resolve():
        raise ReleaseError("active release is unavailable or redirected")
    return workspace


def status(workspace: Path) -> dict:
    from scripts.montage_workspace_migration import migration_status
    workspace = managed_workspace(workspace)
    migration = migration_status(workspace)
    active = workspace / STORE / "active"
    version = Path(os.readlink(active)).name
    versions = sorted(path.name for path in (workspace / STORE / "versions").iterdir()
                      if path.is_dir() and not path.is_symlink() and VERSION.fullmatch(path.name))
    return {"format": FORMAT, "workspace_root": str(workspace), "active_version": version,
            "available_versions": versions, "app_path": str(workspace / APP),
            "python_setup": str(workspace / ".claude/montage-mcp.json"),
            "data_migrated": migration is not None, "preferences_changed": False,
            "migration": migration}


@contextmanager
def update_lock(workspace: Path):
    with (workspace / STORE / "update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReleaseError("another release operation is running") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def activate(workspace: Path, version: str) -> None:
    store = workspace / STORE
    temporary = store / (".active-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to("versions/" + checked_version(version))
        os.replace(temporary, store / "active")
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def validate_app_parent(app_pid: int) -> None:
    """Only the directly calling native App may coordinate its own local work.

    This is a lifecycle check, not an authentication or release-switch bypass.
    """
    if app_pid <= 1 or app_pid != os.getppid():
        raise ReleaseError("local operation caller must be the direct parent App")
    result = subprocess.run(["/bin/ps", "-p", str(app_pid), "-o", "comm="],
                            capture_output=True, text=True, check=True)
    if not result.stdout.strip().endswith("/Contents/MacOS/MontageAgent"):
        raise ReleaseError("local operation caller is not MontageAgent")


def ensure_idle(workspace: Path, *, app_pid: int | None = None) -> None:
    if app_pid is not None:
        validate_app_parent(app_pid)
    result = subprocess.run(["/bin/ps", "-axo", "pid=,command="],
                            capture_output=True, text=True, check=True)
    workers = ("/Contents/MacOS/MontageAgent", "scripts/macos_app_bridge.py",
               "scripts/montage_engine_mcp.py", "scripts/native_video_mlx_runner.py")
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and fields[0] != str(os.getpid()) and str(workspace) in fields[1]:
            if app_pid is not None and fields[0] == str(app_pid):
                continue
            if any(worker in fields[1] for worker in workers):
                if app_pid is not None:
                    raise ReleaseError("another workspace App or worker is still running; wait or close it before this local operation (PID " + fields[0] + ")")
                raise ReleaseError("quit this workspace's App and workers before switching releases (PID " + fields[0] + ")")


def ensure_setup_idle(workspace: Path, app_pid: int | None, expected_version: str | None) -> None:
    if app_pid is None:
        ensure_idle(workspace)
        return
    if expected_version is None or status(workspace)["active_version"] != checked_version(expected_version):
        raise ReleaseError("active release changed since runtime setup confirmation; read it again")
    ensure_idle(workspace, app_pid=app_pid)


def update(release: Path, workspace: Path, *, prepare_node: bool = False, npm: Path | None = None,
           allow_downloads: bool = False, prepare_python: bool = False, base_python: Path | None = None,
           wheels: Path | None = None) -> dict:
    workspace = managed_workspace(workspace)
    document = validate_release(release)
    version = document["version"]
    with update_lock(workspace):
        managed_workspace(workspace)
        ensure_idle(workspace)
        versions = workspace / STORE / "versions"
        target = versions / version
        if target.exists() or target.is_symlink():
            raise FileExistsError("version already installed; use rollback to activate it")
        staging = Path(tempfile.mkdtemp(prefix=".stage-", dir=versions))
        try:
            shutil.copytree(release, staging, dirs_exist_ok=True, symlinks=True)
            validate_release(staging)
            require_node_compatibility(workspace, staging, prepare_node=prepare_node, npm=npm, allow_downloads=allow_downloads)
            require_python_compatibility(workspace, staging, prepare_python=prepare_python,
                                         base_python=base_python, wheels=wheels, allow_downloads=allow_downloads)
            validate_release(staging, installed_workspace=workspace)
            staging.rename(target)
            activate(workspace, version)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    return status(workspace)


def rollback(workspace: Path, version: str, *, prepare_node: bool = False, npm: Path | None = None,
             allow_downloads: bool = False, prepare_python: bool = False, base_python: Path | None = None,
             wheels: Path | None = None) -> dict:
    workspace = managed_workspace(workspace)
    checked_version(version)
    with update_lock(workspace):
        managed_workspace(workspace)
        ensure_idle(workspace)
        target = workspace / STORE / "versions" / version
        if target.is_symlink():
            raise ReleaseError("release must not be redirected")
        document = validate_release(target, installed_workspace=workspace)
        if document["version"] != version:
            raise ReleaseError("installed version identity differs")
        require_node_compatibility(workspace, target, prepare_node=prepare_node, npm=npm, allow_downloads=allow_downloads)
        require_python_compatibility(workspace, target, prepare_python=prepare_python,
                                     base_python=base_python, wheels=wheels, allow_downloads=allow_downloads)
        activate(workspace, version)
    return status(workspace)


def selected_node(workspace: Path) -> Path:
    config = json.loads((workspace / ".claude/montage-mcp.json").read_text(encoding="utf-8"))
    return Path(config["mcpServers"]["davinci-resolve-advanced"]["command"])


def require_node_compatibility(workspace: Path, target: Path, *, prepare_node: bool = False,
                               npm: Path | None = None, allow_downloads: bool = False) -> None:
    if prepare_node or (workspace / STORE / "runtimes/node").exists() or (target / node_runtime.RECEIPT).exists():
        node = selected_node(workspace)
        if prepare_node:
            node_runtime.prepare(target, workspace, node, npm or node.parent / "npm", allow_downloads=allow_downloads)
            return
        if node_runtime.use_cached(target, workspace, node):
            return
    if (workspace / "node_modules").exists() or (workspace / STORE / "active/node_modules").exists():
        old = workspace / "package-lock.json"
        new = target / "support/vendor/davinci-resolve-mcp/package-lock.json"
        if old.read_bytes() != new.read_bytes():
            raise ReleaseError("Node dependency lock differs; use --prepare-node to stage its own runtime before switching")


def setup_node(workspace: Path, *, version: str | None = None, npm: Path | None = None, allow_downloads: bool = False,
               app_pid: int | None = None, expected_version: str | None = None) -> dict:
    workspace = managed_workspace(workspace)
    version = checked_version(version or status(workspace)["active_version"])
    with update_lock(workspace):
        managed_workspace(workspace)
        ensure_setup_idle(workspace, app_pid, expected_version)
        if app_pid is not None and version != expected_version:
            raise ReleaseError("App setup must target the confirmed active release")
        target = workspace / STORE / "versions" / version
        validate_release(target, installed_workspace=workspace)
        node = selected_node(workspace)
        result = node_runtime.prepare(target, workspace, node, npm or node.parent / "npm", allow_downloads=allow_downloads)
    return {**status(workspace), "node_runtime": result, "downloads_allowed": allow_downloads}


def doctor(workspace: Path) -> dict:
    workspace = managed_workspace(workspace)
    config = json.loads((workspace / ".claude/montage-mcp.json").read_text(encoding="utf-8"))
    python = config["mcpServers"]["montage-engine"]["command"]
    node = config["mcpServers"]["davinci-resolve-advanced"]["command"]
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    code = ("import json,sys; from pathlib import Path; "
            "sys.path.insert(0,sys.argv[1]); "
            "from scripts.macos_environment import inspect_environment; "
            "print(json.dumps(inspect_environment(Path(sys.argv[1]))))")
    result = subprocess.run([python, "-B", "-c", code, str(workspace)], cwd=workspace,
                            env=environment, capture_output=True, text=True, timeout=30, check=True)
    report = json.loads(result.stdout)
    vendor = workspace / "vendor/davinci-resolve-mcp"
    result = subprocess.run([node, "-e", "require.resolve('@modelcontextprotocol/sdk/client/index.js')"],
                            cwd=vendor, env=environment, capture_output=True, text=True, timeout=15, check=False)
    report["items"].append({"id": "node_mcp_dependencies", "title": "Node MCP dependencies",
        "status": "present" if result.returncode == 0 else "missing",
        "detail": str(vendor / "node_modules"),
        "action": "" if result.returncode == 0 else "Install locked Node dependencies in the active release with npm ci; no automatic download."})
    report.update(status(workspace))
    report["node_runtime_binding"] = node_runtime.validate_binding(workspace / STORE / "active", workspace)
    report["python_runtime_binding"] = python_runtime.validate_binding(workspace / STORE / "active", workspace)
    report["setup_complete"] = all(item["status"] == "present" for item in report["items"])
    report["live_resolve_checked"] = False
    report["editing_authorized"] = False
    return report


def setup_python(workspace: Path, base_python: Path, *, profile: str = "app", version: str | None = None,
                 reuse_python: Path | None = None, wheels: Path | None = None, allow_downloads: bool = False,
                 app_pid: int | None = None, expected_version: str | None = None) -> dict:
    workspace = managed_workspace(workspace)
    version = checked_version(version or status(workspace)["active_version"])
    with update_lock(workspace):
        managed_workspace(workspace)
        ensure_setup_idle(workspace, app_pid, expected_version)
        if app_pid is not None and version != expected_version:
            raise ReleaseError("App setup must target the confirmed active release")
        target = workspace / STORE / "versions" / version
        validate_release(target, installed_workspace=workspace)
        result = python_runtime.prepare(target, workspace, base_python, profile=profile,
                                        reuse_python=reuse_python, wheels=wheels, allow_downloads=allow_downloads)
    return {**status(workspace), "python_runtime": result, "downloads_allowed": allow_downloads,
            "python_selected": False}


def selected_managed_python(workspace: Path) -> bool:
    config = json.loads((workspace / ".claude/montage-mcp.json").read_text(encoding="utf-8"))
    return config["mcpServers"]["montage-engine"]["command"] == str(workspace / STORE / "active/python/bin/python")


def require_python_compatibility(workspace: Path, target: Path, *, prepare_python: bool = False,
                                 base_python: Path | None = None, wheels: Path | None = None,
                                 allow_downloads: bool = False) -> None:
    if not selected_managed_python(workspace) and not prepare_python:
        return
    previous = python_runtime.verify_binding(workspace / STORE / "active", workspace)
    profile = previous["profile"] if previous else "app"
    if python_runtime.use_cached(target, workspace, profile=profile, prior=previous):
        return
    if not prepare_python or base_python is None:
        raise ReleaseError("Python requirements differ; use --prepare-python --base-python to prepare an independent runtime before switching")
    python_runtime.prepare(target, workspace, base_python, profile=profile,
                           wheels=wheels, allow_downloads=allow_downloads)


def _replace_private_json(path: Path, raw: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".python-config-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def use_python(workspace: Path, *, app_pid: int | None = None, expected_version: str | None = None) -> dict:
    workspace = managed_workspace(workspace)
    with update_lock(workspace):
        managed_workspace(workspace)
        ensure_setup_idle(workspace, app_pid, expected_version)
        if python_runtime.verify_binding(workspace / STORE / "active", workspace) is None:
            raise ReleaseError("prepare and verify this release's Python runtime before selecting it")
        mcp_path, settings_path = (workspace / ".claude" / name for name in ("montage-mcp.json", "settings.local.json"))
        if mcp_path.is_symlink() or settings_path.is_symlink() or mcp_path.parent.is_symlink():
            raise ReleaseError("Python configuration files must not be redirected")
        originals = {path: path.read_bytes() for path in (mcp_path, settings_path)}
        mcp, settings = (json.loads(originals[path]) for path in (mcp_path, settings_path))
        old = mcp["mcpServers"]["montage-engine"]["command"]
        selected = str(workspace / STORE / "active/python/bin/python")
        if old == selected:
            return {**status(workspace), "python_executable": selected, "configuration_changed": False}
        if mcp["mcpServers"]["davinci-resolve-pro"]["command"] != old:
            raise ReleaseError("Resolve Pro has a custom launcher; preserve it and configure Python explicitly")
        for name in ("montage-engine", "davinci-resolve-pro"):
            mcp["mcpServers"][name]["command"] = selected
        mcp["mcpServers"]["davinci-resolve-advanced"].setdefault("env", {})["AAF_PROBE_PYTHON"] = selected
        old_hook = shlex.join([old, str(workspace / ".claude/hooks/require_local_vision.py")])
        new_hook = shlex.join([selected, str(workspace / ".claude/hooks/require_local_vision.py")])
        hook_changed = False
        for entry in settings.get("hooks", {}).get("PreToolUse", []):
            if entry.get("matcher") == "Read":
                for hook in entry.get("hooks", []):
                    if hook.get("command") == old_hook:
                        hook["command"] = new_hook
                        hook_changed = True
        token = uuid.uuid4().hex
        backups = []
        for path, raw in originals.items():
            backup = path.with_name(path.name + ".previous-python-" + token)
            with backup.open("xb") as stream:
                os.chmod(backup, 0o600)
                stream.write(raw)
            backups.append(str(backup))
        changed = []
        try:
            for path, document in ((mcp_path, mcp), (settings_path, settings)):
                _replace_private_json(path, (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
                changed.append(path)
        except Exception:
            for path in changed:
                _replace_private_json(path, originals[path])
            raise
    return {**status(workspace), "python_executable": selected, "configuration_changed": True,
            "generated_read_hook_changed": hook_changed, "config_backups": backups}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("package")
    pack.add_argument("--source", type=Path, default=ROOT)
    pack.add_argument("--app", type=Path, required=True)
    pack.add_argument("--destination", type=Path, required=True)
    pack.add_argument("--version", required=True)
    first = commands.add_parser("install")
    first.add_argument("--release", type=Path, required=True)
    first.add_argument("--workspace", type=Path, required=True)
    first.add_argument("--python", type=Path, required=True)
    first.add_argument("--node", type=Path, required=True)
    migration = commands.add_parser("migrate", help="Copy history to a new install; do not transfer project approvals or runtimes.")
    migration.add_argument("--release", type=Path, required=True)
    migration.add_argument("--source-workspace", type=Path, required=True)
    migration.add_argument("--workspace", type=Path, required=True)
    migration.add_argument("--python", type=Path, required=True)
    migration.add_argument("--node", type=Path, required=True)
    migration.add_argument("--activate-retrieval", action="store_true", help="Revalidate and copy the source's active v2 bundle, regenerating only its new pointer.")
    migration.add_argument("--app-pid", type=int, help="Direct native App caller coordinating its idle runtime; other source workers still block copying.")
    newer = commands.add_parser("update")
    newer.add_argument("--release", type=Path, required=True)
    newer.add_argument("--workspace", type=Path, required=True)
    previous = commands.add_parser("rollback")
    previous.add_argument("--workspace", type=Path, required=True)
    previous.add_argument("--version", required=True)
    current = commands.add_parser("status")
    current.add_argument("--workspace", type=Path, required=True)
    diagnostics = commands.add_parser("doctor")
    diagnostics.add_argument("--workspace", type=Path, required=True)
    dependencies = commands.add_parser("setup-node")
    dependencies.add_argument("--workspace", type=Path, required=True)
    dependencies.add_argument("--version")
    python_setup = commands.add_parser("setup-python")
    python_setup.add_argument("--workspace", type=Path, required=True)
    python_setup.add_argument("--base-python", type=Path, required=True)
    python_setup.add_argument("--profile", choices=sorted(python_runtime.PROFILES), default="app")
    python_setup.add_argument("--version")
    python_setup.add_argument("--reuse-python", type=Path)
    python_setup.add_argument("--wheels", type=Path)
    python_setup.add_argument("--allow-downloads", action="store_true", help="Allow Python wheel downloads from PyPI; no models are downloaded.")
    python_select = commands.add_parser("use-python")
    python_select.add_argument("--workspace", type=Path, required=True)
    for command in (dependencies, python_setup, python_select):
        command.add_argument("--app-pid", type=int, help="Direct native App caller; only runtime setup/selection, never release activation.")
        command.add_argument("--expected-version", help="Active release shown in the native confirmation.")
    for command in (newer, previous, dependencies):
        command.add_argument("--npm", type=Path)
        command.add_argument("--allow-downloads", action="store_true",
                             help="Allow downloads for requested runtime preparation (PyPI wheels or npm packages/scripts); otherwise offline.")
    for command in (newer, previous):
        command.add_argument("--prepare-node", action="store_true")
        command.add_argument("--prepare-python", action="store_true")
        command.add_argument("--base-python", type=Path)
        command.add_argument("--wheels", type=Path)
    args = parser.parse_args()
    try:
        if getattr(args, "app_pid", None) is not None:
            validate_app_parent(args.app_pid)
            # Own only this installer's group. Pip/npm children inherit it;
            # native cancellation never signals the App or unrelated workers.
            # Foundation Process already creates a private group on macOS.
            # A group leader cannot setsid; retain that owned group instead.
            if os.getpgrp() != os.getpid():
                os.setsid()
            def interrupted(signum, frame):
                raise ReleaseError("runtime setup interrupted; inspect retained logs and bindings before retrying")
            signal.signal(signal.SIGTERM, interrupted)
            signal.signal(signal.SIGINT, interrupted)
        if args.command == "package":
            result = {"release_path": str(package_release(args.source, args.app, args.destination, args.version))}
        elif args.command == "install":
            result = install(args.release, args.workspace, args.python, args.node)
        elif args.command == "migrate":
            from scripts.montage_workspace_migration import migrate_workspace
            result = migrate_workspace(args.release, args.source_workspace, args.workspace, args.python, args.node,
                                       activate_retrieval=args.activate_retrieval, app_pid=args.app_pid)
        elif args.command == "update":
            result = update(args.release, args.workspace, prepare_node=args.prepare_node,
                            npm=args.npm, allow_downloads=args.allow_downloads, prepare_python=args.prepare_python,
                            base_python=args.base_python, wheels=args.wheels)
        elif args.command == "rollback":
            result = rollback(args.workspace, args.version, prepare_node=args.prepare_node,
                              npm=args.npm, allow_downloads=args.allow_downloads, prepare_python=args.prepare_python,
                              base_python=args.base_python, wheels=args.wheels)
        elif args.command == "doctor":
            result = doctor(args.workspace)
        elif args.command == "setup-node":
            result = setup_node(args.workspace, version=args.version, npm=args.npm, allow_downloads=args.allow_downloads,
                                app_pid=args.app_pid, expected_version=args.expected_version)
        elif args.command == "setup-python":
            result = setup_python(args.workspace, args.base_python, profile=args.profile, version=args.version,
                                  reuse_python=args.reuse_python, wheels=args.wheels, allow_downloads=args.allow_downloads,
                                  app_pid=args.app_pid, expected_version=args.expected_version)
        elif args.command == "use-python":
            result = use_python(args.workspace, app_pid=args.app_pid, expected_version=args.expected_version)
        else:
            result = status(args.workspace)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ReleaseError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
