from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import scripts.native_video_retrieval_v2 as retrieval_v2
import scripts.native_video_v9_import as importer
from tests.test_native_video_v9_import_v2 import NativeVideoV9ImportV2Tests


ROOT = Path(__file__).resolve().parents[1]
V2_FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "native_video_retrieval_v2" / "sqlite"


class NativeVideoV9ImportV2PositiveTests(unittest.TestCase):
    """The generic v2 envelope is exactly contract + semantic-index.sqlite."""

    def make_delivery(self, root: Path, *, archive: bool = False) -> Path:
        delivery = root / "v2-delivery"
        delivery.mkdir()
        shutil.copyfile(
            V2_FIXTURE_ROOT / "synthetic-standard.sqlite",
            delivery / "semantic-index.sqlite",
        )
        shutil.copyfile(
            V2_FIXTURE_ROOT / "synthetic-standard.contract.json",
            delivery / "RETRIEVAL_V2_CONTRACT.json",
        )
        if not archive:
            return delivery
        archive_path = root / "retrieval-v2.zip"
        with zipfile.ZipFile(archive_path, "w") as output:
            for path in sorted(delivery.iterdir()):
                output.write(path, path.name)
        return archive_path

    @staticmethod
    def stub_validator(path: Path, **kwargs: object) -> dict[str, object]:
        """Stub only importer mechanics; the real public gate is tested below."""

        if "test_only_allow_synthetic_fixture" in kwargs:
            raise AssertionError("importer must not enable the synthetic bypass")
        database = Path(str(kwargs["database_path"]))
        contract = json.loads(
            (V2_FIXTURE_ROOT / "synthetic-standard.contract.json").read_text()
        )
        database_sha = hashlib.sha256(database.read_bytes()).hexdigest()
        if database_sha != contract["database_sha256"]:
            raise retrieval_v2.RetrievalV2DeliveryError(
                "v2 external contract database SHA does not match file"
            )
        if kwargs.get("expected_database_sha256") not in {
            None,
            database_sha,
        }:
            raise retrieval_v2.RetrievalV2DeliveryError(
                "expected v2 database SHA-256 does not match"
            )
        capabilities = contract["capabilities"]
        coverage = contract["coverage"]
        return {
            "status": "accepted",
            "state": "ready",
            "format": contract["format"],
            "recall_only": True,
            "candidate_search": capabilities["candidate_search"],
            "auto_edit": capabilities["auto_edit"],
            "auto_edit_eligible": capabilities["auto_edit"],
            "editing_authorized": False,
            "frozen_retrieval_v1_compatible": False,
            "index_status": capabilities["index_status"],
            "review_mode": contract["review_mode"],
            "database_file": contract["database_file"],
            "database_path": str(database),
            "database_sha256": database_sha,
            "base_database_sha256": contract["base_database_sha256"],
            "build_id": contract["build_id"],
            "model": contract["model"],
            "coverage": coverage,
            "required_segment_count": coverage["required_segment_count"],
            "embedded_segment_count": coverage["completed_segment_count"],
            "integrity_check": "ok",
            "foreign_key_errors": 0,
        }

    def test_directory_import_is_readonly_revalidated_and_recall_only(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            delivery = self.make_delivery(root)
            source_database = delivery / "semantic-index.sqlite"
            source_before = source_database.read_bytes()
            database_root = root / "databases"
            active_config = root / "active.json"

            with patch.object(
                importer,
                "validate_retrieval_v2_delivery_path",
                side_effect=self.stub_validator,
            ) as validator:
                result = importer.import_retrieval_v2_delivery(
                    delivery,
                    database_root,
                    active_config=active_config,
                    activate=True,
                )

            installed = Path(result["database_path"])
            self.assertTrue(installed.is_file())
            self.assertEqual(installed.stat().st_mode & 0o777, 0o444)
            self.assertEqual(source_database.read_bytes(), source_before)
            self.assertTrue(result["recall_only"])
            self.assertFalse(result["editing_authorized"])
            self.assertEqual(result["review_mode"], "standard")
            self.assertEqual(result["v2"]["review_mode"], "standard")
            self.assertEqual(result["v2"]["coverage"]["required_segment_count"], 1)
            self.assertEqual(
                result["v2"]["database_sha256"],
                hashlib.sha256(installed.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                result["build_id"],
                json.loads(
                    (delivery / "RETRIEVAL_V2_CONTRACT.json").read_text()
                )["build_id"],
            )
            self.assertEqual(validator.call_count, 3)
            active = json.loads(active_config.read_text(encoding="utf-8"))
            self.assertTrue(active["recall_only"])
            self.assertFalse(active["editing_authorized"])
            self.assertEqual(active["database_sha256"], result["database_sha256"])

    def test_safe_zip_import_has_the_same_v2_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            archive = self.make_delivery(root, archive=True)
            with patch.object(
                importer,
                "validate_retrieval_v2_delivery_path",
                side_effect=self.stub_validator,
            ):
                result = importer.import_retrieval_v2_delivery(
                    archive,
                    root / "databases",
                )
            self.assertEqual(result["format"], "native-video-retrieval-import-result-2")
            self.assertTrue(result["recall_only"])
            self.assertFalse(result["editing_authorized"])
            self.assertTrue(Path(result["database_path"]).is_file())

    def test_active_config_cannot_overwrite_source_delivery_or_import(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            delivery = self.make_delivery(root)
            contract = delivery / "RETRIEVAL_V2_CONTRACT.json"
            before = contract.read_bytes()
            with patch.object(
                importer,
                "validate_retrieval_v2_delivery_path",
                side_effect=self.stub_validator,
            ):
                with self.assertRaisesRegex(ValueError, "source delivery"):
                    importer.import_retrieval_v2_delivery(
                        delivery,
                        root / "databases",
                        active_config=contract,
                        activate=True,
                    )
            self.assertEqual(contract.read_bytes(), before)
            self.assertFalse((root / "databases").exists())

    def test_directory_and_zip_envelopes_reject_any_extra_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            directory = self.make_delivery(root)
            (directory / "README.txt").write_text("not part of v2\n")
            with self.assertRaisesRegex(RuntimeError, "unsupported files"):
                importer.import_retrieval_v2_delivery(
                    directory,
                    root / "directory-databases",
                )

            zip_source_root = root / "zip-source"
            zip_source_root.mkdir()
            exact = self.make_delivery(zip_source_root)
            archive = root / "extra.zip"
            with zipfile.ZipFile(archive, "w") as output:
                for path in sorted(exact.iterdir()):
                    output.write(path, path.name)
                output.writestr("README.txt", b"not part of v2\n")
            with self.assertRaisesRegex(RuntimeError, "unsupported files"):
                importer.import_retrieval_v2_delivery(
                    archive,
                    root / "zip-databases",
                )

    def test_public_model_gate_rejects_generic_synthetic_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            delivery = self.make_delivery(root)
            with self.assertRaisesRegex(
                retrieval_v2.RetrievalV2DeliveryError,
                "approved SigLIP2 model contract",
            ):
                importer.import_retrieval_v2_delivery(
                    delivery,
                    root / "databases",
                )
            self.assertFalse((root / "databases").exists())

    def test_invalid_contract_missing_contract_altered_db_and_v1_mix_fail_before_install(self) -> None:
        cases = ("missing", "invalid", "altered", "v1-mixed")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                delivery = self.make_delivery(root)
                if case == "missing":
                    (delivery / "RETRIEVAL_V2_CONTRACT.json").unlink()
                elif case == "invalid":
                    (delivery / "RETRIEVAL_V2_CONTRACT.json").write_bytes(b"{}")
                elif case == "altered":
                    with (delivery / "semantic-index.sqlite").open("ab") as handle:
                        handle.write(b"altered")
                else:
                    (delivery / "RETRIEVAL_CONTRACT.json").write_text(
                        "v1 marker\n", encoding="utf-8"
                    )

                database_root = root / "databases"
                with patch.object(
                    importer,
                    "validate_retrieval_v2_delivery_path",
                    side_effect=self.stub_validator,
                ) as validator:
                    with self.assertRaises((RuntimeError, ValueError)):
                        importer.import_retrieval_v2_delivery(
                            delivery,
                            database_root,
                        )
                self.assertFalse(database_root.exists())
                self.assertEqual(
                    validator.call_count,
                    1 if case == "altered" else 0,
                )

    def test_zip_path_traversal_and_symlink_are_rejected_without_copy(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            traversal = root / "traversal.zip"
            with zipfile.ZipFile(traversal, "w") as output:
                output.writestr("../outside", b"escape")
            with self.assertRaisesRegex(RuntimeError, "unsafe delivery path"):
                importer.import_retrieval_v2_delivery(traversal, root / "databases")
            self.assertFalse((root / "outside").exists())
            self.assertFalse((root / "databases").exists())

            symlink_archive = root / "symlink.zip"
            info = zipfile.ZipInfo("semantic-index.sqlite")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            with zipfile.ZipFile(symlink_archive, "w") as output:
                output.writestr(info, b"../outside")
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                importer.import_retrieval_v2_delivery(
                    symlink_archive,
                    root / "symlink-databases",
                )

    def test_existing_v1_import_route_still_uses_v1_validator(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            fixture = NativeVideoV9ImportV2Tests()
            delivery = fixture.make_delivery(
                root,
                {
                    "DATABASE_DICTIONARY.md": b"v1 dictionary\n",
                    "DATABASE_SCHEMA.sql": b"v1 schema\n",
                    "RETRIEVAL_CONTRACT.json": b"v1 contract\n",
                    "RETRIEVAL_SELFTEST.json": b"v1 selftest\n",
                    "RETRIEVAL_V1_FROZEN_CONTRACT.md": b"v1 frozen\n",
                    "RETRIEVAL_V1_SCHEMA.sql": b"v1 schema\n",
                },
            )
            with patch.object(
                importer,
                "validate_retrieval_database",
                return_value={
                    "contract_version": "native-video-retrieval-contract-1",
                    "build_id": "v1-test-build",
                    "model_key": "v1-test-model",
                    "model_id": "v1-model",
                    "model_revision": "v1-revision",
                    "embedding_dim": 32,
                    "embedded_segment_count": 0,
                },
            ) as validate_database, patch.object(
                importer,
                "validate_retrieval_selftest",
                return_value={},
                ) as validate_selftest:
                result = importer.import_delivery(delivery, root / "databases")
            validate_database.assert_called_once()
            validate_selftest.assert_called_once()
            self.assertEqual(result["format"], "native-video-mac-import-result-1")


if __name__ == "__main__":
    unittest.main()
