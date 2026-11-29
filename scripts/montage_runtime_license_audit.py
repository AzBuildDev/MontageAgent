#!/usr/bin/env python3
"""Audit exact runtime dependency license evidence without legal approval.

The audit binds installed Python and Node package metadata and license-file
hashes to one active managed release. It does not decide compatibility,
combined-work status, source-delivery obligations or public-release approval.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import montage_node_runtime
from scripts import montage_python_runtime
from scripts import montage_release
from scripts import openmontage_audio_separation


FORMAT = "montage-runtime-license-audit-1"
POINTER = Path("license_audit/runtime-current.json")
STORE = Path(montage_release.STORE) / "runtimes/license-audit"
SEPARATION_POINTER = Path("audio_separation/runtime-current.json")


class LicenseAuditError(ValueError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def normalized_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def clean_environment() -> dict[str, str]:
    keep = ("HOME", "PATH", "TMPDIR")
    environment = {key: os.environ[key] for key in keep if key in os.environ}
    environment.update({"LANG": "C", "LC_ALL": "C"})
    return environment


def python_license_audit(python: Path, expected: dict[str, str]) -> dict[str, dict[str, Any]]:
    if not python.is_file() or not os.access(python, os.X_OK):
        raise LicenseAuditError("Python license-audit interpreter is unavailable")
    code = r'''
import hashlib,importlib.metadata as m,json,re,sys
expected=json.loads(sys.argv[1]); out={}
def digest(path):
 h=hashlib.sha256()
 with path.open("rb") as source:
  for block in iter(lambda: source.read(1024*1024),b""): h.update(block)
 return h.hexdigest()
for requested,version in sorted(expected.items()):
 d=m.distribution(requested)
 if d.version!=version: raise RuntimeError("version differs: "+requested)
 md=d.metadata; legacy=md.get("License")
 legacy_record=None
 if legacy:
  raw=legacy.encode("utf-8")
  legacy_record={"bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest(),
                 "concise":legacy if len(raw)<=200 and "\n" not in legacy and "\r" not in legacy else None}
 files=[]
 for item in sorted(d.files or [],key=str):
  if not any(word in item.name.lower() for word in ("license","licence","copying","notice")): continue
  text=str(item).replace("\\","/")
  parts=text.split("/")
  if text.startswith("/") or ".." in parts or "." in parts: raise RuntimeError("unsafe license path: "+requested)
  path=d.locate_file(item)
  if path.is_symlink() or not path.is_file(): raise RuntimeError("license file unavailable: "+requested)
  files.append({"path":text,"bytes":path.stat().st_size,"sha256":digest(path)})
 out[re.sub(r"[-_.]+","-",requested).lower()]={"version":d.version,
   "license_expression":md.get("License-Expression"),"legacy_license":legacy_record,
   "classifiers":sorted(x for x in md.get_all("Classifier",[]) if x.startswith("License ::")),
   "license_files":files}
print(json.dumps(out,ensure_ascii=False,sort_keys=True,separators=(",",":")))
'''
    result = subprocess.run([str(python), "-I", "-B", "-c", code,
                             json.dumps(expected, sort_keys=True)], capture_output=True, text=True,
                            env=clean_environment(), timeout=120, check=False)
    if result.returncode:
        raise LicenseAuditError("Python license audit failed: " + result.stderr.strip()[-2000:])
    try:
        records = json.loads(result.stdout)
    except ValueError as exc:
        raise LicenseAuditError("Python license audit output is invalid") from exc
    expected_names = {normalized_name(name) for name in expected}
    if set(records) != expected_names:
        raise LicenseAuditError("Python license audit package set differs")
    if any(not python_record_has_evidence(record) for record in records.values()):
        raise LicenseAuditError("Python package has no license evidence")
    return records


def python_record_has_evidence(record: Any) -> bool:
    if not isinstance(record, dict) or set(record) != {
            "version", "license_expression", "legacy_license", "classifiers", "license_files"}:
        return False
    if not isinstance(record["version"], str) or not record["version"]:
        return False
    expression = record["license_expression"]
    if expression is not None and (not isinstance(expression, str) or not expression.strip()):
        return False
    legacy = record["legacy_license"]
    if legacy is not None:
        if (not isinstance(legacy, dict) or set(legacy) != {"bytes", "sha256", "concise"}
                or not isinstance(legacy["bytes"], int) or isinstance(legacy["bytes"], bool)
                or legacy["bytes"] <= 0 or not valid_sha256(legacy["sha256"])
                or (legacy["concise"] is not None
                    and (not isinstance(legacy["concise"], str) or not legacy["concise"]))):
            return False
    classifiers = record["classifiers"]
    if (not isinstance(classifiers, list) or classifiers != sorted(set(classifiers))
            or any(not isinstance(value, str) or not value.startswith("License ::")
                   for value in classifiers)):
        return False
    files = record["license_files"]
    if not isinstance(files, list) or any(not valid_license_file(item) for item in files):
        return False
    paths = [item["path"] for item in files]
    if paths != sorted(paths) or len(paths) != len(set(paths)):
        return False
    return bool(expression or legacy or classifiers or files)


def valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def valid_license_file(value: Any) -> bool:
    if (not isinstance(value, dict) or set(value) != {"path", "bytes", "sha256"}
            or not isinstance(value["path"], str)
            or not isinstance(value["bytes"], int) or isinstance(value["bytes"], bool)
            or value["bytes"] < 0 or not valid_sha256(value["sha256"])):
        return False
    path = PurePosixPath(value["path"])
    return bool(value["path"] and not path.is_absolute()
                and ".." not in path.parts and "." not in path.parts)


def _safe_location(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise LicenseAuditError("Node package lock contains an unsafe path")
    return path


def node_license_audit(release: Path) -> list[dict[str, Any]]:
    lock_path = release / montage_node_runtime.PACKAGE / "package-lock.json"
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LicenseAuditError("Node package lock is unavailable") from exc
    packages = lock.get("packages")
    if lock.get("lockfileVersion") != 3 or not isinstance(packages, dict):
        raise LicenseAuditError("Node package lock format is unsupported")
    records: list[dict[str, Any]] = []
    for location, locked in sorted(packages.items()):
        if not location:
            continue
        relative = _safe_location(location)
        if not isinstance(locked, dict) or not isinstance(locked.get("version"), str):
            raise LicenseAuditError("Node package lock entry is invalid")
        license_name = locked.get("license")
        if not isinstance(license_name, str) or not license_name:
            raise LicenseAuditError("Node package has no declared license: " + location)
        package = release.joinpath(*relative.parts)
        manifest = package / "package.json"
        optional = bool(locked.get("optional"))
        if not manifest.is_file():
            if optional:
                records.append({"location": location, "version": locked["version"],
                                "license": license_name, "optional": True,
                                "installed": False, "manifest_sha256": None,
                                "license_files": []})
                continue
            raise LicenseAuditError("required Node package is unavailable: " + location)
        if manifest.is_symlink():
            raise LicenseAuditError("Node package manifest is redirected: " + location)
        try:
            value = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LicenseAuditError("Node package manifest is invalid: " + location) from exc
        if not isinstance(value, dict):
            raise LicenseAuditError("Node package manifest is invalid: " + location)
        if value.get("version") != locked["version"] or value.get("license") != license_name:
            raise LicenseAuditError("Node package license identity differs: " + location)
        files = []
        for path in sorted(package.iterdir(), key=lambda item: item.name.lower()):
            if (path.is_file() and not path.is_symlink()
                    and any(word in path.name.lower()
                            for word in ("license", "licence", "copying", "notice"))):
                files.append({"path": path.name, "bytes": path.stat().st_size,
                              "sha256": sha256(path)})
        records.append({"location": location, "version": locked["version"],
                        "license": license_name, "optional": optional,
                        "installed": True, "manifest_sha256": sha256(manifest),
                        "license_files": files})
    if not records:
        raise LicenseAuditError("Node license audit is empty")
    return records


def active_release(workspace: Path) -> tuple[Path, dict[str, Any]]:
    workspace = montage_release.managed_workspace(workspace)
    release = (workspace / montage_release.STORE / "active").resolve()
    document = montage_release.validate_release(release, installed_workspace=workspace)
    return release, document


def build_record(workspace: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    release, document = active_release(workspace)
    main = montage_python_runtime.verify_binding(release, workspace)
    node = montage_node_runtime.validate_binding(release, workspace)
    separation = openmontage_audio_separation.runtime(workspace)
    if main is None or node is None:
        raise LicenseAuditError("main Python and Node runtime receipts are required")
    python_main = python_license_audit(release / "python/bin/python", main["requirements"])
    python_separation = python_license_audit(
        Path(separation["runtime_root"]) / "bin/python", separation["resolved_packages"])
    node_records = node_license_audit(release)
    summary = summarize(python_main, python_separation, node_records)
    return {"format": FORMAT, "release_version": document["version"],
            "release_manifest_sha256": sha256(release / "RELEASE.json"),
            "python_receipt_sha256": sha256(release / montage_python_runtime.RECEIPT),
            "node_receipt_sha256": sha256(release / montage_node_runtime.RECEIPT),
            "separation_receipt_sha256": sha256(workspace / SEPARATION_POINTER),
            "evidence_complete": True, "legal_review_complete": False,
            "python_main": python_main, "python_separation": python_separation,
            "node": node_records, "summary": summary}


def canonical(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n").encode("utf-8")


def validate_record(record: Any) -> None:
    expected = {"format", "release_version", "release_manifest_sha256", "python_receipt_sha256",
                "node_receipt_sha256", "separation_receipt_sha256", "evidence_complete",
                "legal_review_complete", "python_main", "python_separation", "node", "summary"}
    if not isinstance(record, dict) or set(record) != expected or record.get("format") != FORMAT:
        raise LicenseAuditError("runtime license receipt has unsupported content")
    montage_release.checked_version(record["release_version"])
    for key in ("release_manifest_sha256", "python_receipt_sha256", "node_receipt_sha256",
                "separation_receipt_sha256"):
        if not valid_sha256(record[key]):
            raise LicenseAuditError("runtime license receipt hash is invalid")
    if record["evidence_complete"] is not True or record["legal_review_complete"] is not False:
        raise LicenseAuditError("runtime license receipt overstates or lacks its evidence boundary")
    if (not isinstance(record["python_main"], dict) or not record["python_main"]
            or not isinstance(record["python_separation"], dict) or not record["python_separation"]
            or any(not isinstance(name, str) or name != normalized_name(name)
                   for group in (record["python_main"], record["python_separation"])
                   for name in group)
            or any(not python_record_has_evidence(row) for row in record["python_main"].values())
            or any(not python_record_has_evidence(row)
                   for row in record["python_separation"].values())):
        raise LicenseAuditError("runtime license receipt evidence is invalid")
    node = record["node"]
    if not isinstance(node, list) or not node or any(not valid_node_record(row) for row in node):
        raise LicenseAuditError("runtime license receipt Node evidence is invalid")
    locations = [row["location"] for row in node]
    if locations != sorted(locations) or len(locations) != len(set(locations)):
        raise LicenseAuditError("runtime license receipt Node locations are invalid")
    expected_summary = summarize(record["python_main"], record["python_separation"], node)
    if record["summary"] != expected_summary:
        raise LicenseAuditError("runtime license receipt summary differs from evidence")


def valid_node_record(record: Any) -> bool:
    if not isinstance(record, dict) or set(record) != {
            "location", "version", "license", "optional", "installed", "manifest_sha256",
            "license_files"}:
        return False
    try:
        _safe_location(record["location"])
    except (LicenseAuditError, TypeError):
        return False
    if (not isinstance(record["version"], str) or not record["version"]
            or not isinstance(record["license"], str) or not record["license"]
            or not isinstance(record["optional"], bool)
            or not isinstance(record["installed"], bool)
            or not isinstance(record["license_files"], list)
            or any(not valid_license_file(item) for item in record["license_files"])):
        return False
    paths = [item["path"] for item in record["license_files"]]
    if paths != sorted(paths) or len(paths) != len(set(paths)):
        return False
    if record["installed"]:
        return valid_sha256(record["manifest_sha256"])
    return (record["optional"] and record["manifest_sha256"] is None
            and not record["license_files"])


def summarize(python_main: dict[str, Any], python_separation: dict[str, Any],
              node: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "python_main_packages": len(python_main),
        "python_main_with_license_files": sum(bool(row["license_files"])
                                               for row in python_main.values()),
        "python_separation_packages": len(python_separation),
        "python_separation_with_license_files": sum(bool(row["license_files"])
                                                     for row in python_separation.values()),
        "node_locked_packages": len(node),
        "node_installed_packages": sum(row["installed"] for row in node),
        "node_installed_with_license_files": sum(row["installed"] and bool(row["license_files"])
                                                  for row in node),
        "node_declaration_only_installed": sum(row["installed"] and not row["license_files"]
                                               for row in node),
        "node_absent_optional_packages": sum(not row["installed"] for row in node),
    }


def atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise LicenseAuditError("runtime license receipt storage is redirected")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".license-audit-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def attest(workspace: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    with montage_release.update_lock(workspace):
        record = build_record(workspace)
        validate_record(record)
        payload = canonical(record)
        immutable = workspace / STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        if immutable.exists():
            if immutable.is_symlink() or immutable.read_bytes() != payload:
                raise LicenseAuditError("immutable runtime license receipt differs")
        else:
            atomic_write(immutable, payload)
        repeated = build_record(workspace)
        validate_record(repeated)
        if repeated != record:
            raise LicenseAuditError("release or license evidence changed during audit")
        atomic_write(workspace / POINTER, payload)
    return record


def runtime(workspace: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    pointer = workspace / POINTER
    if pointer.is_symlink() or not pointer.is_file():
        raise LicenseAuditError("runtime license receipt is unavailable")
    try:
        record = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LicenseAuditError("runtime license receipt is invalid") from exc
    validate_record(record)
    payload = canonical(record)
    immutable = workspace / STORE / (hashlib.sha256(payload).hexdigest() + ".json")
    if immutable.is_symlink() or not immutable.is_file() or immutable.read_bytes() != payload:
        raise LicenseAuditError("immutable runtime license receipt is unavailable")
    current = build_record(workspace)
    if current != record:
        raise LicenseAuditError("runtime license evidence changed after audit")
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        record = attest(args.workspace)
    except (LicenseAuditError, montage_release.ReleaseError, OSError,
            subprocess.SubprocessError, ValueError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"format": record["format"], "release_version": record["release_version"],
                      "evidence_complete": record["evidence_complete"],
                      "legal_review_complete": record["legal_review_complete"],
                      "summary": record["summary"]}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
