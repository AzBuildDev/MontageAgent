#!/usr/bin/env python3
"""Create a deterministic CycloneDX inventory for one verified Montage release.

The inventory separates files shipped in the App, public support source, locked
runtime candidates, and external user-installed tools.  A lock entry is never
reported as an installed package unless a release-bound runtime receipt proves
that selection.  No media, databases or credentials are read. Explicit local
tool paths are revalidated from their receipt but never emitted in the BOM.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import montage_node_runtime as node_runtime
from scripts import montage_python_runtime as python_runtime
from scripts import montage_release as release_tools
from scripts import montage_external_tools as external_tools
from scripts import montage_runtime_license_audit as license_audit
from scripts import montage_distribution_license_review as license_review

FORMAT = "CycloneDX"
SPEC_VERSION = "1.6"
PROPERTY_PREFIX = "montage:distribution:"
PYTHON_PROFILES = {
    "app": ("requirements-macos-app.txt", "requirements-native-video.lock"),
    "beats": ("requirements-macos-app.txt", "requirements-native-video.lock",
              "requirements-macos-beats.txt"),
}


class SbomError(ValueError):
    pass


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prop(name: str, value: object) -> dict[str, str]:
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    return {"name": PROPERTY_PREFIX + name, "value": text}


def normalized_python_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def safe_relative(value: str, *, label: str) -> PurePosixPath:
    if not isinstance(value, str):
        raise SbomError(f"{label} contains a non-text path")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise SbomError(f"{label} contains an unsafe path")
    return path


def tree_digest(root: Path) -> tuple[str, int]:
    """Hash file bytes and symlink targets without embedding the host path."""
    records: list[str] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            target = os.readlink(path)
            resolved_target = (path.parent / target).resolve(strict=False)
            if os.path.isabs(target) or not resolved_target.is_relative_to(root.resolve()):
                raise SbomError("release tree contains an absolute or escaping symlink: " + relative)
            records.append("L\0" + relative + "\0" + target)
        elif path.is_file():
            records.append("F\0" + relative + "\0" + sha256(path))
        elif path.is_dir():
            records.append("D\0" + relative)
        else:
            raise SbomError("release tree contains an unsupported entry: " + relative)
    payload = "\n".join(records).encode("utf-8")
    return hashlib.sha256(payload).hexdigest(), len(records)


def verify_source_export(support: Path) -> tuple[str, int]:
    manifest = support / "SOURCE_EXPORT.json"
    if manifest.is_symlink() or not manifest.is_file():
        raise SbomError("release support has no SOURCE_EXPORT.json")
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbomError("release source manifest is invalid") from exc
    files = document.get("files")
    if not isinstance(files, list) or document.get("file_count") != len(files):
        raise SbomError("release source manifest count differs")
    expected: set[str] = set()
    for item in files:
        if (not isinstance(item, dict) or set(item) != {"bytes", "path", "sha256"}
                or not isinstance(item["bytes"], int) or item["bytes"] < 0
                or not isinstance(item["sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is None):
            raise SbomError("release source manifest entry is invalid")
        relative = safe_relative(item["path"], label="release source manifest")
        name = relative.as_posix()
        if name in expected:
            raise SbomError("release source manifest has duplicate paths")
        expected.add(name)
        path = support.joinpath(*relative.parts)
        if (path.is_symlink() or not path.is_file() or path.stat().st_size != item["bytes"]
                or sha256(path) != item["sha256"]):
            raise SbomError("release source differs from its manifest: " + name)
    actual = {path.relative_to(support).as_posix() for path in support.rglob("*") if path.is_file()}
    if actual != expected | {"SOURCE_EXPORT.json"}:
        raise SbomError("release support contains files outside its source manifest")
    return sha256(manifest), len(files)


def pinned_python(support: Path, profile: str) -> tuple[dict[str, str], dict[str, str]]:
    if profile not in PYTHON_PROFILES:
        raise SbomError("Python profile must be app or beats")
    packages: dict[str, str] = {}
    sources: dict[str, str] = {}
    for name in PYTHON_PROFILES[profile]:
        path = support / name
        if path.is_symlink() or not path.is_file():
            raise SbomError("missing Python requirement input: " + name)
        sources[name] = sha256(path)
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line == "-r requirements-native-video.lock":
                continue
            match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+_-]*)", line)
            if match is None:
                raise SbomError("Python inputs must contain fixed versions: " + name)
            package = normalized_python_name(match.group(1))
            version = match.group(2)
            if package in packages and packages[package] != version:
                raise SbomError("conflicting Python package version: " + package)
            packages[package] = version
    if not packages:
        raise SbomError("Python package selection is empty")
    return packages, sources


def pinned_hashed_requirements(path: Path) -> dict[str, dict[str, str]]:
    if path.is_symlink() or not path.is_file():
        raise SbomError("missing Python requirement input: " + path.name)
    packages: dict[str, dict[str, str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+_-]*) --hash=sha256:([0-9a-f]{64})",
            line)
        if match is None:
            raise SbomError("Python lock must contain fixed versions and SHA-256 hashes: " + path.name)
        name = normalized_python_name(match.group(1))
        value = {"version": match.group(2), "sha256": match.group(3)}
        if name in packages and packages[name] != value:
            raise SbomError("conflicting Python package version: " + name)
        packages[name] = value
    if not packages:
        raise SbomError("Python package selection is empty: " + path.name)
    return packages


def pinned_direct_requirements(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise SbomError("missing Python requirement input: " + path.name)
    packages = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+_-]*)", line)
        if match is None:
            raise SbomError("Python inputs must contain fixed versions: " + path.name)
        name = normalized_python_name(match.group(1))
        if name in packages and packages[name] != match.group(2):
            raise SbomError("conflicting Python package version: " + name)
        packages[name] = match.group(2)
    if not packages:
        raise SbomError("Python package selection is empty: " + path.name)
    return packages


def bound_workspace(release: Path) -> Path:
    if release.parent.name != "versions" or release.parent.parent.name != release_tools.STORE:
        raise SbomError("runtime receipts are accepted only from a managed release version")
    return release.parent.parent.parent


def verified_python_receipt(path: Path | None, release: Path, packages: dict[str, str],
                            sources: dict[str, str], profile: str) -> dict | None:
    if path is None:
        return None
    if path.resolve() != (release / python_runtime.RECEIPT).resolve() or path.is_symlink() or not path.is_file():
        raise SbomError("Python runtime receipt is unavailable")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbomError("Python runtime receipt is invalid") from exc
    validated = python_runtime.validate_binding(release, bound_workspace(release))
    if validated != value:
        raise SbomError("Python runtime receipt is not the active release binding")
    python = value.get("python")
    if (value.get("format") != python_runtime.FORMAT or value.get("profile") != profile
            or value.get("requirements") != packages or value.get("source") != sources):
        raise SbomError("Python runtime receipt does not prove this release selection")
    if not isinstance(python, dict) or any(not isinstance(python.get(key), str) or not python[key]
                                           for key in ("version", "implementation", "platform", "arch")):
        raise SbomError("Python runtime receipt has no complete interpreter identity")
    return {key: python[key] for key in ("version", "implementation", "platform", "arch")}


def verify_receipt_location(path: Path | None, expected: Path, label: str) -> None:
    if path is not None and (path.is_symlink() or not path.is_file()
                             or path.resolve() != expected.resolve()):
        raise SbomError(label + " runtime receipt is unavailable")


def npm_name(location: str) -> str:
    path = safe_relative(location, label="package-lock")
    parts = path.parts
    if "node_modules" not in parts:
        raise SbomError("package-lock entry is outside node_modules")
    index = len(parts) - 1 - list(reversed(parts)).index("node_modules")
    tail = parts[index + 1:]
    if len(tail) == 1:
        return tail[0]
    if len(tail) == 2 and tail[0].startswith("@"):
        return tail[0] + "/" + tail[1]
    raise SbomError("package-lock entry has no package identity")


def node_lock(support: Path) -> tuple[dict, list[dict]]:
    package_root = support / "vendor/davinci-resolve-mcp"
    package_path = package_root / "package.json"
    lock_path = package_root / "package-lock.json"
    if any(path.is_symlink() or not path.is_file() for path in (package_path, lock_path)):
        raise SbomError("Node package inputs are missing")
    package = json.loads(package_path.read_text(encoding="utf-8"))
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    if lock.get("lockfileVersion") != 3 or not isinstance(lock.get("packages"), dict):
        raise SbomError("Node lock must use lockfileVersion 3")
    root = lock["packages"].get("")
    if not isinstance(root, dict) or root.get("name") != package.get("name") or root.get("version") != package.get("version"):
        raise SbomError("Node package and lock roots differ")
    records: list[dict] = []
    for location, item in sorted(lock["packages"].items()):
        if not location:
            continue
        if not isinstance(item, dict) or item.get("link") or not isinstance(item.get("version"), str):
            raise SbomError("Node lock contains an unsupported package entry")
        name = npm_name(location)
        license_name = item.get("license")
        if not isinstance(license_name, str) or not license_name:
            raise SbomError("Node lock package has no declared license: " + name)
        record = {"location": location, "name": name, "version": item["version"],
                  "license": license_name, "optional": bool(item.get("optional"))}
        integrity = item.get("integrity")
        if integrity is not None:
            if not isinstance(integrity, str) or not integrity.startswith("sha512-"):
                raise SbomError("Node lock integrity is not SHA-512: " + name)
            try:
                record["sha512"] = base64.b64decode(integrity[7:], validate=True).hex()
            except ValueError as exc:
                raise SbomError("Node lock integrity is invalid: " + name) from exc
        records.append(record)
    if not records:
        raise SbomError("Node package selection is empty")
    return {"name": package["name"], "version": package["version"],
            "license": package.get("license"),
            "source": {"package.json": sha256(package_path), "package-lock.json": sha256(lock_path)}}, records


def observed_node_packages(release: Path, records: list[dict]) -> set[str]:
    installed: set[str] = set()
    for item in records:
        package_root = release.joinpath(*PurePosixPath(item["location"]).parts)
        manifest = package_root / "package.json"
        if package_root.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            if item["optional"]:
                continue
            raise SbomError("required Node runtime package is missing: " + item["name"])
        try:
            value = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SbomError("Node runtime package metadata is invalid: " + item["name"]) from exc
        if value.get("name") != item["name"] or value.get("version") != item["version"]:
            raise SbomError("Node runtime package differs from lock: " + item["name"])
        installed.add(item["location"])
    return installed


def verified_node_receipt(path: Path | None, release: Path, source: dict[str, str],
                          records: list[dict]) -> dict | None:
    if path is None:
        return None
    if path.resolve() != (release / node_runtime.RECEIPT).resolve() or path.is_symlink() or not path.is_file():
        raise SbomError("Node runtime receipt is unavailable")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbomError("Node runtime receipt is invalid") from exc
    validated = node_runtime.validate_binding(release, bound_workspace(release))
    if validated != value:
        raise SbomError("Node runtime receipt is not the active release binding")
    if value.get("format") != node_runtime.FORMAT or value.get("source") != source:
        raise SbomError("Node runtime receipt does not prove this release selection")
    node = value.get("node")
    if not isinstance(node, dict) or any(not isinstance(node.get(key), str) or not node[key]
                                         for key in ("version", "abi", "platform", "arch")):
        raise SbomError("Node runtime receipt has no complete interpreter identity")
    result = {key: node[key] for key in ("version", "abi", "platform", "arch")}
    result["installed_locations"] = observed_node_packages(release, records)
    return result


def verified_separation_receipt(path: Path | None, release: Path,
                                packages: dict[str, dict[str, str]]) -> dict | None:
    if path is None:
        return None
    workspace = bound_workspace(release)
    expected = workspace / "audio_separation/runtime-current.json"
    verify_receipt_location(path, expected, "Separation")
    active = workspace / release_tools.STORE / "active"
    if not active.is_symlink() or active.resolve() != release:
        raise SbomError("separation receipt is not bound to the selected active release")
    from scripts import openmontage_audio_separation as separation
    record = separation.runtime(workspace)
    if json.loads(path.read_text(encoding="utf-8")) != record:
        raise SbomError("separation runtime pointer differs from its validated receipt")
    versions = {name: item["version"] for name, item in packages.items()}
    if record.get("format") != separation.RUNTIME_FORMAT or record.get("resolved_packages") != versions:
        raise SbomError("separation runtime receipt does not prove this transitive lock")
    python = Path(record["runtime_root"]) / "bin/python"
    code = ("import importlib.metadata as m,json,platform,sys; names=json.loads(sys.argv[1]); "
            "print(json.dumps({'version':platform.python_version(),'platform':sys.platform,"
            "'arch':platform.machine(),'packages':{n:m.version(n) for n in names}}))")
    result = subprocess.run([str(python), "-I", "-B", "-c", code, json.dumps(sorted(versions))],
                            capture_output=True, text=True, env=separation.clean_environment(),
                            timeout=90, check=False)
    if result.returncode:
        raise SbomError("separation runtime package identity readback failed")
    identity = json.loads(result.stdout)
    if (identity.get("packages") != versions or identity.get("platform") != "darwin"
            or identity.get("arch") != "arm64"):
        raise SbomError("separation runtime packages or platform differ from the lock")
    checked = subprocess.run([str(python), "-I", "-B", "-m", "pip", "check"],
                             capture_output=True, text=True, env=separation.clean_environment(),
                             timeout=90, check=False)
    if checked.returncode:
        raise SbomError("separation runtime dependencies are inconsistent")
    return {key: identity[key] for key in ("version", "platform", "arch")}


def verified_external_tools_receipt(path: Path | None, release: Path) -> dict | None:
    if path is None:
        return None
    workspace = bound_workspace(release)
    expected = workspace / external_tools.POINTER
    verify_receipt_location(path, expected, "External tools")
    active = workspace / release_tools.STORE / "active"
    if not active.is_symlink() or active.resolve() != release:
        raise SbomError("external-tool receipt is not bound to the selected active release")
    record = external_tools.runtime(workspace)
    if json.loads(path.read_text(encoding="utf-8")) != record:
        raise SbomError("external-tool pointer differs from its validated receipt")
    tools = record.get("tools")
    if not isinstance(tools, dict) or set(tools) != {"FFmpeg", "Claude CLI", "DaVinci Resolve"}:
        raise SbomError("external-tool receipt inventory is incomplete")
    return tools


def verified_license_audit_receipt(path: Path | None, release: Path) -> dict | None:
    if path is None:
        return None
    workspace = bound_workspace(release)
    expected = workspace / license_audit.POINTER
    verify_receipt_location(path, expected, "License audit")
    active = workspace / release_tools.STORE / "active"
    if not active.is_symlink() or active.resolve() != release:
        raise SbomError("license-audit receipt is not bound to the selected active release")
    record = license_audit.runtime(workspace)
    try:
        pointer = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbomError("license-audit pointer is invalid") from exc
    if pointer != record:
        raise SbomError("license-audit pointer differs from its validated receipt")
    release_document = json.loads((release / "RELEASE.json").read_text(encoding="utf-8"))
    if (record.get("release_version") != release_document.get("version")
            or record.get("release_manifest_sha256") != sha256(release / "RELEASE.json")
            or record.get("evidence_complete") is not True
            or record.get("legal_review_complete") is not False):
        raise SbomError("license-audit receipt does not prove this release")
    return record


def verified_license_review_receipt(path: Path | None, release: Path,
                                    audit_record: dict | None) -> dict | None:
    if path is None:
        return None
    if audit_record is None:
        raise SbomError("license-review packet requires the runtime license audit")
    workspace = bound_workspace(release)
    expected = workspace / license_review.POINTER
    verify_receipt_location(path, expected, "License review")
    active = workspace / release_tools.STORE / "active"
    if not active.is_symlink() or active.resolve() != release:
        raise SbomError("license-review packet is not bound to the selected active release")
    packet = license_review.runtime(workspace)
    try:
        pointer = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbomError("license-review pointer is invalid") from exc
    if pointer != packet:
        raise SbomError("license-review pointer differs from its validated receipt")
    release_document = json.loads((release / "RELEASE.json").read_text(encoding="utf-8"))
    if (packet.get("release_version") != release_document.get("version")
            or packet.get("release_manifest_sha256") != sha256(release / "RELEASE.json")
            or packet.get("license_audit_sha256")
            != sha256(workspace / license_audit.POINTER)
            or packet.get("technical_review_complete") is not True
            or packet.get("qualified_legal_review_complete") is not False
            or packet.get("public_distribution_approved") is not False):
        raise SbomError("license-review packet does not prove this release")
    return packet


def validate_license_audit_selection(record: dict, python_packages: dict[str, str],
                                     separation_packages: dict[str, dict[str, str]],
                                     node_packages: list[dict],
                                     installed_node_locations: set[str]) -> None:
    main = record["python_main"]
    separation = record["python_separation"]
    if ({name: item["version"] for name, item in main.items()} != python_packages
            or {name: item["version"] for name, item in separation.items()}
            != {name: item["version"] for name, item in separation_packages.items()}):
        raise SbomError("license-audit Python package selection differs from release inputs")
    audited_node = record["node"]
    expected = [{"location": item["location"], "version": item["version"],
                 "license": item["license"], "optional": item["optional"]}
                for item in node_packages]
    observed = [{key: item[key] for key in ("location", "version", "license", "optional")}
                for item in audited_node]
    if observed != expected:
        raise SbomError("license-audit Node package selection differs from release inputs")
    installed = {item["location"] for item in audited_node if item["installed"]}
    if installed != installed_node_locations:
        raise SbomError("license-audit Node installation state differs from runtime receipt")


def evidence_sha256(record: dict) -> str:
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def python_license(record: dict) -> list[dict]:
    if record["license_expression"]:
        return [{"expression": license_expression(record["license_expression"])}]
    legacy = record["legacy_license"]
    if legacy is not None and legacy["concise"]:
        return [{"license": {"name": legacy["concise"]}}]
    if record["classifiers"]:
        return [{"license": {"name": record["classifiers"][0]}}]
    return [{"license": {"name": "Installed license files present; legal review pending"}}]


def add_python_license_evidence(component: dict, record: dict) -> None:
    component["licenses"] = python_license(record)
    files = record["license_files"]
    component["properties"].extend([
        prop("license_evidence_state", "installed_metadata_and_files_verified"
             if files else "installed_metadata_verified"),
        prop("license_file_count", len(files)),
        prop("license_evidence_sha256", evidence_sha256(record)),
        prop("legal_review", "required"),
    ])


def license_expression(value: str) -> str:
    return {"AGPL-3.0": "AGPL-3.0-only"}.get(value, value)


def component_ref(kind: str, name: str, version: str, identity: str = "") -> str:
    suffix = hashlib.sha256(identity.encode()).hexdigest()[:12] if identity else ""
    pieces = [kind, quote(name, safe="@/._-"), quote(version, safe="._+-")]
    if suffix:
        pieces.append(suffix)
    return ":".join(pieces)


def git_evidence(path: Path | None, expected_revision: str) -> dict:
    if path is None:
        return {"present": False, "revision": expected_revision, "tracked_changes": None,
                "untracked_changes": None}
    if path.is_symlink() or not path.is_dir():
        raise SbomError("OpenMontage checkout is unavailable")
    def run(*arguments: str) -> str:
        result = subprocess.run(["git", "-C", str(path), *arguments], capture_output=True,
                                text=True, timeout=20, check=False)
        if result.returncode:
            raise SbomError("OpenMontage checkout cannot be inspected")
        return result.stdout
    revision = run("rev-parse", "HEAD").strip()
    if revision != expected_revision:
        raise SbomError("OpenMontage checkout revision differs from the declared integration")
    status = run("status", "--porcelain=v1", "--untracked-files=all").splitlines()
    return {"present": True, "revision": revision,
            "tracked_changes": sum(not line.startswith("??") for line in status),
            "untracked_changes": sum(line.startswith("??") for line in status)}


def signature_evidence(app: Path) -> dict:
    result = subprocess.run(["/usr/bin/codesign", "-d", "--verbose=4", str(app)],
                            capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        raise SbomError("App signature details are unavailable")
    output = result.stdout + result.stderr
    authorities = re.findall(r"^Authority=(.+)$", output, flags=re.MULTILINE)
    team = re.search(r"^TeamIdentifier=(.+)$", output, flags=re.MULTILINE)
    return {"authorities": authorities, "team_identifier": team.group(1) if team else "",
            "developer_id_application": any(value.startswith("Developer ID Application:")
                                                for value in authorities)}


def build_sbom(release: Path, *, profile: str = "beats", python_receipt: Path | None = None,
               node_receipt: Path | None = None, openmontage_root: Path | None = None,
               separation_receipt: Path | None = None,
               external_tools_receipt: Path | None = None,
               license_audit_receipt: Path | None = None,
               license_review_receipt: Path | None = None,
               inspect_signature: bool = True) -> dict:
    release = release.resolve()
    if (license_audit_receipt is not None
            and any(value is None for value in (python_receipt, node_receipt,
                                                separation_receipt))):
        raise SbomError("license-audit evidence requires all package runtime receipts")
    if license_review_receipt is not None and license_audit_receipt is None:
        raise SbomError("license-review packet requires the runtime license audit")
    verify_receipt_location(python_receipt, release / python_runtime.RECEIPT, "Python")
    verify_receipt_location(node_receipt, release / node_runtime.RECEIPT, "Node")
    if (python_receipt is not None or node_receipt is not None
            or separation_receipt is not None or external_tools_receipt is not None
            or license_audit_receipt is not None or license_review_receipt is not None):
        workspace = bound_workspace(release)
        if separation_receipt is not None:
            verify_receipt_location(separation_receipt,
                                    workspace / "audio_separation/runtime-current.json", "Separation")
        if external_tools_receipt is not None:
            verify_receipt_location(external_tools_receipt,
                                    workspace / external_tools.POINTER, "External tools")
        if license_audit_receipt is not None:
            verify_receipt_location(license_audit_receipt,
                                    workspace / license_audit.POINTER, "License audit")
        if license_review_receipt is not None:
            verify_receipt_location(license_review_receipt,
                                    workspace / license_review.POINTER, "License review")
        release_document = release_tools.validate_release(release, installed_workspace=workspace)
    else:
        release_document = release_tools.validate_release(release)
    support = release / "support"
    source_digest, source_count = verify_source_export(support)
    app_digest, app_entries = tree_digest(release / release_tools.APP)
    dependencies_path = support / "packaging/release-dependencies.json"
    dependencies = json.loads(dependencies_path.read_text(encoding="utf-8"))
    integrations = {item["id"]: item for item in dependencies.get("integrations", [])}
    if set(integrations) != {"davinci-resolve-mcp", "openmontage"}:
        raise SbomError("release integration inventory is unsupported")
    for integration in integrations.values():
        license_path = support.joinpath(*safe_relative(
            integration.get("license_file"), label="integration license").parts)
        if (license_path.is_symlink() or not license_path.is_file()
                or sha256(license_path) != integration.get("license_sha256")):
            raise SbomError("integration license evidence differs: " + integration["id"])
    project_license = (support / "LICENSE").read_text(encoding="utf-8")
    if "Apache License" not in project_license or "Version 2.0" not in project_license:
        raise SbomError("project Apache-2.0 license evidence is unavailable")
    python_packages, python_sources = pinned_python(support, profile)
    python_runtime_info = verified_python_receipt(python_receipt, release, python_packages,
                                                   python_sources, profile)
    node_package, node_packages = node_lock(support)
    node_runtime_info = verified_node_receipt(node_receipt, release, node_package["source"], node_packages)
    openmontage = integrations["openmontage"]
    openmontage_state = git_evidence(openmontage_root, openmontage["revision"])
    signature = signature_evidence(release / release_tools.APP) if inspect_signature else {
        "authorities": [], "team_identifier": "", "developer_id_application": False}

    app_ref = component_ref("application", "Montage Agent", release_document["version"])
    components: list[dict] = []
    dependencies_graph: dict[str, list[str]] = {app_ref: []}

    bridge = integrations["davinci-resolve-mcp"]
    bridge_ref = component_ref("library", bridge["id"], node_package["version"])
    bridge_component = {
        "type": "library", "bom-ref": bridge_ref, "name": bridge["id"],
        "version": node_package["version"],
        "licenses": [{"expression": license_expression(bridge["license"])}],
        "externalReferences": [{"type": "vcs", "url": bridge["repository"]}],
        "properties": [prop("delivery", "release_support_modified_source"),
                       prop("revision", bridge["revision"]),
                       prop("runtime_state", "installed_receipt" if node_runtime_info else "locked_candidate")],
    }
    components.append(bridge_component)
    dependencies_graph[app_ref].append(bridge_ref)
    dependencies_graph[bridge_ref] = []

    open_ref = component_ref("application", "OpenMontage", openmontage["revision"])
    components.append({
        "type": "application", "bom-ref": open_ref, "name": "OpenMontage",
        "version": openmontage["revision"],
        "licenses": [{"expression": license_expression(openmontage["license"])}],
        "externalReferences": [{"type": "vcs", "url": openmontage["repository"]}],
        "properties": [prop("delivery", "external_user_installed_checkout"),
                       prop("checkout_present", openmontage_state["present"]),
                       prop("tracked_changes", openmontage_state["tracked_changes"] if openmontage_state["present"] else "unknown"),
                       prop("untracked_changes", openmontage_state["untracked_changes"] if openmontage_state["present"] else "unknown"),
                       prop("legal_review", openmontage["legal_classification"])],
    })
    dependencies_graph[app_ref].append(open_ref)
    dependencies_graph[open_ref] = []

    main_components: dict[str, dict] = {}
    for name, version in sorted(python_packages.items()):
        reference = component_ref("pypi", name, version, "runtime:" + profile)
        component = {
            "type": "library", "bom-ref": reference, "name": name, "version": version,
            "purl": "pkg:pypi/" + quote(name, safe="._-") + "@" + quote(version, safe="._+-"),
            "scope": "required",
            "properties": [prop("delivery", "separately_prepared_python_runtime"),
                           prop("runtime_profile", profile),
                           prop("runtime_state", "installed_receipt" if python_runtime_info else "locked_candidate"),
                           prop("license_review", "required")],
        }
        components.append(component)
        main_components[name] = component
        dependencies_graph[app_ref].append(reference)
        dependencies_graph[reference] = []

    separation_direct = pinned_direct_requirements(support / "requirements-macos-separation.txt")
    separation_lock = support / "requirements-macos-separation.lock"
    separation_packages = pinned_hashed_requirements(separation_lock)
    if any(separation_packages.get(name, {}).get("version") != version
           for name, version in separation_direct.items()):
        raise SbomError("separation transitive lock differs from direct pins")
    separation_artifact_path = support / "packaging/separation-runtime-artifacts.json"
    separation_artifact = json.loads(separation_artifact_path.read_text(encoding="utf-8"))
    wheel_record = separation_artifact.get("demucs_wheel", {})
    wheel_path = support.joinpath(*safe_relative(wheel_record.get("file"), label="Demucs wheel").parts)
    wheel_license = support.joinpath(*safe_relative(
        wheel_record.get("license_file"), label="Demucs license").parts)
    if (separation_artifact.get("format") != "montage-separation-runtime-artifacts-1"
            or separation_artifact.get("transitive_lock", {}).get("sha256") != sha256(separation_lock)
            or separation_artifact["transitive_lock"].get("component_count") != len(separation_packages)
            or wheel_path.is_symlink() or not wheel_path.is_file()
            or sha256(wheel_path) != wheel_record.get("sha256")
            or wheel_license.is_symlink() or not wheel_license.is_file()
            or sha256(wheel_license) != wheel_record.get("license_sha256")
            or separation_packages.get("demucs", {}).get("sha256") != wheel_record.get("sha256")):
        raise SbomError("separation lock or Demucs artifact evidence differs")
    separation_runtime_info = verified_separation_receipt(
        separation_receipt, release, separation_packages)
    external_tools_info = verified_external_tools_receipt(external_tools_receipt, release)
    license_audit_info = verified_license_audit_receipt(license_audit_receipt, release)
    license_review_info = verified_license_review_receipt(
        license_review_receipt, release, license_audit_info)
    audited_node: dict[str, dict] = {}
    if license_audit_info is not None:
        validate_license_audit_selection(
            license_audit_info, python_packages, separation_packages, node_packages,
            node_runtime_info["installed_locations"])
        for name, component in main_components.items():
            add_python_license_evidence(component, license_audit_info["python_main"][name])
        audited_node = {item["location"]: item for item in license_audit_info["node"]}
    for name, item in sorted(separation_packages.items()):
        version = item["version"]
        reference = component_ref("pypi", name, version, "runtime:reference-separation")
        component = {
            "type": "library", "bom-ref": reference, "name": name, "version": version,
            "purl": "pkg:pypi/" + quote(name, safe="._-") + "@" + quote(version, safe="._+-"),
            "scope": "required", "hashes": [{"alg": "SHA-256", "content": item["sha256"]}],
            "properties": [prop("delivery", "separate_isolated_python_runtime"),
                           prop("runtime_profile", "reference_separation"),
                           prop("runtime_state", "installed_version_verified"
                                if separation_runtime_info else "hash_locked_candidate"),
                           prop("direct_requirement", name in separation_direct),
                           prop("transitive_lock_complete", True),
                           prop("license_review", "required")],
        }
        if name == "demucs":
            component["licenses"] = [{"expression": "MIT"}]
            component["properties"].append(prop("bundled_reviewed_wheel", True))
        if license_audit_info is not None:
            add_python_license_evidence(component,
                                        license_audit_info["python_separation"][name])
        components.append(component)
        dependencies_graph[app_ref].append(reference)
        dependencies_graph[reference] = []

    for item in node_packages:
        reference = component_ref("npm", item["name"], item["version"], item["location"])
        if node_runtime_info is None:
            runtime_state = "locked_candidate"
        elif item["location"] in node_runtime_info["installed_locations"]:
            runtime_state = "installed_package_identity"
        else:
            runtime_state = "absent_optional_package"
        component = {
            "type": "library", "bom-ref": reference, "name": item["name"], "version": item["version"],
            "purl": "pkg:npm/" + quote(item["name"], safe="/") + "@" + quote(item["version"], safe="._+-"),
            "scope": "optional" if item["optional"] else "required",
            "licenses": [{"expression": license_expression(item["license"])}],
            "properties": [prop("delivery", "separately_prepared_node_runtime"),
                           prop("lock_location", item["location"]),
                           prop("runtime_state", runtime_state)],
        }
        if license_audit_info is not None:
            evidence = audited_node[item["location"]]
            if evidence["installed"] and evidence["license_files"]:
                evidence_state = "installed_declaration_and_files_verified"
            elif evidence["installed"]:
                evidence_state = "installed_declaration_verified"
            else:
                evidence_state = "lock_declaration_only"
            component["properties"].extend([
                prop("license_evidence_state", evidence_state),
                prop("license_file_count", len(evidence["license_files"])),
                prop("license_evidence_sha256", evidence_sha256(evidence)),
                prop("legal_review", "required"),
            ])
        if item.get("sha512"):
            component["hashes"] = [{"alg": "SHA-512", "content": item["sha512"]}]
        components.append(component)
        dependencies_graph[bridge_ref].append(reference)
        dependencies_graph[reference] = []

    external_names = dependencies.get("external_tools")
    if not isinstance(external_names, list) or any(not isinstance(value, str) for value in external_names):
        raise SbomError("external tool inventory is invalid")
    for name in external_names:
        runtime = None
        if name == "CPython":
            runtime = python_runtime_info
        elif name == "Node.js":
            runtime = node_runtime_info
        elif external_tools_info is not None:
            runtime = external_tools_info.get(name)
        reference = component_ref("external", name,
                                  runtime["version"] if runtime else "unversioned")
        component = {
            "type": "application", "bom-ref": reference, "name": name,
            "scope": "excluded",
            "properties": [prop("delivery", "external_user_installed_tool"),
                           prop("runtime_state", "installed_binary_verified" if runtime and
                                name in {"FFmpeg", "Claude CLI", "DaVinci Resolve"}
                                else "receipt_observed" if runtime else "not_attested")],
        }
        if runtime:
            component["version"] = runtime["version"]
            if name in {"CPython", "Node.js"}:
                component["properties"].extend(prop("runtime_" + key, value)
                                               for key, value in sorted(runtime.items())
                                               if key not in {"version", "installed_locations"})
            elif name == "FFmpeg":
                component["hashes"] = [{"alg": "SHA-256",
                                        "content": runtime["ffmpeg"]["sha256"]}]
                component["properties"].extend([
                    prop("binary_bytes", runtime["ffmpeg"]["bytes"]),
                    prop("ffprobe_sha256", runtime["ffprobe"]["sha256"]),
                    prop("ffprobe_bytes", runtime["ffprobe"]["bytes"]),
                ])
            elif name == "Claude CLI":
                component["hashes"] = [{"alg": "SHA-256",
                                        "content": runtime["executable"]["sha256"]}]
                component["properties"].append(
                    prop("binary_bytes", runtime["executable"]["bytes"]))
            elif name == "DaVinci Resolve":
                component["hashes"] = [{"alg": "SHA-256",
                                        "content": runtime["binary"]["sha256"]}]
                component["properties"].extend([
                    prop("binary_bytes", runtime["binary"]["bytes"]),
                    prop("build", runtime["build"]),
                    prop("bundle_identifier", runtime["bundle_identifier"]),
                    prop("info_plist_sha256", runtime["info_plist_sha256"]),
                    prop("cdhash", runtime["signature"]["cdhash"]),
                    prop("signature", runtime["signature"]["signature"]),
                    prop("strict_signature_valid", runtime["signature"]["strict_valid"]),
                    prop("team_identifier", runtime["signature"]["team_identifier"]),
                ])
        components.append(component)
        dependencies_graph[app_ref].append(reference)
        dependencies_graph[reference] = []

    model_path = support / "contracts/siglip2_model_lock_metadata.json"
    try:
        model = json.loads(model_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbomError("retrieval model lock metadata is invalid") from exc
    if (model.get("format") != "native-video-retrieval-model-bundle-lock-1"
            or not re.fullmatch(r"[0-9a-f]{64}", str(model.get("bundle_sha256", "")))
            or not isinstance(model.get("model_id"), str)
            or not isinstance(model.get("model_revision"), str)):
        raise SbomError("retrieval model lock metadata is incomplete")
    model_ref = component_ref("model", model["model_id"], model["model_revision"])
    components.append({
        "type": "machine-learning-model", "bom-ref": model_ref,
        "group": model["model_id"].split("/", 1)[0],
        "name": model["model_id"].split("/", 1)[-1], "version": model["model_revision"],
        "scope": "excluded", "hashes": [{"alg": "SHA-256", "content": model["bundle_sha256"]}],
        "properties": [prop("delivery", "external_model_bundle"),
                       prop("runtime_state", "lock_metadata_only"),
                       prop("lock_metadata_sha256", sha256(model_path)),
                       prop("license_review", "required")],
    })
    dependencies_graph[app_ref].append(model_ref)
    dependencies_graph[model_ref] = []

    runtime_complete = python_runtime_info is not None and node_runtime_info is not None
    installed_node_count = (len(node_runtime_info["installed_locations"])
                            if node_runtime_info is not None else 0)
    openmontage_clean = (openmontage_state["present"]
                         and openmontage_state["tracked_changes"] == 0
                         and openmontage_state["untracked_changes"] == 0)
    legal_complete = dependencies.get("public_license_review_complete") is True
    notarization_verified = False
    clean_second_mac = False
    qualified_dependency_review = (legal_complete and license_review_info is not None
                                   and license_review_info["qualified_legal_review_complete"] is True)
    public_ready = (runtime_complete and openmontage_clean and qualified_dependency_review
                    and separation_runtime_info is not None
                    and external_tools_info is not None
                    and license_audit_info is not None
                    and signature["developer_id_application"] and notarization_verified
                    and clean_second_mac)
    # Notarization/stapling and second-Mac acceptance have no evidence input in
    # this generator, so a lock-only inventory cannot become release approval.
    readiness = [
        prop("public_distribution_ready", public_ready),
        prop("runtime_receipts_complete", runtime_complete),
        prop("all_runtime_receipts_complete",
             runtime_complete and separation_runtime_info is not None
             and external_tools_info is not None and license_audit_info is not None),
        prop("external_tools_receipt_complete", external_tools_info is not None),
        prop("dependency_license_evidence_complete", license_audit_info is not None),
        prop("dependency_license_technical_review_complete",
             license_review_info is not None
             and license_review_info["technical_review_complete"] is True),
        prop("dependency_license_legal_review_complete", qualified_dependency_review),
        prop("dependency_license_review_flagged_component_count",
             license_review_info["summary"]["qualified_review_queue"]
             if license_review_info is not None else "unknown"),
        prop("dependency_license_review_installed_without_file_count",
             license_review_info["summary"]["installed_without_license_files"]
             if license_review_info is not None else "unknown"),
        prop("dependency_license_model_metadata_present",
             license_review_info["summary"]["model_license_metadata_present"]
             if license_review_info is not None else "unknown"),
        prop("openmontage_checkout_clean", openmontage_clean),
        prop("openmontage_legal_review_complete", legal_complete),
        prop("developer_id_application", signature["developer_id_application"]),
        prop("notarization_staple_verified", notarization_verified),
        prop("clean_second_mac_acceptance", clean_second_mac),
        prop("source_export_sha256", source_digest),
        prop("source_export_file_count", source_count),
        prop("app_tree_sha256", app_digest),
        prop("app_tree_entry_count", app_entries),
        prop("dependency_inventory_sha256", sha256(dependencies_path)),
        prop("python_profile", profile),
        prop("python_component_count", len(python_packages)),
        prop("separation_component_count", len(separation_packages)),
        prop("separation_direct_component_count", len(separation_direct)),
        prop("separation_transitive_lock_complete", True),
        prop("separation_runtime_receipt_complete", separation_runtime_info is not None),
        prop("node_component_count", len(node_packages)),
        prop("node_installed_component_count", installed_node_count),
        prop("node_absent_optional_component_count",
             len(node_packages) - installed_node_count if node_runtime_info is not None else "unknown"),
        prop("excluded_assets", ",".join(dependencies.get("assets_not_bundled", []))),
    ]
    application = {
        "type": "application", "bom-ref": app_ref, "name": "Montage Agent",
        "version": release_document["version"],
        "licenses": [{"expression": "Apache-2.0"}],
        "hashes": [{"alg": "SHA-256", "content": app_digest}],
        "properties": [prop("delivery", "signed_macos_application"), *readiness],
    }
    result = {
        "$schema": "http://cyclonedx.org/schema/bom-1.6.schema.json",
        "bomFormat": FORMAT, "specVersion": SPEC_VERSION, "version": 1,
        "metadata": {"component": application, "properties": readiness},
        "components": sorted(components, key=lambda item: item["bom-ref"]),
        "dependencies": [{"ref": reference, "dependsOn": sorted(set(children))}
                         for reference, children in sorted(dependencies_graph.items())],
    }
    validate_document(result)
    return result


def validate_document(document: dict) -> None:
    if document.get("bomFormat") != FORMAT or document.get("specVersion") != SPEC_VERSION:
        raise SbomError("SBOM header is invalid")
    references = [document["metadata"]["component"]["bom-ref"]]
    references += [item["bom-ref"] for item in document.get("components", [])]
    if len(references) != len(set(references)):
        raise SbomError("SBOM component references are not unique")
    known = set(references)
    dependency_refs = set()
    for item in document.get("dependencies", []):
        if item["ref"] in dependency_refs or item["ref"] not in known or not set(item["dependsOn"]) <= known:
            raise SbomError("SBOM dependency graph is invalid")
        dependency_refs.add(item["ref"])
    if dependency_refs != known:
        raise SbomError("SBOM dependency graph is incomplete")


def write_sbom(path: Path, document: dict) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError("SBOM output already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--python-profile", choices=sorted(PYTHON_PROFILES), default="beats")
    parser.add_argument("--python-receipt", type=Path)
    parser.add_argument("--node-receipt", type=Path)
    parser.add_argument("--separation-receipt", type=Path)
    parser.add_argument("--external-tools-receipt", type=Path)
    parser.add_argument("--license-audit-receipt", type=Path)
    parser.add_argument("--license-review-receipt", type=Path)
    parser.add_argument("--openmontage-root", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        document = build_sbom(args.release, profile=args.python_profile,
                              python_receipt=args.python_receipt, node_receipt=args.node_receipt,
                              separation_receipt=args.separation_receipt,
                              external_tools_receipt=args.external_tools_receipt,
                              license_audit_receipt=args.license_audit_receipt,
                              license_review_receipt=args.license_review_receipt,
                              openmontage_root=args.openmontage_root)
        write_sbom(args.output, document)
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2
    summary = {item["name"].removeprefix(PROPERTY_PREFIX): item["value"]
               for item in document["metadata"]["properties"]}
    print(json.dumps({"output": str(args.output), "components": len(document["components"]) + 1,
                      "public_distribution_ready": summary["public_distribution_ready"],
                      "runtime_receipts_complete": summary["runtime_receipts_complete"]},
                     ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
