from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import montage_distribution_license_review as review


class MontageDistributionLicenseReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="montage-license-review-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.release = self.root / ".montage-release/versions/test.1"
        support = self.release / "support"
        (support / "packaging").mkdir(parents=True)
        (support / "contracts").mkdir(parents=True)
        (self.release / "RELEASE.json").write_text(json.dumps({
            "format": "montage-local-release-1", "version": "test.1"}) + "\n")
        active = self.root / ".montage-release/active"
        active.parent.mkdir(parents=True, exist_ok=True)
        active.symlink_to(self.release)
        dependencies = {
            "format": "montage-release-dependencies-1",
            "public_license_review_complete": False,
            "integrations": [
                {"id": "davinci-resolve-mcp", "revision": "a" * 40,
                 "delivery": "modified_source_in_support", "license": "MIT",
                 "license_sha256": "a" * 64},
                {"id": "openmontage", "revision": "b" * 40,
                 "delivery": "external_user_installed_checkout", "license": "AGPL-3.0",
                 "license_sha256": "b" * 64},
            ],
        }
        (support / "packaging/release-dependencies.json").write_text(json.dumps(dependencies))
        (support / "contracts/siglip2_model_lock_metadata.json").write_text(json.dumps({
            "format": "native-video-retrieval-model-bundle-lock-1",
            "model_id": "example/model", "model_revision": "c" * 40}))
        pointer = self.root / review.license_audit.POINTER
        pointer.parent.mkdir(parents=True)
        pointer.write_text("{}")

    @staticmethod
    def python_record(version: str, declaration: str) -> dict:
        return {"version": version, "license_expression": declaration,
                "legacy_license": None, "classifiers": [],
                "license_files": [{"path": "LICENSE", "bytes": 7, "sha256": "c" * 64}]}

    def audit(self) -> dict:
        return {
            "python_main": {"certifi": self.python_record("1.0", "MPL-2.0")},
            "python_separation": {"lameenc": self.python_record("2.0", "LGPL-3.0-or-later")},
            "node": [
                {"location": "node_modules/jszip", "version": "3.0", "license": "(MIT OR GPL-3.0-or-later)",
                 "optional": False, "installed": True, "manifest_sha256": "d" * 64,
                 "license_files": []},
                {"location": "node_modules/@img/libvips", "version": "4.0", "license": "LGPL-3.0-or-later",
                 "optional": True, "installed": False, "manifest_sha256": None,
                 "license_files": []},
            ],
        }

    def build(self) -> dict:
        with patch.object(review.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(review.montage_release, "validate_release", return_value={
                    "format": "montage-local-release-1", "version": "test.1"}), \
                patch.object(review.license_audit, "runtime", return_value=self.audit()):
            return review.build_packet(self.root)

    def test_build_packet_creates_bounded_qualified_review_queue(self) -> None:
        packet = self.build()
        review.validate_packet(packet)
        self.assertTrue(packet["technical_review_complete"])
        self.assertFalse(packet["qualified_legal_review_complete"])
        self.assertFalse(packet["public_distribution_approved"])
        self.assertEqual(packet["summary"]["package_records"], 4)
        self.assertEqual(packet["summary"]["installed_packages"], 3)
        self.assertEqual(packet["summary"]["absent_optional_packages"], 1)
        self.assertEqual(packet["summary"]["installed_without_license_files"], 1)
        self.assertEqual(packet["summary"]["qualified_review_queue"], 6)
        self.assertFalse(packet["external_model"]["license_metadata_present"])
        jszip = next(item for item in packet["packages"] if item["name"] == "jszip")
        self.assertEqual(jszip["review_flags"], [
            "copyleft_gpl_declared", "installed_without_license_file",
            "license_choice_expression"])
        absent = next(item for item in packet["packages"] if item["name"] == "@img/libvips")
        self.assertEqual(absent["review_state"], "not_installed_current_platform")
        self.assertIn("absent_optional_current_platform", absent["review_flags"])
        upstream = next(item for item in packet["integrations"] if item["id"] == "openmontage")
        self.assertEqual(upstream["review_flags"], ["copyleft_agpl_declared"])
        serialized = json.dumps(packet)
        self.assertNotIn(str(self.root), serialized)

    def test_python_legacy_metadata_is_flagged_for_normalization(self) -> None:
        source = self.python_record("1.0", "MIT")
        source.update({"license_expression": None,
                       "legacy_license": {"bytes": 3, "sha256": "e" * 64,
                                          "concise": "MIT"}})
        declaration, kind = review.python_declaration(source)
        self.assertEqual((declaration, kind), ("MIT", "legacy_metadata"))
        self.assertEqual(review.review_flags(declaration, source=kind, installed=True,
                                             license_file_count=1),
                         ["metadata_requires_normalization"])

    def test_spdx_or_later_suffix_is_not_a_choice_expression(self) -> None:
        flags = review.review_flags("LGPL-3.0-or-later", source="spdx_expression",
                                    installed=True, license_file_count=1)
        self.assertEqual(flags, ["copyleft_lgpl_declared"])
        selected = review.review_flags("(MIT OR GPL-3.0-or-later)",
                                       source="node_lock_declaration",
                                       installed=True, license_file_count=1)
        self.assertIn("license_choice_expression", selected)

    def test_validate_packet_rejects_legal_overstatement_and_summary_drift(self) -> None:
        packet = self.build()
        packet["qualified_legal_review_complete"] = True
        with self.assertRaisesRegex(review.LicenseReviewError, "overstates"):
            review.validate_packet(packet)
        packet = self.build()
        packet["summary"]["installed_packages"] = 0
        with self.assertRaisesRegex(review.LicenseReviewError, "summary differs"):
            review.validate_packet(packet)

    def test_validate_packet_rejects_unsafe_absent_package_and_duplicate(self) -> None:
        packet = self.build()
        absent = next(item for item in packet["packages"] if not item["installed"])
        absent["optional"] = False
        with self.assertRaisesRegex(review.LicenseReviewError, "absent package"):
            review.validate_packet(packet)
        packet = self.build()
        packet["packages"].append(dict(packet["packages"][-1]))
        with self.assertRaisesRegex(review.LicenseReviewError, "identity is duplicated|ordering"):
            review.validate_packet(packet)

    def test_attest_is_immutable_and_runtime_rejects_drift(self) -> None:
        packet = self.build()
        with patch.object(review.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(review.montage_release, "update_lock", return_value=nullcontext()), \
                patch.object(review, "build_packet", return_value=packet):
            self.assertEqual(review.attest(self.root), packet)
        payload = review.canonical(packet)
        immutable = self.root / review.STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        self.assertEqual(immutable.read_bytes(), payload)
        self.assertEqual((self.root / review.POINTER).read_bytes(), payload)
        changed = dict(packet)
        changed["model_lock_sha256"] = "f" * 64
        with patch.object(review.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(review, "build_packet", return_value=changed), \
                self.assertRaisesRegex(review.LicenseReviewError, "changed after review"):
            review.runtime(self.root)


if __name__ == "__main__":
    unittest.main()
