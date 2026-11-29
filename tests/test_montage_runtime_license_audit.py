from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import montage_runtime_license_audit as audit


class MontageRuntimeLicenseAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="montage-license-audit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    @staticmethod
    def license_file(path: str = "LICENSE") -> dict:
        return {"path": path, "bytes": 7, "sha256": "a" * 64}

    @classmethod
    def python_record(cls, version: str = "1.0") -> dict:
        return {"version": version, "license_expression": "MIT", "legacy_license": None,
                "classifiers": [], "license_files": [cls.license_file()]}

    @classmethod
    def node_record(cls, *, installed: bool = True, optional: bool = False,
                    location: str = "node_modules/example") -> dict:
        return {"location": location, "version": "1.0.0", "license": "MIT",
                "optional": optional, "installed": installed,
                "manifest_sha256": "b" * 64 if installed else None,
                "license_files": [cls.license_file()] if installed else []}

    @classmethod
    def record(cls) -> dict:
        main = {"example": cls.python_record()}
        separation = {"demucs": cls.python_record("4.0.1")}
        node = [cls.node_record()]
        return {"format": audit.FORMAT, "release_version": "test.1",
                "release_manifest_sha256": "c" * 64,
                "python_receipt_sha256": "d" * 64, "node_receipt_sha256": "e" * 64,
                "separation_receipt_sha256": "f" * 64, "evidence_complete": True,
                "legal_review_complete": False, "python_main": main,
                "python_separation": separation, "node": node,
                "summary": audit.summarize(main, separation, node)}

    def test_validate_record_rejects_tampered_summary_paths_and_boundaries(self) -> None:
        record = self.record()
        audit.validate_record(record)
        record["summary"]["node_installed_packages"] = 0
        with self.assertRaisesRegex(audit.LicenseAuditError, "summary differs"):
            audit.validate_record(record)
        record = self.record()
        record["python_main"]["example"]["license_files"][0]["path"] = "../LICENSE"
        with self.assertRaisesRegex(audit.LicenseAuditError, "evidence is invalid"):
            audit.validate_record(record)
        record = self.record()
        record["legal_review_complete"] = True
        with self.assertRaisesRegex(audit.LicenseAuditError, "overstates"):
            audit.validate_record(record)

    def test_validate_record_rejects_invalid_absent_node_package(self) -> None:
        record = self.record()
        row = record["node"][0]
        row.update({"installed": False, "optional": False, "manifest_sha256": None,
                    "license_files": []})
        record["summary"] = audit.summarize(record["python_main"],
                                             record["python_separation"], record["node"])
        with self.assertRaisesRegex(audit.LicenseAuditError, "Node evidence is invalid"):
            audit.validate_record(record)

    def write_node_lock(self, packages: dict) -> Path:
        release = self.root / "release"
        root = release / "support/vendor/davinci-resolve-mcp"
        root.mkdir(parents=True, exist_ok=True)
        (root / "package-lock.json").write_text(json.dumps({
            "lockfileVersion": 3, "packages": {"": {}, **packages}}), encoding="utf-8")
        return release

    def install_node_package(self, release: Path, location: str, *, version: str = "1.0.0",
                             license_name: str = "MIT") -> Path:
        package = release.joinpath(*Path(location).parts)
        package.mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({
            "version": version, "license": license_name}), encoding="utf-8")
        (package / "LICENSE").write_text("license", encoding="utf-8")
        return package

    def test_node_audit_binds_manifest_and_allows_only_absent_optional(self) -> None:
        release = self.write_node_lock({
            "node_modules/installed": {"version": "1.0.0", "license": "MIT"},
            "node_modules/optional": {"version": "2.0.0", "license": "ISC", "optional": True},
        })
        self.install_node_package(release, "node_modules/installed")
        records = audit.node_license_audit(release)
        self.assertEqual([row["installed"] for row in records], [True, False])
        self.assertEqual(records[0]["license_files"][0]["path"], "LICENSE")
        manifest = release / "node_modules/installed/package.json"
        manifest.write_text(json.dumps({"version": "1.0.0", "license": "Apache-2.0"}))
        with self.assertRaisesRegex(audit.LicenseAuditError, "identity differs"):
            audit.node_license_audit(release)

    def test_node_audit_rejects_missing_required_unsafe_location_and_bad_json(self) -> None:
        release = self.write_node_lock({
            "node_modules/required": {"version": "1.0.0", "license": "MIT"}})
        with self.assertRaisesRegex(audit.LicenseAuditError, "required Node package"):
            audit.node_license_audit(release)
        release = self.write_node_lock({
            "../escape": {"version": "1.0.0", "license": "MIT"}})
        with self.assertRaisesRegex(audit.LicenseAuditError, "unsafe path"):
            audit.node_license_audit(release)
        release = self.write_node_lock({
            "node_modules/bad": {"version": "1.0.0", "license": "MIT"}})
        package = self.install_node_package(release, "node_modules/bad")
        (package / "package.json").write_text("not-json")
        with self.assertRaisesRegex(audit.LicenseAuditError, "manifest is invalid"):
            audit.node_license_audit(release)

    def test_attest_writes_immutable_receipt_and_runtime_detects_drift(self) -> None:
        record = self.record()
        with patch.object(audit.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(audit.montage_release, "update_lock", return_value=nullcontext()), \
                patch.object(audit, "build_record", return_value=record):
            self.assertEqual(audit.attest(self.root), record)
        payload = audit.canonical(record)
        immutable = self.root / audit.STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        self.assertEqual(immutable.read_bytes(), payload)
        self.assertEqual((self.root / audit.POINTER).read_bytes(), payload)
        changed = self.record()
        changed["release_manifest_sha256"] = "0" * 64
        with patch.object(audit.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(audit, "build_record", return_value=changed), \
                self.assertRaisesRegex(audit.LicenseAuditError, "changed after audit"):
            audit.runtime(self.root)

    def test_attest_rejects_evidence_that_changes_during_audit(self) -> None:
        first = self.record()
        second = self.record()
        second["python_main"]["example"]["license_expression"] = "Apache-2.0"
        with patch.object(audit.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(audit.montage_release, "update_lock", return_value=nullcontext()), \
                patch.object(audit, "build_record", side_effect=[first, second]), \
                self.assertRaisesRegex(audit.LicenseAuditError, "changed during audit"):
            audit.attest(self.root)

    def test_clean_environment_does_not_forward_credentials_or_python_injection(self) -> None:
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "secret", "PYTHONPATH": "/private/hook",
                                     "PATH": "/bin", "HOME": "/home/test"}, clear=True):
            self.assertEqual(audit.clean_environment(), {
                "HOME": "/home/test", "PATH": "/bin", "LANG": "C", "LC_ALL": "C"})


if __name__ == "__main__":
    unittest.main()
