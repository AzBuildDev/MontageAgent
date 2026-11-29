from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.native_video_retrieval_processor import (
    BUNDLE_LOCK_FILENAME,
    SIGLIP2_BUNDLE_PATHS,
    SIGLIP2_BUNDLE_SHA256,
    SIGLIP2_MODEL_ID,
    SIGLIP2_MODEL_REVISION,
    SIGLIP2_PROCESSOR_PATHS,
    SIGLIP2_PROCESSOR_SHA256,
    RetrievalBundleError,
    build_bundle_lock,
    build_processor_manifest,
    canonical_json_bytes,
    processor_manifest_sha256,
    validate_bundle_relative_path,
    verify_local_model_bundle,
    verify_processor_manifest,
    verify_siglip2_bundle,
    write_bundle_lock,
)


class SyntheticBundle:
    model_id = "test/synthetic-siglip2-backend"
    model_revision = "0123456789abcdef0123456789abcdef01234567"
    processor_paths = (
        "preprocessor_config.json",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer.model",
        "tokenizer_config.json",
    )

    def __init__(self, parent: str) -> None:
        self.root = Path(parent) / "bundle"
        self.root.mkdir()
        (self.root / "config.json").write_text(
            '{"model_type":"siglip2-synthetic"}\n', encoding="utf-8"
        )
        (self.root / "model.safetensors").write_bytes(b"small synthetic weights")
        for index, relative in enumerate(self.processor_paths):
            (self.root / relative).write_bytes(f"processor-{index}\n".encode())
        self.lock = write_bundle_lock(
            self.root,
            model_id=self.model_id,
            model_revision=self.model_revision,
            processor_paths=self.processor_paths,
        )


class RetrievalProcessorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.bundle = SyntheticBundle(self.temporary.name)

    def _verify_synthetic(self):
        return verify_local_model_bundle(
            self.bundle.root,
            expected_model_id=self.bundle.model_id,
            expected_model_revision=self.bundle.model_revision,
            expected_processor_sha256=str(self.bundle.lock["processor_sha256"]),
            expected_processor_paths=self.bundle.processor_paths,
            expected_file_paths=(
                "config.json",
                "model.safetensors",
                *self.bundle.processor_paths,
            ),
            expected_bundle_sha256=str(self.bundle.lock["bundle_sha256"]),
        )

    def test_kit_siglip2_identity_is_fixed_to_finalrepair_lock(self):
        self.assertEqual(SIGLIP2_MODEL_ID, "google/siglip2-base-patch16-224")
        self.assertEqual(
            SIGLIP2_MODEL_REVISION,
            "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2",
        )
        self.assertEqual(
            SIGLIP2_PROCESSOR_SHA256,
            "18c0c09c274c3424cb0a81175399c2f1294b3cae750939c8690d63fb2ba25b5b",
        )
        self.assertEqual(
            SIGLIP2_BUNDLE_SHA256,
            "843d6913a229ef8af05d8eb4215cb364b46917593427466c1f3e6fa52c3ed4ea",
        )
        self.assertEqual(
            SIGLIP2_PROCESSOR_PATHS,
            (
                "preprocessor_config.json",
                "special_tokens_map.json",
                "tokenizer.json",
                "tokenizer.model",
                "tokenizer_config.json",
            ),
        )
        self.assertEqual(
            SIGLIP2_BUNDLE_PATHS,
            (
                "config.json",
                "model.safetensors",
                *SIGLIP2_PROCESSOR_PATHS,
            ),
        )

    def test_synthetic_bundle_verifies_only_with_explicit_identity_and_file_allowlist(self):
        verified = self._verify_synthetic()
        self.assertEqual(verified.model_id, self.bundle.model_id)
        self.assertEqual(verified.model_revision, self.bundle.model_revision)
        self.assertEqual(
            tuple(entry.path for entry in verified.files),
            (
                "config.json",
                "model.safetensors",
                *self.bundle.processor_paths,
            ),
        )
        with self.assertRaisesRegex(RetrievalBundleError, "model_id"):
            verify_local_model_bundle(
                self.bundle.root,
                expected_model_id="other/model",
            )

    def test_approved_siglip2_wrapper_does_not_accept_self_signed_small_bundle(self):
        with self.assertRaisesRegex(RetrievalBundleError, "model_id"):
            verify_siglip2_bundle(self.bundle.root)

    def test_processor_manifest_is_canonical_and_hash_bound(self):
        manifest = build_processor_manifest(
            self.bundle.root,
            reversed(self.bundle.processor_paths),
        )
        self.assertEqual(
            [entry["path"] for entry in manifest],
            list(self.bundle.processor_paths),
        )
        self.assertEqual(
            [set(entry) for entry in manifest],
            [{"path", "bytes", "sha256"}] * len(manifest),
        )
        expected = hashlib.sha256(canonical_json_bytes(manifest)).hexdigest()
        self.assertEqual(processor_manifest_sha256(manifest), expected)
        self.assertEqual(
            verify_processor_manifest(
                self.bundle.root,
                manifest,
                expected_paths=self.bundle.processor_paths,
                expected_sha256=expected,
            ),
            expected,
        )

    def test_cross_platform_and_noncanonical_paths_are_rejected(self):
        invalid = (
            "",
            "/absolute.json",
            "C:/absolute.json",
            "C:drive-relative.json",
            "../escape.json",
            "nested/../escape.json",
            "nested\\windows.json",
            "nested\x00nul.json",
            "./dot.json",
            "nested//double.json",
            "nested/trailing/",
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(RetrievalBundleError):
                    validate_bundle_relative_path(value)
        self.assertEqual(
            validate_bundle_relative_path("tokenizer.json"), "tokenizer.json"
        )

    def test_allowlist_rejects_missing_extra_duplicate_and_case_collision(self):
        manifest = build_processor_manifest(
            self.bundle.root, self.bundle.processor_paths
        )
        with self.assertRaisesRegex(RetrievalBundleError, "unexpected"):
            verify_processor_manifest(
                self.bundle.root,
                manifest,
                expected_paths=self.bundle.processor_paths[:-1],
            )
        with self.assertRaisesRegex(RetrievalBundleError, "missing"):
            verify_processor_manifest(
                self.bundle.root,
                manifest[:-1],
                expected_paths=self.bundle.processor_paths,
            )
        with self.assertRaisesRegex(RetrievalBundleError, "duplicate"):
            processor_manifest_sha256([manifest[0], manifest[0]])
        with self.assertRaisesRegex(RetrievalBundleError, "case-colliding"):
            build_processor_manifest(
                self.bundle.root,
                [self.bundle.processor_paths[0], "PREPROCESSOR_CONFIG.JSON"],
            )

    def test_manifest_and_bundle_reject_size_or_hash_tampering(self):
        manifest = build_processor_manifest(
            self.bundle.root, self.bundle.processor_paths
        )
        target = self.bundle.root / self.bundle.processor_paths[0]
        target.write_bytes(target.read_bytes() + b"x")
        with self.assertRaisesRegex(RetrievalBundleError, "byte length"):
            verify_processor_manifest(
                self.bundle.root,
                manifest,
                expected_paths=self.bundle.processor_paths,
            )

        target.write_bytes(b"z" * int(manifest[0]["bytes"]))
        with self.assertRaisesRegex(RetrievalBundleError, "SHA-256"):
            verify_processor_manifest(
                self.bundle.root,
                manifest,
                expected_paths=self.bundle.processor_paths,
            )

        # Restore through a fresh fixture so the bundle lock remains coherent.
        self.temporary.cleanup()
        self.temporary = tempfile.TemporaryDirectory()
        self.bundle = SyntheticBundle(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        (self.bundle.root / "unexpected.txt").write_text("extra", encoding="utf-8")
        with self.assertRaisesRegex(RetrievalBundleError, "inventory mismatch"):
            verify_local_model_bundle(self.bundle.root)

    def test_symlink_hardlink_and_junction_entries_are_rejected(self):
        target = self.bundle.root / "real.txt"
        target.write_text("real", encoding="utf-8")
        link = self.bundle.root / "linked.txt"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("symlink creation is unavailable")
        with self.assertRaisesRegex(RetrievalBundleError, "symlink"):
            build_processor_manifest(self.bundle.root, ["linked.txt"])

        hardlink = self.bundle.root / "hardlink.txt"
        os.link(target, hardlink)
        with self.assertRaisesRegex(RetrievalBundleError, "hardlink"):
            build_processor_manifest(self.bundle.root, ["hardlink.txt"])
        hardlink.unlink()

        is_junction = getattr(Path, "is_junction", None)
        if is_junction is None:
            self.skipTest("Path.is_junction is unavailable")
        with patch.object(
            Path,
            "is_junction",
            lambda path: path == self.bundle.root or is_junction(path),
        ):
            with self.assertRaisesRegex(RetrievalBundleError, "junction"):
                build_processor_manifest(self.bundle.root, ["config.json"])

    def test_pickle_weights_and_missing_safetensors_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "bundle"
            root.mkdir()
            (root / "config.json").write_text("{}", encoding="utf-8")
            (root / "tokenizer.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(RetrievalBundleError, "safetensors"):
                build_bundle_lock(
                    root,
                    model_id="test/model",
                    model_revision="1" * 40,
                    processor_paths=["tokenizer.json"],
                )
            (root / "model.safetensors").write_bytes(b"safe")
            (root / "weights.pkl").write_bytes(b"pickle")
            with self.assertRaisesRegex(RetrievalBundleError, "pickle-backed"):
                build_bundle_lock(
                    root,
                    model_id="test/model",
                    model_revision="1" * 40,
                    processor_paths=["tokenizer.json"],
                )

    def test_lock_is_canonical_no_clobber_and_duplicate_keys_are_rejected(self):
        lock_path = self.bundle.root / BUNDLE_LOCK_FILENAME
        original = lock_path.read_bytes()
        with self.assertRaisesRegex(RetrievalBundleError, "already exists"):
            write_bundle_lock(
                self.bundle.root,
                model_id=self.bundle.model_id,
                model_revision=self.bundle.model_revision,
                processor_paths=self.bundle.processor_paths,
            )
        self.assertEqual(lock_path.read_bytes(), original)

        payload = json.loads(original)
        payload["model_id"] = "changed/model"
        lock_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(RetrievalBundleError, "canonical SHA-256"):
            verify_local_model_bundle(self.bundle.root)
        lock_path.write_text(
            '{"schema_version":1,"schema_version":1}', encoding="utf-8"
        )
        with self.assertRaisesRegex(RetrievalBundleError, "duplicate JSON key"):
            verify_local_model_bundle(self.bundle.root)


if __name__ == "__main__":
    unittest.main()
