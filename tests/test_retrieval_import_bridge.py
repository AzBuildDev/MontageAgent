import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import macos_app_bridge as bridge
from scripts import native_video_v9_import as importer
from tests import test_native_video_v9_import_v2_positive as positive_fixtures


class RetrievalImportBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.root / "external-source.zip"
        self.source.write_bytes(b"selected source")
        self.pointer = self.workspace / "semantic_databases/native-video-retrieval-v2-active.json"
        self.result = {"format": "native-video-retrieval-import-result-2", "status": "accepted", "state": "ready",
            "database_path": str(self.workspace / "semantic_databases/snapshot/semantic-index.sqlite"),
            "database_sha256": "d" * 64, "base_database_sha256": "b" * 64,
            "retrieval_contract_sha256": "c" * 64, "build_id": "build", "review_mode": "fast",
            "capabilities": {"candidate_search": True, "auto_edit": False, "auto_edit_eligible": False,
                             "index_status": "index_limited", "frozen_retrieval_v1_compatible": False},
            "coverage": {"required_segment_count": 1, "completed_segment_count": 1},
            "recall_only": True, "editing_authorized": False, "activated": False, "reused_existing_database": False}
        self.inspection = {key: value for key, value in self.result.items() if key != "database_path"}
        self.inspection.update(source_path=str(self.source), database_installed=False)

    def params(self, activate=False):
        value = {"workspace_root": str(self.workspace), "source_path": str(self.source)}
        if activate:
            value.update(expected_contract_sha256="c" * 64, expected_database_sha256="d" * 64,
                         expected_active_revision=hashlib.sha256(self.pointer.read_bytes()).hexdigest() if self.pointer.exists() else "missing")
        return value

    def call(self, params, activate=False):
        return bridge._command({"command": "import_retrieval_source" if activate else "inspect_retrieval_import_source", "params": params})

    def old_pointer(self):
        self.pointer.parent.mkdir()
        data = b'{"old":"keep exact bytes"}\n'
        self.pointer.write_bytes(data)
        return data

    def test_inspection_accepts_human_selected_external_source_and_installs_nothing(self):
        with patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection) as inspect:
            result = self.call(self.params())
        inspect.assert_called_once_with(self.source)
        self.assertEqual(result["active_revision"], "missing")
        self.assertFalse(result["database_installed"])
        self.assertFalse(self.pointer.parent.exists())
        self.assertEqual(self.source.read_bytes(), b"selected source")

    def test_fresh_activation_uses_existing_importer_without_early_pointer_switch(self):
        with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
              patch.object(importer, "import_retrieval_v2_delivery", return_value=self.result) as install):
            result = self.call(self.params(True), True)
        install.assert_called_once_with(self.source, self.pointer.parent, activate=False)
        self.assertTrue(result["activated"])
        self.assertIsNone(result["backup_path"])
        self.assertEqual(json.loads(self.pointer.read_text()), importer.retrieval_v2_active_payload(self.result))
        self.assertTrue(result["recall_only"])
        self.assertFalse(result["editing_authorized"])

    def test_old_pointer_backed_up_exactly_and_old_database_not_touched(self):
        before = self.old_pointer()
        database = self.pointer.parent / "old.sqlite"
        database.write_bytes(b"old database")
        stat = database.stat()
        with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
              patch.object(importer, "import_retrieval_v2_delivery", return_value=self.result)):
            result = self.call(self.params(True), True)
        self.assertEqual(Path(result["backup_path"]).read_bytes(), before)
        self.assertEqual(database.read_bytes(), b"old database")
        self.assertEqual(database.stat().st_mtime_ns, stat.st_mtime_ns)

    def test_changed_active_pointer_refuses_before_inspection(self):
        self.old_pointer()
        params = self.params(True)
        self.pointer.write_text("new current choice")
        with patch.object(importer, "inspect_retrieval_v2_source") as inspect:
            with self.assertRaisesRegex(bridge.BlueprintError, "选择已改变"):
                self.call(params, True)
            inspect.assert_not_called()
        self.assertEqual(self.pointer.read_text(), "new current choice")

    def test_changed_source_refuses_before_install_for_either_identity(self):
        for key in ("expected_database_sha256", "expected_contract_sha256"):
            params = self.params(True)
            params[key] = "wrong"
            with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
                  patch.object(importer, "import_retrieval_v2_delivery") as install):
                with self.assertRaisesRegex(bridge.BlueprintError, "交接包.*改变"):
                    self.call(params, True)
                install.assert_not_called()
            self.assertFalse(self.pointer.exists())

    def test_source_changes_during_copy_never_activates(self):
        result = {**self.result, "database_sha256": "changed"}
        with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
              patch.object(importer, "import_retrieval_v2_delivery", return_value=result)):
            with self.assertRaisesRegex(bridge.BlueprintError, "只保留快照"):
                self.call(self.params(True), True)
        self.assertFalse(self.pointer.exists())

    def test_pointer_changes_during_install_is_not_overwritten(self):
        self.old_pointer()
        params = self.params(True)
        def install(*args, **kwargs):
            self.pointer.write_text("another user's newer selection")
            return self.result
        with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
              patch.object(importer, "import_retrieval_v2_delivery", side_effect=install)):
            with self.assertRaisesRegex(bridge.BlueprintError, "未覆盖新选择"):
                self.call(params, True)
        self.assertEqual(self.pointer.read_text(), "another user's newer selection")
        self.assertEqual(list(self.pointer.parent.glob("*backup*")), [])

    def test_failed_validation_or_install_keeps_old_pointer_without_backup(self):
        before = self.old_pointer()
        for stage in ("inspect_retrieval_v2_source", "import_retrieval_v2_delivery"):
            with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
                  patch.object(importer, "import_retrieval_v2_delivery", return_value=self.result),
                  patch.object(importer, stage, side_effect=ValueError("complete failure"))):
                with self.assertRaisesRegex(ValueError, "complete failure"):
                    self.call(self.params(True), True)
            self.assertEqual(self.pointer.read_bytes(), before)
            self.assertEqual(list(self.pointer.parent.glob("*backup*")), [])

    def test_failed_atomic_activation_preserves_old_pointer_and_recoverable_backup(self):
        before = self.old_pointer()
        with (patch.object(importer, "inspect_retrieval_v2_source", return_value=self.inspection),
              patch.object(importer, "import_retrieval_v2_delivery", return_value=self.result),
              patch.object(importer, "atomic_write_json", side_effect=OSError("disk full"))):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.call(self.params(True), True)
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(next(self.pointer.parent.glob("*backup*")).read_bytes(), before)

    def test_closed_params_and_missing_confirmation_bindings_refuse_before_io(self):
        for params, activate in (({**self.params(), "activate": True}, False), (self.params(), True),
                                 ({**self.params(True), "database_root": "/elsewhere"}, True)):
            with patch.object(importer, "inspect_retrieval_v2_source") as inspect:
                with self.assertRaisesRegex(bridge.BlueprintError, "只接受"):
                    self.call(params, activate)
                inspect.assert_not_called()

    def test_pointer_symlink_cannot_write_outside_workspace(self):
        self.pointer.parent.mkdir()
        outside = self.root / "outside.json"
        outside.write_text("keep")
        self.pointer.symlink_to(outside)
        with self.assertRaisesRegex(bridge.BlueprintError, "链接"):
            self.call(self.params())
        self.assertEqual(outside.read_text(), "keep")

    def test_new_public_inspector_reuses_zip_validator_without_installed_temp_path(self):
        fixture = positive_fixtures.NativeVideoV9ImportV2PositiveTests()
        source = fixture.make_delivery(self.root, archive=True)
        with patch.object(importer, "validate_retrieval_v2_delivery_path", side_effect=fixture.stub_validator):
            result = importer.inspect_retrieval_v2_source(source)
        self.assertNotIn("database_path", result)
        self.assertFalse(result["activated"])
        self.assertFalse(result["database_installed"])
        self.assertEqual(result["source_path"], str(source.resolve()))

    def test_public_inspection_keeps_real_synthetic_model_rejection(self):
        source = positive_fixtures.NativeVideoV9ImportV2PositiveTests().make_delivery(self.root)
        with self.assertRaises(ValueError):
            importer.inspect_retrieval_v2_source(source)
        self.assertFalse(self.pointer.exists())
