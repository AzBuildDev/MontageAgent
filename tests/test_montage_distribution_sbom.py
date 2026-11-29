from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts import montage_distribution_sbom as sbom
from scripts import montage_release as release


class MontageDistributionSbomTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="montage-sbom-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.release = self.root / "release"
        support = self.release / "support"
        support.mkdir(parents=True)
        (self.release / release.APP / "Contents/MacOS").mkdir(parents=True)
        (self.release / release.APP / "Contents/MacOS/MontageAgent").write_bytes(b"app")
        (self.release / "RELEASE.json").write_text(json.dumps({
            "format": release.FORMAT, "version": "test.1"}) + "\n")
        self.copy("requirements-macos-app.txt")
        self.copy("requirements-native-video.lock")
        self.copy("requirements-macos-beats.txt")
        self.copy("requirements-macos-separation.txt")
        self.copy("requirements-macos-separation.lock")
        self.copy("packaging/separation-runtime-artifacts.json")
        self.copy("packaging/wheels/demucs-4.0.1-py3-none-any.whl")
        self.copy("packaging/licenses/Demucs-MIT.txt")
        self.copy("contracts/siglip2_model_lock_metadata.json")
        self.copy("packaging/release-dependencies.json")
        self.copy("LICENSE")
        self.copy("packaging/licenses/OpenMontage-AGPL-3.0.txt")
        self.copy("vendor/davinci-resolve-mcp/LICENSE")
        self.copy("vendor/davinci-resolve-mcp/package.json")
        self.copy("vendor/davinci-resolve-mcp/package-lock.json")
        files = []
        for path in sorted(support.rglob("*")):
            if path.is_file():
                files.append({"path": path.relative_to(support).as_posix(), "bytes": path.stat().st_size,
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        (support / "SOURCE_EXPORT.json").write_text(json.dumps({
            "contract_set": "fixture", "file_count": len(files), "files": files}, sort_keys=True) + "\n")
        self.validate_release = patch.object(release, "validate_release", return_value={
            "format": release.FORMAT, "version": "test.1"})
        self.validate_release_mock = self.validate_release.start()
        self.addCleanup(self.validate_release.stop)
        self.signature = patch.object(sbom, "signature_evidence", return_value={
            "authorities": ["Apple Development: Test"], "team_identifier": "TEST",
            "developer_id_application": False})
        self.signature.start()
        self.addCleanup(self.signature.stop)

    def copy(self, name: str) -> None:
        source = sbom.ROOT / name
        target = self.release / "support" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def build(self, **kwargs) -> dict:
        return sbom.build_sbom(self.release, openmontage_root=None, **kwargs)

    def properties(self, document: dict) -> dict[str, str]:
        return {item["name"].removeprefix(sbom.PROPERTY_PREFIX): item["value"]
                for item in document["metadata"]["properties"]}

    def test_lock_only_inventory_is_deterministic_and_not_public_ready(self):
        first = self.build()
        second = self.build()
        self.assertEqual(first, second)
        sbom.validate_document(first)
        properties = self.properties(first)
        self.assertEqual(properties["public_distribution_ready"], "false")
        self.assertEqual(properties["runtime_receipts_complete"], "false")
        self.assertEqual(properties["python_component_count"], "60")
        self.assertEqual(properties["node_component_count"], "194")
        self.assertEqual(properties["separation_direct_component_count"], "5")
        self.assertEqual(properties["separation_component_count"], "28")
        self.assertEqual(properties["separation_transitive_lock_complete"], "true")
        self.assertEqual(properties["external_tools_receipt_complete"], "false")
        self.assertEqual(properties["all_runtime_receipts_complete"], "false")
        self.assertEqual(len(first["components"]), 290)
        self.assertEqual(first["metadata"]["component"]["licenses"], [{"expression": "Apache-2.0"}])
        states = {p["value"] for component in first["components"]
                  for p in component.get("properties", []) if p["name"].endswith(":runtime_state")}
        self.assertIn("locked_candidate", states)
        serialized = json.dumps(first, ensure_ascii=False)
        self.assertNotIn(str(self.root), serialized)
        self.assertNotIn(str(sbom.ROOT), serialized)

    def test_exact_receipts_upgrade_runtime_state_but_cannot_approve_distribution(self):
        packages, sources = sbom.pinned_python(self.release / "support", "beats")
        python_receipt = self.release / "PYTHON_RUNTIME.json"
        python_value = {
            "format": "montage-python-runtime-1", "profile": "beats",
            "requirements": packages, "source": sources,
            "python": {"version": "3.13.9", "implementation": "cpython",
                       "platform": "darwin", "arch": "arm64"}}
        python_receipt.write_text(json.dumps(python_value))
        node_package, _ = sbom.node_lock(self.release / "support")
        node_receipt = self.release / "NODE_RUNTIME.json"
        node_value = {
            "format": "montage-node-runtime-1", "source": node_package["source"],
            "node": {"version": "v26.0.0", "abi": "147", "platform": "darwin", "arch": "arm64"}}
        node_receipt.write_text(json.dumps(node_value))
        with patch.object(sbom, "bound_workspace", return_value=self.root), \
                patch.object(sbom.python_runtime, "validate_binding", return_value=python_value), \
                patch.object(sbom.node_runtime, "validate_binding", return_value=node_value), \
                patch.object(sbom, "observed_node_packages",
                             return_value={item["location"] for item in sbom.node_lock(self.release / "support")[1]}):
            document = self.build(python_receipt=python_receipt, node_receipt=node_receipt)
        self.assertEqual(self.validate_release_mock.call_args.kwargs,
                         {"installed_workspace": self.root})
        properties = self.properties(document)
        self.assertEqual(properties["runtime_receipts_complete"], "true")
        self.assertEqual(properties["public_distribution_ready"], "false")
        self.assertEqual(properties["node_installed_component_count"], "194")
        self.assertEqual(properties["node_absent_optional_component_count"], "0")

    def test_observed_node_packages_rejects_missing_required_and_allows_optional(self):
        records = [
            {"location": "node_modules/required", "name": "required", "version": "1.0.0", "optional": False},
            {"location": "node_modules/optional", "name": "optional", "version": "2.0.0", "optional": True},
        ]
        modules = self.release / "node_modules/required"
        modules.mkdir(parents=True)
        (modules / "package.json").write_text(json.dumps({"name": "required", "version": "1.0.0"}))
        self.assertEqual(sbom.observed_node_packages(self.release, records), {"node_modules/required"})
        (modules / "package.json").unlink()
        with self.assertRaisesRegex(sbom.SbomError, "required Node runtime package is missing"):
            sbom.observed_node_packages(self.release, records)

    def test_exact_separation_receipt_upgrades_only_separation_components(self):
        receipt = self.root / "audio_separation/runtime-current.json"
        receipt.parent.mkdir()
        receipt.write_text("{}")
        with patch.object(sbom, "bound_workspace", return_value=self.root), \
                patch.object(sbom, "verified_separation_receipt",
                             return_value={"version": "3.13.9", "platform": "darwin", "arch": "arm64"}):
            document = self.build(separation_receipt=receipt)
        properties = self.properties(document)
        self.assertEqual(properties["separation_runtime_receipt_complete"], "true")
        states = {value["value"] for component in document["components"]
                  for value in component.get("properties", [])
                  if value["name"].endswith(":runtime_state") and
                  any(prop["value"] == "reference_separation"
                      for prop in component.get("properties", [])
                      if prop["name"].endswith(":runtime_profile"))}
        self.assertEqual(states, {"installed_version_verified"})

    def test_exact_external_tool_receipt_upgrades_three_tools_without_paths(self):
        receipt = self.root / "external_tools/runtime-current.json"
        receipt.parent.mkdir()
        receipt.write_text("{}")
        executable = {"path": "/private/tool", "resolved_path": "/private/tool",
                      "bytes": 123, "sha256": "a" * 64}
        tools = {
            "FFmpeg": {"version": "8.1.2", "ffmpeg": executable,
                       "ffprobe": {**executable, "sha256": "b" * 64}},
            "Claude CLI": {"version": "2.1.207", "executable": executable},
            "DaVinci Resolve": {"version": "21.1.0", "build": "21.1.00014",
                                "bundle_identifier": "com.example.resolve",
                                "info_plist_sha256": "c" * 64, "binary": executable,
                                "signature": {"cdhash": "hash", "signature": "adhoc",
                                              "strict_valid": True,
                                              "team_identifier": "TEAM"}},
        }
        with patch.object(sbom, "bound_workspace", return_value=self.root), \
                patch.object(sbom, "verified_external_tools_receipt", return_value=tools):
            document = self.build(external_tools_receipt=receipt)
        properties = self.properties(document)
        self.assertEqual(properties["external_tools_receipt_complete"], "true")
        self.assertEqual(properties["all_runtime_receipts_complete"], "false")
        selected = {component["name"]: component for component in document["components"]
                    if component["name"] in tools}
        self.assertEqual(set(selected), set(tools))
        for name, component in selected.items():
            state = {item["name"]: item["value"] for item in component["properties"]}
            self.assertEqual(state[sbom.PROPERTY_PREFIX + "runtime_state"],
                             "installed_binary_verified")
            self.assertEqual(component["version"], tools[name]["version"])
        serialized = json.dumps(document)
        self.assertNotIn("/private/tool", serialized)

    def test_license_audit_requires_all_package_runtime_receipts(self):
        receipt = self.root / "license_audit/runtime-current.json"
        receipt.parent.mkdir()
        receipt.write_text("{}")
        with self.assertRaisesRegex(sbom.SbomError, "requires all package runtime receipts"):
            self.build(license_audit_receipt=receipt)

    def test_license_review_requires_runtime_license_audit(self):
        receipt = self.root / "license_review/runtime-current.json"
        receipt.parent.mkdir()
        receipt.write_text("{}")
        with self.assertRaisesRegex(sbom.SbomError, "requires the runtime license audit"):
            self.build(license_review_receipt=receipt)

    def test_license_audit_enriches_components_without_claiming_legal_review(self):
        python_receipt = self.release / "PYTHON_RUNTIME.json"
        node_receipt = self.release / "NODE_RUNTIME.json"
        separation_receipt = self.root / "audio_separation/runtime-current.json"
        license_receipt = self.root / "license_audit/runtime-current.json"
        review_receipt = self.root / "license_review/runtime-current.json"
        for path in (python_receipt, node_receipt, separation_receipt, license_receipt,
                     review_receipt):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
        python_packages, _ = sbom.pinned_python(self.release / "support", "beats")
        separation_packages = sbom.pinned_hashed_requirements(
            self.release / "support/requirements-macos-separation.lock")
        _, node_packages = sbom.node_lock(self.release / "support")
        python_evidence = lambda version: {
            "version": version, "license_expression": "MIT", "legacy_license": None,
            "classifiers": [], "license_files": [
                {"path": "LICENSE", "bytes": 7, "sha256": "a" * 64}],
        }
        node_evidence = [{"location": item["location"], "version": item["version"],
                          "license": item["license"], "optional": item["optional"],
                          "installed": True, "manifest_sha256": "b" * 64,
                          "license_files": [{"path": "LICENSE", "bytes": 7,
                                             "sha256": "c" * 64}]}
                         for item in node_packages]
        record = {
            "python_main": {name: python_evidence(version)
                            for name, version in python_packages.items()},
            "python_separation": {name: python_evidence(item["version"])
                                  for name, item in separation_packages.items()},
            "node": node_evidence, "legal_review_complete": False,
        }
        node_info = {"version": "v26.0.0", "abi": "147", "platform": "darwin",
                     "arch": "arm64",
                     "installed_locations": {item["location"] for item in node_packages}}
        review_packet = {
            "technical_review_complete": True, "qualified_legal_review_complete": False,
            "summary": {"qualified_review_queue": 12,
                        "installed_without_license_files": 3,
                        "model_license_metadata_present": False},
        }
        with patch.object(sbom, "bound_workspace", return_value=self.root), \
                patch.object(sbom, "verified_python_receipt", return_value={
                    "version": "3.13.9", "implementation": "cpython",
                    "platform": "darwin", "arch": "arm64"}), \
                patch.object(sbom, "verified_node_receipt", return_value=node_info), \
                patch.object(sbom, "verified_separation_receipt", return_value={
                    "version": "3.13.9", "platform": "darwin", "arch": "arm64"}), \
                patch.object(sbom, "verified_license_audit_receipt", return_value=record), \
                patch.object(sbom, "verified_license_review_receipt",
                             return_value=review_packet):
            document = self.build(python_receipt=python_receipt, node_receipt=node_receipt,
                                  separation_receipt=separation_receipt,
                                  license_audit_receipt=license_receipt,
                                  license_review_receipt=review_receipt)
        properties = self.properties(document)
        self.assertEqual(properties["dependency_license_evidence_complete"], "true")
        self.assertEqual(properties["dependency_license_legal_review_complete"], "false")
        self.assertEqual(properties["dependency_license_technical_review_complete"], "true")
        self.assertEqual(properties["dependency_license_review_flagged_component_count"], "12")
        self.assertEqual(properties["dependency_license_review_installed_without_file_count"], "3")
        self.assertEqual(properties["dependency_license_model_metadata_present"], "false")
        self.assertEqual(properties["public_distribution_ready"], "false")
        main = next(component for component in document["components"]
                    if component["name"] == "click" and any(
                        value["value"] == "beats" for value in component["properties"]
                        if value["name"].endswith(":runtime_profile")))
        self.assertEqual(main["licenses"], [{"expression": "MIT"}])
        main_properties = {item["name"]: item["value"] for item in main["properties"]}
        self.assertEqual(main_properties[sbom.PROPERTY_PREFIX + "license_evidence_state"],
                         "installed_metadata_and_files_verified")
        serialized = json.dumps(document)
        self.assertNotIn('"path": "LICENSE"', serialized)

    def test_changed_source_is_rejected(self):
        (self.release / "support/requirements-native-video.lock").write_text("changed\n")
        with self.assertRaisesRegex(sbom.SbomError, "source differs"):
            self.build()

    def test_unlisted_source_file_is_rejected(self):
        (self.release / "support/private-token.txt").write_text("secret")
        with self.assertRaisesRegex(sbom.SbomError, "outside its source manifest"):
            self.build()

    def test_changed_integration_license_is_rejected_even_if_source_manifest_matches(self):
        path = self.release / "support/vendor/davinci-resolve-mcp/LICENSE"
        path.write_text("changed")
        manifest_path = self.release / "support/SOURCE_EXPORT.json"
        manifest = json.loads(manifest_path.read_text())
        for item in manifest["files"]:
            if item["path"] == "vendor/davinci-resolve-mcp/LICENSE":
                item["bytes"] = path.stat().st_size
                item["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n")
        with self.assertRaisesRegex(sbom.SbomError, "license evidence differs"):
            self.build()

    def test_changed_demucs_wheel_is_rejected_even_if_source_manifest_matches(self):
        path = self.release / "support/packaging/wheels/demucs-4.0.1-py3-none-any.whl"
        path.write_bytes(path.read_bytes() + b"changed")
        manifest_path = self.release / "support/SOURCE_EXPORT.json"
        manifest = json.loads(manifest_path.read_text())
        for item in manifest["files"]:
            if item["path"] == "packaging/wheels/demucs-4.0.1-py3-none-any.whl":
                item["bytes"] = path.stat().st_size
                item["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n")
        with self.assertRaisesRegex(sbom.SbomError, "Demucs artifact evidence differs"):
            self.build()

    def test_receipt_lock_mismatch_is_rejected(self):
        receipt = self.release / "NODE_RUNTIME.json"
        value = {"format": "montage-node-runtime-1", "source": {},
                 "node": {"version": "v26.0.0", "abi": "147", "platform": "darwin", "arch": "arm64"}}
        receipt.write_text(json.dumps(value))
        with patch.object(sbom, "bound_workspace", return_value=self.root), \
                patch.object(sbom.node_runtime, "validate_binding", return_value=value), \
                self.assertRaisesRegex(sbom.SbomError, "does not prove"):
            self.build(node_receipt=receipt)

    def test_receipt_outside_release_is_rejected(self):
        receipt = self.root / "NODE_RUNTIME.json"
        receipt.write_text("{}")
        with self.assertRaisesRegex(sbom.SbomError, "unavailable"):
            self.build(node_receipt=receipt)

    def test_duplicate_component_reference_is_rejected(self):
        document = self.build()
        document["components"].append(document["components"][0])
        with self.assertRaisesRegex(sbom.SbomError, "not unique"):
            sbom.validate_document(document)

    def test_output_is_create_only(self):
        output = self.root / "bom.cdx.json"
        sbom.write_sbom(output, self.build())
        original = output.read_bytes()
        with self.assertRaises(FileExistsError):
            sbom.write_sbom(output, self.build())
        self.assertEqual(output.read_bytes(), original)

    def test_app_symlink_escape_is_rejected(self):
        link = self.release / release.APP / "Contents/escaped"
        link.symlink_to("../../../../outside")
        with self.assertRaisesRegex(sbom.SbomError, "escaping symlink"):
            self.build()


if __name__ == "__main__":
    unittest.main()
