"""Direct dependency records must describe the source we actually ship."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts.export_public_source import export, scan_tree

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = "packaging/release-dependencies.json"


class ReleaseDependencyInventoryTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads((ROOT / INVENTORY).read_text())

    def test_scope_does_not_claim_public_or_transitive_acceptance(self):
        self.assertEqual(self.document["format"], "montage-release-dependencies-1")
        self.assertEqual(self.document["distribution"], "local_development")
        self.assertIs(self.document["public_license_review_complete"], False)
        self.assertIn("not a complete transitive SBOM", self.document["scope"])
        self.assertTrue(self.document["remaining_public_release_work"])

    def test_integration_pins_and_licenses_match_preserved_notices(self):
        notices = (ROOT / self.document["notices_file"]).read_text()
        records = {item["id"]: item for item in self.document["integrations"]}
        self.assertEqual(set(records), {"davinci-resolve-mcp", "openmontage"})
        for item in records.values():
            self.assertIn(item["revision"], notices)
            self.assertIn(item["license"], notices)
        upstream = records["openmontage"]
        tree = ast.parse((ROOT / upstream["adapter_file"]).read_text())
        constants = {node.targets[0].id: node.value.value for node in tree.body
                     if isinstance(node, ast.Assign) and len(node.targets) == 1
                     and isinstance(node.targets[0], ast.Name)
                     and isinstance(node.value, ast.Constant)}
        self.assertEqual(upstream["revision"], constants["DEFAULT_PINNED_COMMIT"])
        self.assertEqual(upstream["repository"], constants["UPSTREAM_REPO_URL"])
        self.assertEqual(upstream["license"], constants["UPSTREAM_LICENSE"])

    def test_external_engine_source_is_not_bundled_but_verbatim_license_is(self):
        records = {item["id"]: item for item in self.document["integrations"]}
        self.assertEqual(records["openmontage"]["delivery"], "external_user_installed_checkout")
        self.assertNotIn("source_directory", records["openmontage"])
        self.assertFalse(records["openmontage"]["source_code_bundled_in_app"])
        self.assertTrue(records["openmontage"]["license_text_bundled_in_app"])
        bundled = records["davinci-resolve-mcp"]
        self.assertEqual(bundled["delivery"], "modified_source_in_support")
        self.assertIn("MIT License", (ROOT / bundled["license_file"]).read_text())
        for record in records.values():
            license_path = ROOT / record["license_file"]
            self.assertEqual(hashlib.sha256(license_path.read_bytes()).hexdigest(),
                             record["license_sha256"])
        self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE",
                      (ROOT / records["openmontage"]["license_file"]).read_text())

    def test_runtime_inputs_are_existing_relative_files_not_private_paths(self):
        paths = [self.document["notices_file"], self.document["project_license_file"],
                 self.document["app_license_manifest"], self.document["sbom_generator"]]
        for item in self.document["runtime_inputs"]:
            paths.extend(item["files"])
        for item in self.document["integrations"]:
            paths.extend(item[key] for key in ("license_file", "adapter_file", "music_adapter_file")
                         if item.get(key))
        for name in paths:
            with self.subTest(path=name):
                self.assertFalse(Path(name).is_absolute())
                self.assertNotIn("..", Path(name).parts)
                self.assertTrue((ROOT / name).is_file())
        self.assertEqual(set(self.document["assets_not_bundled"]),
                         {"model_weights", "source_videos", "acquired_music", "semantic_databases", "api_credentials"})

    def test_separation_lock_and_rebuilt_demucs_wheel_are_hash_bound(self):
        record = next(item for item in self.document["runtime_inputs"]
                      if item["id"] == "optional-reference-separation")
        expected = {"requirements-macos-separation.txt", "requirements-macos-separation.lock",
                    "packaging/separation-runtime-artifacts.json",
                    "packaging/wheels/demucs-4.0.1-py3-none-any.whl",
                    "packaging/licenses/Demucs-MIT.txt"}
        self.assertEqual(set(record["files"]), expected)
        artifact = json.loads((ROOT / "packaging/separation-runtime-artifacts.json").read_text())
        lock = ROOT / artifact["transitive_lock"]["file"]
        wheel = ROOT / artifact["demucs_wheel"]["file"]
        license_path = ROOT / artifact["demucs_wheel"]["license_file"]
        self.assertEqual(hashlib.sha256(lock.read_bytes()).hexdigest(),
                         artifact["transitive_lock"]["sha256"])
        self.assertEqual(hashlib.sha256(wheel.read_bytes()).hexdigest(),
                         artifact["demucs_wheel"]["sha256"])
        self.assertEqual(hashlib.sha256(license_path.read_bytes()).hexdigest(),
                         artifact["demucs_wheel"]["license_sha256"])
        with zipfile.ZipFile(wheel) as archive:
            bundled = archive.read("demucs-4.0.1.dist-info/licenses/LICENSE")
        self.assertEqual(bundled, license_path.read_bytes())
        selections = [line for line in lock.read_text().splitlines()
                      if line and not line.startswith("#")]
        self.assertEqual(len(selections), 28)
        self.assertTrue(all(" --hash=sha256:" in line for line in selections))

    def test_runtime_attestations_are_release_bound_and_remaining_work_is_current(self):
        records = {item["id"]: item for item in self.document["runtime_inputs"]}
        self.assertEqual(records["external-tool-attestation"], {
            "id": "external-tool-attestation", "delivery": "release_bound_local_receipt",
            "files": ["scripts/montage_external_tools.py"]})
        self.assertEqual(records["runtime-license-audit"], {
            "id": "runtime-license-audit", "delivery": "release_bound_local_receipt",
            "files": ["scripts/montage_runtime_license_audit.py"]})
        self.assertEqual(records["distribution-license-review"], {
            "id": "distribution-license-review", "delivery": "release_bound_local_receipt",
            "files": ["scripts/montage_distribution_license_review.py"]})
        remaining = " ".join(self.document["remaining_public_release_work"]).lower()
        self.assertNotIn("external-tool attestation", remaining)
        self.assertNotIn("complete remaining transitive dependency license review", remaining)
        self.assertIn("qualified dependency-license compatibility", remaining)

    def test_real_allowlisted_export_includes_inventory_and_license_evidence(self):
        with tempfile.TemporaryDirectory(prefix="montage-dependency-export-") as temporary:
            target = Path(temporary) / "support"
            manifest = export(ROOT, target, ROOT / "packaging/public-source-roots.txt")
            names = {item["path"] for item in json.loads(manifest.read_text())["files"]}
            self.assertIn(INVENTORY, names)
            self.assertIn(self.document["sbom_generator"], names)
            self.assertEqual((target / INVENTORY).read_bytes(), (ROOT / INVENTORY).read_bytes())
            for name in ("THIRD_PARTY_NOTICES.md", "LICENSE", "vendor/davinci-resolve-mcp/LICENSE",
                         "packaging/app-license-files.txt",
                         "packaging/licenses/OpenMontage-AGPL-3.0.txt"):
                self.assertIn(name, names)
            self.assertEqual(scan_tree(target), [])
            self.assertFalse((target / "work").exists())
            self.assertFalse((target / "semantic_databases").exists())


if __name__ == "__main__":
    unittest.main()
