"""Version-bound local Node dependencies. No data migration or global installs."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid

STORE = ".montage-release"
RECEIPT = "NODE_RUNTIME.json"
FORMAT = "montage-node-runtime-1"
PACKAGE = "support/vendor/davinci-resolve-mcp"


class NodeRuntimeError(ValueError):
    pass


def node_info(node: Path) -> dict:
    environment = {key: value for key, value in os.environ.items() if key not in {"NODE_OPTIONS", "NODE_PATH"}}
    result = subprocess.run([str(node), "-p", "JSON.stringify({version:process.version,abi:process.versions.modules,platform:process.platform,arch:process.arch})"],
                            capture_output=True, text=True, timeout=15, env=environment)
    if result.returncode:
        raise NodeRuntimeError("selected Node cannot report its runtime identity: " + result.stderr.strip()[-2000:])
    try:
        value = json.loads(result.stdout)
    except ValueError as exc:
        raise NodeRuntimeError("selected executable does not report Node metadata; select the Node executable") from exc
    if not isinstance(value, dict):
        raise NodeRuntimeError("Node runtime identity is unavailable")
    if set(value) != {"version", "abi", "platform", "arch"} or not all(isinstance(item, str) and item for item in value.values()):
        raise NodeRuntimeError("Node runtime identity is unavailable")
    # Matches the bundled bridge's package.json engines requirement.
    version = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", value["version"])
    if (value["platform"] != "darwin" or value["arch"] != "arm64" or version is None
            or tuple(map(int, version.groups())) < (18, 17, 0)):
        raise NodeRuntimeError("select Node 18.17+ for the arm64 Mac application; no Node download is performed")
    return value


def npm_info(node: Path, npm: Path) -> str:
    if not npm.is_file():
        raise NodeRuntimeError("select the existing npm CLI path in runtime setup; npm need not be beside Node")
    environment = {key: value for key, value in os.environ.items() if key not in {"NODE_OPTIONS", "NODE_PATH"}}
    environment["PATH"] = str(node.parent) + os.pathsep + environment.get("PATH", "")
    result = subprocess.run([str(node), str(npm.resolve()), "--version"], capture_output=True,
                            text=True, timeout=15, env=environment)
    version = result.stdout.strip()
    if result.returncode or re.fullmatch(r"\d+\.\d+\.\d+", version) is None:
        raise NodeRuntimeError("selected npm CLI cannot run with the selected Node; check the npm path and Node version: "
                               + (result.stderr.strip() or result.stdout.strip())[-2000:])
    return version


def identity(version: Path, metadata: dict, *, scripts: bool) -> dict:
    package = version / PACKAGE
    source = {name: hashlib.sha256((package / name).read_bytes()).hexdigest()
              for name in ("package.json", "package-lock.json")}
    value = {"format": FORMAT, "source": source, "node": metadata,
             "install_scripts_requested": scripts}
    value["key"] = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return value


def cache_path(workspace: Path, record: dict) -> Path:
    return workspace / STORE / "runtimes/node" / record["key"]


def cache_ready(cache: Path, record: dict) -> bool:
    if cache.is_symlink() or not cache.is_dir():
        return False
    try:
        actual = json.loads((cache / RECEIPT).read_text(encoding="utf-8"))
        return (actual == record and (cache / "node_modules").is_dir()
                and not (cache / "node_modules").is_symlink()
                and all(hashlib.sha256((cache / name).read_bytes()).hexdigest() == value
                        for name, value in record["source"].items()))
    except (OSError, ValueError):
        return False


def validate_binding(version: Path, workspace: Path) -> dict | None:
    version = version.resolve()
    receipt, modules = version / RECEIPT, version / "node_modules"
    if not receipt.exists() and not modules.is_symlink() and not modules.exists():
        return None
    if receipt.is_symlink() or not modules.is_symlink():
        raise NodeRuntimeError("installed Node binding is incomplete or redirected")
    record = json.loads(receipt.read_text(encoding="utf-8"))
    if record != identity(version, record.get("node", {}), scripts=record.get("install_scripts_requested")):
        raise NodeRuntimeError("installed Node binding differs from locked dependencies")
    cache = cache_path(workspace, record)
    expected = os.path.relpath(cache / "node_modules", version)
    if os.readlink(modules) != expected or not cache_ready(cache, record):
        raise NodeRuntimeError("installed Node runtime is missing or not bound to this release")
    return record


def verify_modules(cache: Path, node: Path) -> None:
    # Mandatory packages only. Optional native operations have separate live
    # capabilities; resolving core modules does not certify every native addon.
    code = "const p=require('./package.json'); for(const k of Object.keys(p.dependencies||{})){require.resolve(k==='@modelcontextprotocol/sdk'?k+'/client/index.js':k)}"
    subprocess.run([str(node), "-e", code], cwd=cache, capture_output=True,
                   text=True, check=True, timeout=20)


def run_npm(cache: Path, node: Path, npm: Path, *, allow_downloads: bool, log: Path) -> None:
    environment = os.environ.copy()
    environment.pop("NODE_PATH", None)
    environment.pop("NODE_OPTIONS", None)
    environment["PATH"] = str(node.parent) + os.pathsep + environment.get("PATH", "")
    command = [str(node), str(npm.resolve()), "ci", "--no-audit", "--no-fund"]
    if not allow_downloads:
        # --offline alone does not prevent lifecycle scripts from contacting
        # prebuilt-binary hosts. The offline route must skip those scripts too.
        command += ["--offline", "--ignore-scripts"]
    with log.open("w", encoding="utf-8") as output:
        result = subprocess.run(command, cwd=cache, env=environment, stdout=output,
                                stderr=subprocess.STDOUT, check=False)
    if result.returncode:
        raise NodeRuntimeError(f"npm ci exited {result.returncode}; complete log: {log}")


def bind(version: Path, workspace: Path, record: dict) -> None:
    existing = validate_binding(version, workspace)
    if existing is not None:
        if existing != record:
            raise NodeRuntimeError("this release already has a different Node binding; keep it and use a new release")
        return
    receipt = version / RECEIPT
    temporary = version / (".node-binding-" + uuid.uuid4().hex)
    try:
        receipt.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.symlink_to(os.path.relpath(cache_path(workspace, record) / "node_modules", version))
        os.replace(temporary, version / "node_modules")
    except Exception:
        # Only the new local binding is undone; neither cache nor data is removed.
        if receipt.exists():
            receipt.unlink()
        raise
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def use_cached(version: Path, workspace: Path, node: Path, *, require_scripts: bool = False) -> bool:
    existing = validate_binding(version, workspace)
    metadata = node_info(node)
    if existing is not None:
        if existing["node"] != metadata:
            raise NodeRuntimeError("selected Node changed ABI/version; prepare a new release runtime before switching")
        if require_scripts and not existing["install_scripts_requested"]:
            raise NodeRuntimeError("this release has an offline no-scripts binding; prepare a new release for script-enabled dependencies")
        verify_modules(cache_path(workspace, existing), node)
        return True
    for scripts in ((True,) if require_scripts else (True, False)):
        record = identity(version, metadata, scripts=scripts)
        cache = cache_path(workspace, record)
        if cache_ready(cache, record):
            verify_modules(cache, node)
            bind(version, workspace, record)
            return True
    return False


def prepare(version: Path, workspace: Path, node: Path, npm: Path, *, allow_downloads: bool) -> dict:
    if use_cached(version, workspace, node, require_scripts=allow_downloads):
        return {"reused": True, "binding": validate_binding(version, workspace)}
    npm_info(node, npm)
    record = identity(version, node_info(node), scripts=allow_downloads)
    target = cache_path(workspace, record)
    if target.exists() or target.is_symlink():
        raise NodeRuntimeError("incomplete runtime cache exists; it was not overwritten: " + str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    logs = workspace / STORE / "runtime-logs"
    logs.mkdir(exist_ok=True)
    log = logs / ("npm-ci-" + uuid.uuid4().hex + ".log")
    staging = Path(tempfile.mkdtemp(prefix=".node-stage-", dir=target.parent))
    try:
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(version / PACKAGE / name, staging / name)
        run_npm(staging, node, npm, allow_downloads=allow_downloads, log=log)
        # npm must not rewrite the lock or package selection in either mode.
        for name, value in record["source"].items():
            if hashlib.sha256((staging / name).read_bytes()).hexdigest() != value:
                raise NodeRuntimeError("npm changed the locked package input")
        verify_modules(staging, node)
        (staging / RECEIPT).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        staging.rename(target)
        bind(version, workspace, record)
        return {"reused": False, "binding": record, "log_path": str(log)}
    finally:
        if staging.exists():
            shutil.rmtree(staging)
