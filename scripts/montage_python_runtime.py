"""Release-bound Python environments; never install into an existing venv."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

STORE = ".montage-release"
RECEIPT = "PYTHON_RUNTIME.json"
FORMAT = "montage-python-runtime-1"
PROFILES = {"app": ("requirements-macos-app.txt", "requirements-native-video.lock"),
            "beats": ("requirements-macos-app.txt", "requirements-native-video.lock", "requirements-macos-beats.txt")}


class PythonRuntimeError(ValueError):
    pass


def clean_environment() -> dict:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("PIP_") and key not in {"PYTHONPATH", "PYTHONHOME"}}
    environment.update(PIP_CONFIG_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1")
    return environment


def python_info(python: Path) -> dict:
    code = ("import json,sys,sysconfig,platform; print(json.dumps({"
            "'version':platform.python_version(),'implementation':sys.implementation.name,"
            "'cache_tag':sys.implementation.cache_tag,'platform':sys.platform,'arch':platform.machine(),"
            "'base_executable':sys._base_executable,'prefix':sys.prefix,'base_prefix':sys.base_prefix}))")
    result = subprocess.run([str(python), "-I", "-B", "-c", code], capture_output=True, text=True,
                            env=clean_environment(), timeout=20, check=True)
    value = json.loads(result.stdout)
    if (value["platform"] != "darwin" or value["arch"] != "arm64"
            or value["implementation"] != "cpython" or tuple(map(int, value["version"].split(".")[:2])) < (3, 12)):
        raise PythonRuntimeError("select CPython 3.12+ for the arm64 Mac application; no interpreter download is performed")
    return value


def requirements(version: Path, profile: str) -> dict[str, str]:
    if profile not in PROFILES:
        raise PythonRuntimeError("Python profile must be app or beats")
    result = {}
    for name in PROFILES[profile]:
        for line in (version / "support" / name).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line == "-r requirements-native-video.lock":
                continue
            match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+_-]*)", line)
            if match is None:
                raise PythonRuntimeError("Python requirements must contain fixed package versions, not commands or URLs: " + name)
            package = re.sub(r"[-_.]+", "-", match[1]).lower()
            if package in result and result[package] != match[2]:
                raise PythonRuntimeError("conflicting Python requirement: " + package)
            result[package] = match[2]
    if not result:
        raise PythonRuntimeError("Python requirements are empty")
    return result


def identity(version: Path, metadata: dict, profile: str) -> dict:
    pinned = requirements(version, profile)
    source = {name: hashlib.sha256((version / "support" / name).read_bytes()).hexdigest()
              for name in PROFILES[profile]}
    value = {"format": FORMAT, "profile": profile, "source": source, "requirements": pinned,
             "python": {key: metadata[key] for key in
                        ("version", "implementation", "cache_tag", "platform", "arch", "base_executable")}}
    value["key"] = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return value


def verify_environment(python: Path, expected: dict[str, str]) -> dict:
    # Smoke-test only the Bridge's core imports. Never load model weights or
    # invoke Resolve/inference; pip check covers installed dependency constraints.
    code = ("import json,sys,importlib.metadata as m; import jsonschema,mcp,pydantic,numpy; "
            "names=json.loads(sys.argv[1]); print(json.dumps({n:m.version(n) for n in names}))")
    result = subprocess.run([str(python), "-I", "-B", "-c", code, json.dumps(sorted(expected))],
                            capture_output=True, text=True, env=clean_environment(), check=True, timeout=30)
    actual = json.loads(result.stdout)
    wrong = {name: actual.get(name) for name, wanted in expected.items() if actual.get(name) != wanted}
    if wrong:
        raise PythonRuntimeError("Python environment differs from pinned versions: " + json.dumps(wrong, sort_keys=True))
    result = subprocess.run([str(python), "-I", "-B", "-m", "pip", "check"], capture_output=True,
                            text=True, env=clean_environment(), timeout=30, check=False)
    if result.returncode:
        raise PythonRuntimeError("Python dependencies are inconsistent: " + (result.stdout + result.stderr).strip())
    return actual


def validate_binding(version: Path, workspace: Path) -> dict | None:
    version = version.resolve()
    receipt, link = version / RECEIPT, version / "python"
    if not receipt.exists() and not receipt.is_symlink() and not link.exists() and not link.is_symlink():
        return None
    if receipt.is_symlink() or not link.is_symlink():
        raise PythonRuntimeError("installed Python binding is incomplete or redirected")
    record = json.loads(receipt.read_text(encoding="utf-8"))
    expected = identity(version, record["python"], record["profile"])
    if any(record.get(key) != value for key, value in expected.items()):
        raise PythonRuntimeError("installed Python binding differs from pinned requirements")
    runtime = Path(record["runtime_root"])
    if not runtime.is_absolute() or runtime.is_symlink() or os.readlink(link) != os.path.relpath(runtime, version):
        raise PythonRuntimeError("Python runtime link does not match its receipt")
    if record.get("external") is not True:
        parent = workspace / STORE / "runtimes/python"
        if runtime.parent != parent or not runtime.name.startswith(expected["key"] + "-"):
            raise PythonRuntimeError("owned Python runtime escapes workspace storage")
        if json.loads((runtime / RECEIPT).read_text()) != record:
            raise PythonRuntimeError("owned Python cache receipt differs")
    if not (runtime / "bin/python").is_file() or not (runtime / "pyvenv.cfg").is_file():
        raise PythonRuntimeError("Python virtual environment is unavailable")
    return record


def verify_binding(version: Path, workspace: Path) -> dict | None:
    record = validate_binding(version, workspace)
    if record is None:
        return None
    python = version / "python/bin/python"
    current = identity(version, python_info(python), record["profile"])
    if any(record.get(key) != value for key, value in current.items()):
        raise PythonRuntimeError("bound Python interpreter changed; prepare a new release environment")
    verify_environment(python, record["requirements"])
    return record


def bind(version: Path, workspace: Path, record: dict) -> None:
    existing = validate_binding(version, workspace)
    if existing is not None:
        if existing != record:
            raise PythonRuntimeError("this release already has another Python binding; preserve it and prepare a new release")
        return
    temporary = version / (".python-binding-" + uuid.uuid4().hex)
    try:
        (version / RECEIPT).write_text(json.dumps(record, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        temporary.symlink_to(os.path.relpath(record["runtime_root"], version))
        os.replace(temporary, version / "python")
    except Exception:
        (version / RECEIPT).unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)


def use_cached(version: Path, workspace: Path, *, profile: str, prior: dict | None = None) -> bool:
    existing = verify_binding(version, workspace)
    if existing is not None:
        if existing["profile"] != profile:
            raise PythonRuntimeError("this release has a different Python profile; use a new release")
        return True
    if prior is not None:
        expected = identity(version, prior["python"], profile)
        if all(prior.get(key) == value for key, value in expected.items()):
            executable = Path(prior["runtime_root"]) / "bin/python"
            if identity(version, python_info(executable), profile)["key"] != expected["key"]:
                raise PythonRuntimeError("cached Python interpreter changed; prepare a new release environment")
            verify_environment(executable, expected["requirements"])
            bind(version, workspace, prior)
            return True
    return False


def prepare(version: Path, workspace: Path, base_python: Path, *, profile: str = "app",
            reuse_python: Path | None = None, wheels: Path | None = None, allow_downloads: bool = False) -> dict:
    if profile not in PROFILES:
        raise PythonRuntimeError("Python profile must be app or beats")
    existing = verify_binding(version, workspace)
    if existing is not None:
        requested = python_info(reuse_python or base_python)
        if (existing["profile"] != profile or identity(version, requested, profile)["key"] != existing["key"]
                or (reuse_python is not None and Path(requested["prefix"]).resolve() != Path(existing["runtime_root"]))):
            raise PythonRuntimeError("this release already has another Python binding; use a new release")
        return {"reused": True, "binding": existing, "executable": str(version / "python/bin/python")}
    selected = reuse_python or base_python
    metadata = python_info(selected)
    record = identity(version, metadata, profile)
    if reuse_python is not None:
        root = Path(metadata["prefix"]).resolve()
        if root == Path(metadata["base_prefix"]) or not (root / "pyvenv.cfg").is_file():
            raise PythonRuntimeError("reuse requires an existing isolated virtual environment, not global Python")
        verify_environment(root / "bin/python", record["requirements"])
        record.update(runtime_root=str(root), external=True)
        bind(version, workspace, record)
        return {"reused": True, "binding": record, "executable": str(version / "python/bin/python")}
    if wheels is not None and (not wheels.is_absolute() or not wheels.is_dir()):
        raise PythonRuntimeError("select an existing local wheel directory")
    parent = workspace / STORE / "runtimes/python"
    if parent.is_symlink() or parent.parent.is_symlink():
        raise PythonRuntimeError("Python runtime storage must not be redirected")
    parent.mkdir(parents=True, exist_ok=True)
    # Venv scripts embed absolute paths. Create at its final unique location;
    # failed attempts remain for diagnosis and retries use another directory.
    runtime = parent / (record["key"] + "-" + uuid.uuid4().hex)
    runtime.mkdir()
    record.update(runtime_root=str(runtime), external=False)
    logs = workspace / STORE / "runtime-logs"
    logs.mkdir(exist_ok=True)
    log = logs / ("python-setup-" + uuid.uuid4().hex + ".log")
    try:
        with log.open("w", encoding="utf-8") as output:
            result = subprocess.run([str(base_python), "-I", "-B", "-m", "venv", str(runtime)],
                                    env=clean_environment(), stdout=output, stderr=subprocess.STDOUT, check=False)
            if result.returncode:
                raise PythonRuntimeError(f"venv creation exited {result.returncode}; full log: {log}")
            requirement_file = runtime / "requirements.txt"
            requirement_file.write_text("".join(f"{name}=={value}\n" for name, value in sorted(record["requirements"].items())), encoding="utf-8")
            command = [str(runtime / "bin/python"), "-I", "-B", "-m", "pip", "install", "--disable-pip-version-check",
                       "--no-input", "--only-binary=:all:", "-r", str(requirement_file)]
            if wheels is not None:
                command += ["--find-links", str(wheels)]
            command += ["--index-url", "https://pypi.org/simple"] if allow_downloads else ["--no-index"]
            result = subprocess.run(command, env=clean_environment(), stdout=output, stderr=subprocess.STDOUT, check=False)
            if result.returncode:
                raise PythonRuntimeError(f"pip install exited {result.returncode}; old environment retained; full log: {log}")
        verify_environment(runtime / "bin/python", record["requirements"])
        if identity(version, python_info(runtime / "bin/python"), profile)["key"] != record["key"]:
            raise PythonRuntimeError("created interpreter differs from the selected base")
        (runtime / RECEIPT).write_text(json.dumps(record, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        bind(version, workspace, record)
        return {"reused": False, "binding": record, "executable": str(version / "python/bin/python"), "log_path": str(log)}
    except Exception as exc:
        (runtime / "SETUP_FAILED.json").write_text(json.dumps({"error": str(exc), "log_path": str(log)}), encoding="utf-8")
        raise
