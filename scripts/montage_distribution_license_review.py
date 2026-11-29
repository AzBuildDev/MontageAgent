#!/usr/bin/env python3
"""Create a release-bound technical packet for qualified license review.

The packet converts the exact runtime license audit into a bounded reviewer
queue. It identifies declarations that need attention, but it never decides
compatibility, distribution permission, combined-work status or obligations.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import montage_release
from scripts import montage_runtime_license_audit as license_audit


FORMAT = "montage-distribution-license-review-1"
POINTER = Path("license_review/runtime-current.json")
STORE = Path(montage_release.STORE) / "runtimes/license-review"
ALLOWED_FLAGS = {
    "absent_optional_current_platform",
    "copyleft_agpl_declared",
    "copyleft_gpl_declared",
    "copyleft_lgpl_declared",
    "copyleft_mpl_declared",
    "installed_without_license_file",
    "license_choice_expression",
    "metadata_requires_normalization",
    "multiple_terms_expression",
}
REVIEW_QUESTIONS = [
    "Confirm attribution and notice delivery for every installed dependency.",
    "Confirm source, relinking and replacement obligations for installed LGPL artifacts.",
    "Confirm file-level source obligations for installed MPL artifacts.",
    "Select and document the relied-on branch for every OR license declaration.",
    "Classify the external OpenMontage integration and corresponding-source boundary.",
    "Establish and record the license terms for every externally downloaded model bundle.",
]


class LicenseReviewError(ValueError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n").encode("utf-8")


def evidence_sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def active_release(workspace: Path) -> tuple[Path, dict[str, Any]]:
    workspace = montage_release.managed_workspace(workspace)
    pointer = workspace / montage_release.STORE / "active"
    if not pointer.is_symlink():
        raise LicenseReviewError("active managed release is unavailable")
    release = pointer.resolve()
    document = montage_release.validate_release(release, installed_workspace=workspace)
    return release, document


def python_declaration(record: dict[str, Any]) -> tuple[str, str]:
    if record["license_expression"]:
        return record["license_expression"], "spdx_expression"
    legacy = record["legacy_license"]
    if legacy is not None and legacy["concise"]:
        return legacy["concise"], "legacy_metadata"
    if record["classifiers"]:
        return " AND ".join(record["classifiers"]), "classifier_metadata"
    if legacy is not None:
        return "legacy-text-sha256:" + legacy["sha256"], "legacy_text_digest"
    return "installed-license-files-only", "license_files_only"


def review_flags(declaration: str, *, source: str, installed: bool,
                 license_file_count: int) -> list[str]:
    upper = declaration.upper()
    flags: set[str] = set()
    if "AGPL" in upper:
        flags.add("copyleft_agpl_declared")
    if "LGPL" in upper:
        flags.add("copyleft_lgpl_declared")
    if re.search(r"(?<![AL])GPL", upper):
        flags.add("copyleft_gpl_declared")
    if "MPL" in upper:
        flags.add("copyleft_mpl_declared")
    if re.search(r"(?:^|[\s(])OR(?:$|[\s)])", upper):
        flags.add("license_choice_expression")
    if re.search(r"(?:^|[\s(])AND(?:$|[\s)])", upper):
        flags.add("multiple_terms_expression")
    if source not in {"spdx_expression", "node_lock_declaration"}:
        flags.add("metadata_requires_normalization")
    if installed and license_file_count == 0:
        flags.add("installed_without_license_file")
    if not installed:
        flags.add("absent_optional_current_platform")
    return sorted(flags)


def node_name(location: str) -> str:
    path = PurePosixPath(location)
    if (path.is_absolute() or ".." in path.parts or "." in path.parts
            or "node_modules" not in path.parts):
        raise LicenseReviewError("Node license record has an unsafe lock location")
    index = len(path.parts) - 1 - list(reversed(path.parts)).index("node_modules")
    tail = path.parts[index + 1:]
    if len(tail) == 1:
        return tail[0]
    if len(tail) == 2 and tail[0].startswith("@"):
        return tail[0] + "/" + tail[1]
    raise LicenseReviewError("Node license record has no package identity")


def package_records(audit: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for profile, key in (("main", "python_main"), ("reference_separation", "python_separation")):
        for name, source in audit[key].items():
            declaration, declaration_source = python_declaration(source)
            files = source["license_files"]
            flags = review_flags(declaration, source=declaration_source, installed=True,
                                 license_file_count=len(files))
            records.append({
                "ecosystem": "pypi", "profile": profile, "name": name,
                "version": source["version"], "installed": True, "optional": False,
                "declaration": declaration, "declaration_source": declaration_source,
                "license_file_count": len(files), "evidence_sha256": evidence_sha256(source),
                "review_flags": flags, "review_state": "qualified_review_required",
            })
    for source in audit["node"]:
        installed = source["installed"]
        declaration = source["license"]
        files = source["license_files"]
        flags = review_flags(declaration, source="node_lock_declaration",
                             installed=installed, license_file_count=len(files))
        records.append({
            "ecosystem": "npm", "profile": "resolve_bridge",
            "name": node_name(source["location"]), "version": source["version"],
            "lock_location": source["location"], "installed": installed,
            "optional": source["optional"], "declaration": declaration,
            "declaration_source": "node_lock_declaration",
            "license_file_count": len(files), "evidence_sha256": evidence_sha256(source),
            "review_flags": flags,
            "review_state": ("qualified_review_required" if installed
                             else "not_installed_current_platform"),
        })
    return sorted(records, key=lambda item: (
        item["ecosystem"], item["profile"], item["name"], item["version"],
        item.get("lock_location", "")))


def integration_records(dependencies: dict[str, Any]) -> list[dict[str, Any]]:
    records = []
    for item in dependencies["integrations"]:
        declaration = item["license"]
        flags = review_flags(declaration, source="spdx_expression", installed=True,
                             license_file_count=1)
        records.append({
            "id": item["id"], "revision": item["revision"],
            "delivery": item["delivery"], "declaration": declaration,
            "license_sha256": item["license_sha256"], "review_flags": flags,
            "review_state": "qualified_review_required",
        })
    return sorted(records, key=lambda item: item["id"])


def summarize(packages: list[dict[str, Any]], integrations: list[dict[str, Any]],
              *, model_license_metadata_present: bool) -> dict[str, Any]:
    installed = [item for item in packages if item["installed"]]
    flags = {flag: 0 for flag in sorted(ALLOWED_FLAGS)}
    for item in packages + integrations:
        for flag in item["review_flags"]:
            flags[flag] += 1
    return {
        "package_records": len(packages),
        "installed_packages": len(installed),
        "absent_optional_packages": len(packages) - len(installed),
        "installed_with_license_files": sum(item["license_file_count"] > 0 for item in installed),
        "installed_without_license_files": sum(item["license_file_count"] == 0 for item in installed),
        "integration_records": len(integrations),
        "flag_counts": flags,
        "model_license_metadata_present": model_license_metadata_present,
        "qualified_review_queue": len(installed) + len(integrations) +
        (0 if model_license_metadata_present else 1),
    }


def build_packet(workspace: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    release, document = active_release(workspace)
    audit = license_audit.runtime(workspace)
    audit_pointer = workspace / license_audit.POINTER
    dependencies_path = release / "support/packaging/release-dependencies.json"
    model_path = release / "support/contracts/siglip2_model_lock_metadata.json"
    try:
        dependencies = json.loads(dependencies_path.read_text(encoding="utf-8"))
        model = json.loads(model_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LicenseReviewError("release license-review inputs are unavailable") from exc
    if (dependencies.get("format") != "montage-release-dependencies-1"
            or dependencies.get("public_license_review_complete") is not False
            or {item.get("id") for item in dependencies.get("integrations", [])}
            != {"davinci-resolve-mcp", "openmontage"}):
        raise LicenseReviewError("release dependency inventory is unsupported")
    if model.get("format") != "native-video-retrieval-model-bundle-lock-1":
        raise LicenseReviewError("retrieval-model inventory is unsupported")
    packages = package_records(audit)
    integrations = integration_records(dependencies)
    model_license_metadata_present = isinstance(model.get("license"), str) and bool(model["license"])
    return {
        "format": FORMAT, "release_version": document["version"],
        "release_manifest_sha256": sha256(release / "RELEASE.json"),
        "license_audit_sha256": sha256(audit_pointer),
        "dependency_inventory_sha256": sha256(dependencies_path),
        "model_lock_sha256": sha256(model_path),
        "technical_review_complete": True,
        "qualified_legal_review_complete": False,
        "public_distribution_approved": False,
        "packages": packages, "integrations": integrations,
        "external_model": {
            "model_id": model["model_id"], "revision": model["model_revision"],
            "license_metadata_present": model_license_metadata_present,
            "review_state": "qualified_review_required",
        },
        "review_questions": REVIEW_QUESTIONS,
        "summary": summarize(packages, integrations,
                             model_license_metadata_present=model_license_metadata_present),
    }


def validate_packet(packet: Any) -> None:
    expected = {"format", "release_version", "release_manifest_sha256",
                "license_audit_sha256", "dependency_inventory_sha256", "model_lock_sha256",
                "technical_review_complete", "qualified_legal_review_complete",
                "public_distribution_approved", "packages", "integrations", "external_model",
                "review_questions", "summary"}
    if not isinstance(packet, dict) or set(packet) != expected or packet.get("format") != FORMAT:
        raise LicenseReviewError("license-review packet has unsupported content")
    montage_release.checked_version(packet["release_version"])
    if any(not valid_sha256(packet[key]) for key in (
            "release_manifest_sha256", "license_audit_sha256",
            "dependency_inventory_sha256", "model_lock_sha256")):
        raise LicenseReviewError("license-review packet hash is invalid")
    if (packet["technical_review_complete"] is not True
            or packet["qualified_legal_review_complete"] is not False
            or packet["public_distribution_approved"] is not False
            or packet["review_questions"] != REVIEW_QUESTIONS):
        raise LicenseReviewError("license-review packet overstates its acceptance boundary")
    packages = packet["packages"]
    integrations = packet["integrations"]
    if (not isinstance(packages, list) or not packages
            or packages != sorted(packages, key=lambda item: (
                item["ecosystem"], item["profile"], item["name"], item["version"],
                item.get("lock_location", "")))
            or not isinstance(integrations, list)
            or integrations != sorted(integrations, key=lambda item: item["id"])):
        raise LicenseReviewError("license-review packet ordering is invalid")
    identities = set()
    for item in packages:
        required = {"ecosystem", "profile", "name", "version", "installed", "optional",
                    "declaration", "declaration_source", "license_file_count",
                    "evidence_sha256", "review_flags", "review_state"}
        if item.get("ecosystem") == "npm":
            required.add("lock_location")
        if (set(item) != required or not all(isinstance(item[key], str) and item[key]
                                             for key in ("ecosystem", "profile", "name", "version",
                                                         "declaration", "declaration_source"))
                or not isinstance(item["installed"], bool)
                or not isinstance(item["optional"], bool)
                or not isinstance(item["license_file_count"], int)
                or isinstance(item["license_file_count"], bool)
                or item["license_file_count"] < 0
                or not valid_sha256(item["evidence_sha256"])
                or item["review_flags"] != sorted(set(item["review_flags"]))
                or not set(item["review_flags"]) <= ALLOWED_FLAGS):
            raise LicenseReviewError("license-review package record is invalid")
        identity = (item["ecosystem"], item["profile"], item["name"], item["version"],
                    item.get("lock_location", ""))
        if identity in identities:
            raise LicenseReviewError("license-review package identity is duplicated")
        identities.add(identity)
        if item["installed"]:
            if item["review_state"] != "qualified_review_required":
                raise LicenseReviewError("installed package lacks qualified review boundary")
        elif (item["ecosystem"] != "npm" or not item["optional"]
              or item["review_state"] != "not_installed_current_platform"
              or "absent_optional_current_platform" not in item["review_flags"]):
            raise LicenseReviewError("absent package state is invalid")
    for item in integrations:
        if (set(item) != {"id", "revision", "delivery", "declaration", "license_sha256",
                          "review_flags", "review_state"}
                or not valid_sha256(item["license_sha256"])
                or item["review_flags"] != sorted(set(item["review_flags"]))
                or not set(item["review_flags"]) <= ALLOWED_FLAGS
                or item["review_state"] != "qualified_review_required"):
            raise LicenseReviewError("license-review integration record is invalid")
    model = packet["external_model"]
    if (not isinstance(model, dict)
            or set(model) != {"model_id", "revision", "license_metadata_present", "review_state"}
            or not isinstance(model["license_metadata_present"], bool)
            or model["review_state"] != "qualified_review_required"):
        raise LicenseReviewError("license-review model record is invalid")
    if packet["summary"] != summarize(
            packages, integrations, model_license_metadata_present=model["license_metadata_present"]):
        raise LicenseReviewError("license-review packet summary differs from evidence")


def atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise LicenseReviewError("license-review receipt storage is redirected")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".license-review-", dir=path.parent)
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
        packet = build_packet(workspace)
        validate_packet(packet)
        payload = canonical(packet)
        immutable = workspace / STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        if immutable.exists():
            if immutable.is_symlink() or immutable.read_bytes() != payload:
                raise LicenseReviewError("immutable license-review receipt differs")
        else:
            atomic_write(immutable, payload)
        repeated = build_packet(workspace)
        validate_packet(repeated)
        if repeated != packet:
            raise LicenseReviewError("license-review inputs changed during review")
        atomic_write(workspace / POINTER, payload)
    return packet


def runtime(workspace: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    pointer = workspace / POINTER
    if pointer.is_symlink() or not pointer.is_file():
        raise LicenseReviewError("license-review receipt is unavailable")
    try:
        packet = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LicenseReviewError("license-review receipt is invalid") from exc
    validate_packet(packet)
    payload = canonical(packet)
    immutable = workspace / STORE / (hashlib.sha256(payload).hexdigest() + ".json")
    if immutable.is_symlink() or not immutable.is_file() or immutable.read_bytes() != payload:
        raise LicenseReviewError("immutable license-review receipt is unavailable")
    current = build_packet(workspace)
    if current != packet:
        raise LicenseReviewError("license-review evidence changed after review")
    return packet


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        packet = attest(args.workspace)
    except (LicenseReviewError, license_audit.LicenseAuditError,
            montage_release.ReleaseError, OSError, ValueError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"format": packet["format"],
                      "release_version": packet["release_version"],
                      "technical_review_complete": packet["technical_review_complete"],
                      "qualified_legal_review_complete": packet["qualified_legal_review_complete"],
                      "summary": packet["summary"]}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
