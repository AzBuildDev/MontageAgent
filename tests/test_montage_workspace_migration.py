from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts import montage_release as release
from scripts import montage_workspace_migration as migration
from scripts import native_video_v9_import as importer
from tests import test_montage_release as release_fixture
from tests import test_native_video_v9_import_v2_positive as retrieval_fixture


class WorkspaceMigrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = release_fixture.MontageReleaseTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.install()
        self.source = self.fixture.workspace
        self.target = self.fixture.root / "new data with spaces"
        self.data = self.fixture.user_data()
        self.data[".claude/settings.local.json"] = b'{"env":{"SECRET":"private-do-not-log"},"permissions":{"allow":["old approval"]}}'
        (self.source / ".claude/settings.local.json").write_bytes(self.data[".claude/settings.local.json"])

    def migrate(self, *, activate=False, target=None, source=None):
        return migration.migrate_workspace(self.fixture.first, source or self.source, target or self.target,
                                           Path(sys.executable), Path(sys.executable), activate_retrieval=activate)

    def archive(self, report):
        return self.target / report["migration"]["history_relative_path"]

    def assert_source(self):
        self.fixture.assert_data(self.data)
        self.assertEqual(release.status(self.source)["active_version"], "v1")

    def active_source(self):
        delivery = retrieval_fixture.NativeVideoV9ImportV2PositiveTests().make_delivery(self.fixture.root)
        with patch.object(importer, "validate_retrieval_v2_delivery_path",
                          side_effect=retrieval_fixture.NativeVideoV9ImportV2PositiveTests.stub_validator):
            importer.import_retrieval_v2_delivery(delivery, self.source / "semantic_databases",
                active_config=self.source / "semantic_databases/native-video-retrieval-v2-active.json", activate=True)
        return json.loads((self.source / "semantic_databases/native-video-retrieval-v2-active.json").read_text())

    def test_fresh_install_history_exact_private_not_activated_no_old_approvals(self):
        before = migration.inventory(self.source, migration.DATA_NAMES + migration.PRIVATE_NAMES)
        result = self.migrate()
        self.assertTrue(result["data_migrated"])
        self.assertFalse(result["preferences_changed"])
        self.assertEqual(migration.inventory(self.source, migration.DATA_NAMES + migration.PRIVATE_NAMES), before)
        archive = self.archive(result)
        for name, raw in self.data.items():
            self.assertEqual((archive / name).read_bytes(), raw)
        for folder in ("work", ".montage-agent-runs", "config", "music_library"):
            self.assertEqual(list((self.target / folder).iterdir()), [])
        marker = json.loads((self.target / release.MARKER).read_text())
        old_marker = json.loads((self.source / release.MARKER).read_text())
        self.assertNotEqual(marker["installation_id"], old_marker["installation_id"])
        mcp = json.loads((self.target / ".claude/montage-mcp.json").read_text())
        self.assertEqual(mcp["mcpServers"]["montage-engine"]["env"]["MONTAGE_AGENT_WORKSPACE"], str(self.target))
        settings = (self.target / ".claude/settings.local.json").read_text()
        self.assertIn(str(self.target), settings)
        self.assertNotIn(str(self.source), settings)
        self.assertNotIn("SECRET", settings)
        self.assertNotIn("private-do-not-log", json.dumps(result))
        self.assertNotIn("inventory", result["migration"])
        for name in ("approvals_transferred", "live_jobs_restored", "runtime_bindings_copied", "retrieval_activated"):
            self.assertFalse(result["migration"][name])
        self.assert_source()

    def test_optional_audio_runtime_record_is_archived_not_activated_or_rebased(self):
        store = self.source / "audio_separation"
        record = b'{"runtime_root":"/old/optional/environment","model_file":"955717e8-8726e21a.th"}'
        (store / "runtime-current.json").write_bytes(record)
        result = self.migrate()
        self.assertEqual((self.archive(result) / "audio_separation/runtime-current.json").read_bytes(), record)
        self.assertFalse((self.target / "audio_separation/runtime-current.json").exists())
        self.assertEqual((store / "runtime-current.json").read_bytes(), record)

    def test_retrieval_revalidated_and_new_pointer_rebuilt_not_json_string_replacement(self):
        old = self.active_source()
        with patch.object(importer, "validate_retrieval_v2_delivery_path",
                          side_effect=retrieval_fixture.NativeVideoV9ImportV2PositiveTests.stub_validator) as validator:
            result = self.migrate(activate=True)
        self.assertGreaterEqual(validator.call_count, 3)
        pointer = json.loads((self.target / "semantic_databases/native-video-retrieval-v2-active.json").read_text())
        old_db, new_db = Path(old["database_path"]), Path(pointer["database_path"])
        self.assertTrue(new_db.is_relative_to(self.target))
        self.assertTrue(new_db.is_file())
        self.assertNotIn(".montage-install-", pointer["database_path"])
        self.assertEqual(old_db.read_bytes(), new_db.read_bytes())
        self.assertEqual(new_db.stat().st_mode & 0o222, 0)
        self.assertEqual(pointer["database_sha256"], old["database_sha256"])
        self.assertTrue(pointer["recall_only"])
        self.assertFalse(pointer["editing_authorized"])
        self.assertEqual((self.archive(result) / "semantic_databases/native-video-retrieval-v2-active.json").read_bytes(),
                         (self.source / "semantic_databases/native-video-retrieval-v2-active.json").read_bytes())
        self.assertTrue(result["migration"]["retrieval_activated"])
        self.assert_source()

    def test_no_explicit_activation_keeps_pointer_only_in_history(self):
        self.active_source()
        with patch.object(importer, "import_retrieval_v2_delivery") as imported:
            result = self.migrate()
        imported.assert_not_called()
        self.assertFalse((self.target / "semantic_databases/native-video-retrieval-v2-active.json").exists())
        self.assertTrue((self.archive(result) / "semantic_databases/native-video-retrieval-v2-active.json").exists())

    def test_corrupt_index_refused_without_destination_or_source_rewrite(self):
        old = self.active_source()
        database = Path(old["database_path"])
        database.chmod(0o644)
        with database.open("ab") as stream:
            stream.write(b"corrupt")
        before = database.read_bytes()
        with patch.object(importer, "validate_retrieval_v2_delivery_path",
                          side_effect=retrieval_fixture.NativeVideoV9ImportV2PositiveTests.stub_validator):
            with self.assertRaisesRegex(ValueError, "SHA"):
                self.migrate(activate=True)
        self.assertFalse(self.target.exists())
        self.assertEqual(database.read_bytes(), before)
        self.assert_source()

    def test_wal_snapshot_refused_by_existing_importer_without_checkpoint(self):
        old = self.active_source()
        sidecar = Path(old["database_path"] + "-wal")
        sidecar.write_bytes(b"uncheckpointed")
        with self.assertRaisesRegex((RuntimeError, ValueError), "layout|files|sidecar|exactly|unsupported|WAL"):
            self.migrate(activate=True)
        self.assertFalse(self.target.exists())
        self.assertEqual(sidecar.read_bytes(), b"uncheckpointed")
        self.assert_source()

    def test_stale_active_pointer_rejected_against_bundle(self):
        self.active_source()
        pointer = self.source / "semantic_databases/native-video-retrieval-v2-active.json"
        document = json.loads(pointer.read_text())
        document["build_id"] = "changed"
        release.write_json(pointer, document)
        with patch.object(importer, "validate_retrieval_v2_delivery_path",
                          side_effect=retrieval_fixture.NativeVideoV9ImportV2PositiveTests.stub_validator):
            with self.assertRaisesRegex(ValueError, "source pointer differs"):
                self.migrate(activate=True)
        self.assertFalse(self.target.exists())

    def test_source_change_mid_copy_refused(self):
        original = migration.copy_history
        path = self.source / "work/job/assembly-plan.json"
        def changed(*args):
            original(*args)
            path.write_text("new user plan")
        with patch.object(migration, "copy_history", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "source data changed"):
                self.migrate()
        self.assertFalse(self.target.exists())
        self.assertEqual(path.read_text(), "new user plan")

    def test_changed_small_record_even_same_size_and_timestamp_refused(self):
        original = migration.shutil.copy2
        def corrupt(source, destination, **kwargs):
            result = original(source, destination, **kwargs)
            if Path(source).name == "settings.local.json":
                value = Path(destination).stat()
                raw = Path(destination).read_bytes().replace(b"SECRET", b"BROKEN")
                Path(destination).write_bytes(raw)
                os.utime(destination, ns=(value.st_atime_ns, value.st_mtime_ns))
            return result
        with patch.object(migration.shutil, "copy2", side_effect=corrupt):
            with self.assertRaisesRegex(ValueError, "changed a history"):
                self.migrate()
        self.assertFalse(self.target.exists())
        self.assert_source()

    def test_copy_failure_removes_only_owned_staging(self):
        with patch.object(migration, "copy_history", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.migrate()
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.target.parent.glob(".montage-install-*")), [])
        self.assert_source()

    def test_existing_or_overlapping_destination_never_modified(self):
        self.target.mkdir()
        (self.target / "important").write_text("keep")
        with self.assertRaises(FileExistsError):
            self.migrate()
        self.assertEqual((self.target / "important").read_text(), "keep")
        for target in (self.source, self.source / "nested", self.source.parent):
            with self.subTest(target=target), self.assertRaises((FileExistsError, ValueError)):
                self.migrate(target=target)
        self.assert_source()

    def test_workers_and_changed_managed_link_refuse_before_copy(self):
        with patch.object(release, "ensure_idle", side_effect=release.ReleaseError("worker running")):
            with self.assertRaisesRegex(ValueError, "worker running"):
                self.migrate()
        self.assertFalse(self.target.exists())
        link = self.source / "scripts"
        link.unlink()
        link.symlink_to(self.fixture.root)
        with self.assertRaisesRegex(ValueError, "code link changed"):
            self.migrate()
        self.assertFalse(self.target.exists())

    def test_dangling_destination_link_never_followed(self):
        external = self.fixture.root / "outside"
        self.target.symlink_to(external)
        with self.assertRaises(FileExistsError):
            self.migrate()
        self.assertTrue(self.target.is_symlink())
        self.assertFalse(external.exists())
        self.assert_source()

    def test_moved_root_and_top_level_redirect_not_accepted_as_source(self):
        moved = self.source.with_name("moved source")
        self.source.rename(moved)
        with self.assertRaisesRegex(ValueError, "stable path"):
            self.migrate(source=moved)
        moved.rename(self.source)
        redirected = self.source.with_name("alias")
        redirected.symlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "source must not be redirected"):
            self.migrate(source=redirected)
        self.assert_source()

    def test_nested_symlinks_retained_as_data_not_dereferenced(self):
        link = self.source / "work/job/original-media.mov"
        link.symlink_to("/absent/offline-source.mov")
        result = self.migrate()
        copied = self.archive(result) / "work/job/original-media.mov"
        self.assertTrue(copied.is_symlink())
        self.assertEqual(os.readlink(copied), os.readlink(link))
        self.assertFalse((self.target / "work/job").exists())

    def test_data_root_redirect_is_not_followed(self):
        moved = self.source / "keep-work"
        (self.source / "work").rename(moved)
        (self.source / "work").symlink_to(moved)
        with self.assertRaisesRegex(ValueError, "data root must not be redirected"):
            self.migrate()
        self.assertFalse(self.target.exists())

    def test_development_workspace_data_can_migrate_without_copying_code_or_venv(self):
        source = self.fixture.root / "checkout"
        for name in ("scripts", "work", "semantic_databases", ".venv"):
            (source / name).mkdir(parents=True)
        (source / "scripts/macos_app_bridge.py").write_text("# checkout")
        (source / ".venv/old-python").write_text("do not copy")
        (source / "work/history.json").write_text('{"completed":true}')
        result = self.migrate(source=source)
        archive = self.archive(result)
        self.assertTrue((archive / "work/history.json").is_file())
        self.assertFalse((archive / ".venv").exists())
        self.assertFalse((archive / "scripts").exists())
        self.assertEqual(list((self.target / "work").iterdir()), [])

    def test_migration_status_rejects_history_escape_or_foreign_installation(self):
        self.migrate()
        path = self.target / migration.RECEIPT
        original = json.loads(path.read_text())
        for updates in ({"history_relative_path": "migration-history/../work"},
                        {"history_relative_path": "/tmp/foreign"}, {"installation_id": "other"},
                        {"approvals_transferred": True}):
            with self.subTest(updates=updates):
                release.write_json(path, {**original, **updates})
                with self.assertRaisesRegex(ValueError, "migration receipt"):
                    release.status(self.target)

    def test_second_migration_preserves_first_history_without_reactivating_it(self):
        first = self.migrate()
        next_target = self.fixture.root / "third"
        second = self.migrate(source=self.target, target=next_target)
        archive = next_target / second["migration"]["history_relative_path"]
        inherited = archive / first["migration"]["history_relative_path"]
        self.assertEqual((inherited / "work/job/final-review-current.json").read_bytes(),
                         self.data["work/job/final-review-current.json"])
        self.assertEqual(list((next_target / "work").iterdir()), [])
        self.assertFalse(second["migration"]["approvals_transferred"])

    def test_native_copy_skips_only_verified_direct_parent_at_both_checks(self):
        parent = os.getppid()
        own = f"{parent} {self.source}/Montage Agent.app/Contents/MacOS/MontageAgent\n"
        with patch.object(release, "validate_app_parent") as validate, patch.object(release.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=own)):
            result = migration.migrate_workspace(self.fixture.first, self.source, self.target,
                Path(sys.executable), Path(sys.executable), app_pid=parent)
        self.assertEqual(validate.call_count, 2)
        validate.assert_called_with(parent)
        self.assertFalse(result["migration"]["approvals_transferred"])
        self.assert_source()

    def test_native_copy_does_not_skip_another_worker(self):
        parent = os.getppid()
        listing = f"{parent} {self.source}/Montage Agent.app/Contents/MacOS/MontageAgent\n987654 {self.source}/scripts/montage_engine_mcp.py\n"
        with patch.object(release, "validate_app_parent"), patch.object(release.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=listing)):
            with self.assertRaisesRegex(ValueError, "987654"):
                migration.migrate_workspace(self.fixture.first, self.source, self.target,
                    Path(sys.executable), Path(sys.executable), app_pid=parent)
        self.assertFalse(self.target.exists())
        self.assert_source()

    def test_arbitrary_app_pid_cannot_start_migration_or_change_source(self):
        with self.assertRaisesRegex(ValueError, "direct parent"):
            migration.migrate_workspace(self.fixture.first, self.source, self.target,
                Path(sys.executable), Path(sys.executable), app_pid=os.getppid() + 100000)
        self.assertFalse(self.target.exists())
        self.assert_source()


if __name__ == "__main__":
    unittest.main()
