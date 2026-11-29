from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import montage_release as release
from scripts import montage_node_runtime as node_runtime
from scripts import montage_python_runtime as python_runtime


class MontageReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="Montage release space ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "data workspace"
        self.app_verifier = patch.object(release, "verify_app")
        self.app_verifier.start()
        self.addCleanup(self.app_verifier.stop)
        # Packaging/data fixtures do not pretend sys.executable is Node.
        # Actual runtime probes have separate wrong-host/version/CLI tests.
        for module, name, result in (
            (python_runtime, "python_info", {"version": "3.13.9", "implementation": "cpython",
                "cache_tag": "cpython-313", "platform": "darwin", "arch": "arm64",
                "base_executable": sys.executable, "prefix": sys.prefix, "base_prefix": sys.base_prefix}),
            (node_runtime, "node_info", {"version": "v22.0.0", "abi": "127", "platform": "darwin", "arch": "arm64"}),
            (node_runtime, "npm_info", "10.0.0"),
        ):
            probe = patch.object(module, name, return_value=result)
            probe.start()
            self.addCleanup(probe.stop)
        self.first = self.make_release("v1")

    def make_release(self, version):
        root = self.root / version
        support = root / "support"
        support.mkdir(parents=True)
        for name in release.REQUIRED:
            path = support / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# fixture\n", encoding="utf-8")
        shutil.copytree(release.ROOT / "contracts", support / "contracts")
        shutil.copytree(release.ROOT / "docs/native-video-v9-r2", support / "docs/native-video-v9-r2")
        for value in release.LINKS.values():
            path = root / value
            if path.exists():
                continue
            if path.suffix or path.name in ("AGENTS.md", "LICENSE"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture\n", encoding="utf-8")
            else:
                path.mkdir(parents=True, exist_ok=True)
        app = root / release.APP
        # .app is a directory, not an arbitrary file in an accepted release.
        if app.is_file():
            app.unlink()
        (app / "Contents/Resources/bridge/scripts").mkdir(parents=True)
        shutil.copyfile(support / "scripts/__init__.py", app / "Contents/Resources/bridge/scripts/__init__.py")
        (support / "packaging").mkdir()
        (support / "packaging/macos-runtime-files.txt").write_text("scripts/__init__.py\n", encoding="utf-8")
        license_entries = ["LICENSE", "THIRD_PARTY_NOTICES.md", "vendor/dependency/LICENSE",
                           "packaging/licenses/External-AGPL.txt",
                           "packaging/release-dependencies.json"]
        license_manifest = support / release.APP_LICENSE_MANIFEST
        license_manifest.write_text("# fixture App licenses\n" + "\n".join(license_entries) + "\n")
        bundled_licenses = app / "Contents/Resources/licenses"
        bundled_licenses.mkdir(parents=True)
        shutil.copyfile(license_manifest, bundled_licenses / "APP_LICENSE_FILES.txt")
        for name in license_entries:
            source = support / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("license fixture for " + name + "\n")
            bundled = bundled_licenses / name
            bundled.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, bundled)
        release.write_json(root / "RELEASE.json", {"format": release.FORMAT, "version": version})
        return root

    def install(self):
        return release.install(self.first, self.workspace, Path(sys.executable), Path(sys.executable))

    def user_data(self):
        names = ["config/provider.json", "work/job/assembly-plan.json", "work/job/final-review-current.json",
                 "semantic_databases/formal.sqlite", "music_library/source.wav", ".montage-agent-runs/run.json"]
        for name in names:
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("user-owned " + name).encode())
        names += [".claude/montage-mcp.json", ".claude/settings.local.json", release.MARKER]
        return {name: (self.workspace / name).read_bytes() for name in names}

    def assert_data(self, data):
        for name, value in data.items():
            self.assertEqual((self.workspace / name).read_bytes(), value)

    def test_new_install_uses_final_stable_paths_and_no_semantic_or_provider_grant(self):
        report = self.install()
        self.assertEqual(report["active_version"], "v1")
        self.assertFalse(report["preferences_changed"])
        self.assertEqual((self.workspace / "scripts").resolve(), self.workspace / release.STORE / "versions/v1/support/scripts")
        config = json.loads((self.workspace / ".claude/montage-mcp.json").read_text())
        engine = config["mcpServers"]["montage-engine"]
        self.assertEqual(engine["env"]["MONTAGE_AGENT_WORKSPACE"], str(self.workspace))
        self.assertNotIn(".montage-install-", json.dumps(config))
        settings = json.loads((self.workspace / ".claude/settings.local.json").read_text())
        self.assertNotIn("env", settings)
        self.assertFalse((self.workspace / "config/semantic-acceptance.json").exists())

    def test_update_and_rollback_preserve_all_user_data_and_old_code(self):
        self.install()
        data = self.user_data()
        second = self.make_release("v2")
        report = release.update(second, self.workspace)
        self.assertEqual(report["active_version"], "v2")
        self.assertEqual(report["available_versions"], ["v1", "v2"])
        self.assert_data(data)
        self.assertEqual(release.rollback(self.workspace, "v1")["active_version"], "v1")
        self.assert_data(data)
        self.assertEqual(release.rollback(self.workspace, "v2")["active_version"], "v2")

    def test_existing_folder_is_never_overwritten(self):
        self.workspace.mkdir()
        marker = self.workspace / "important"
        marker.write_text("keep")
        with self.assertRaises(FileExistsError):
            self.install()
        self.assertEqual(marker.read_text(), "keep")

    def test_install_failure_leaves_no_partial_workspace(self):
        with patch.object(release, "write_documents", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.install()
        self.assertFalse(self.workspace.exists())
        self.assertEqual(list(self.root.glob(".montage-install-*")), [])

    def test_incompatible_python_or_node_fails_before_directory_or_data_copy(self):
        for module, name, error in (
            (python_runtime, "python_info", python_runtime.PythonRuntimeError("CPython 3.12 arm64 required")),
            (node_runtime, "node_info", node_runtime.NodeRuntimeError("Node 18.17 arm64 required")),
        ):
            with self.subTest(runtime=name), patch.object(module, name, side_effect=error), \
                    patch.object(release, "write_documents") as write, \
                    patch.object(release.shutil, "copytree") as copy:
                with self.assertRaises(type(error)):
                    release.install(self.first, self.workspace, Path(sys.executable), Path(sys.executable),
                                    populate_data=lambda *_: self.fail("must not copy history"))
                self.assertFalse(self.workspace.exists())
                self.assertEqual(list(self.root.glob(".montage-install-*")), [])
                write.assert_not_called()
                copy.assert_not_called()

    def test_install_does_not_require_adjacent_npm_or_prepare_dependencies(self):
        with patch.object(node_runtime, "npm_info", side_effect=AssertionError("npm is selected later")), \
                patch.object(node_runtime, "prepare") as node_setup, \
                patch.object(python_runtime, "prepare") as python_setup:
            self.install()
        node_setup.assert_not_called()
        python_setup.assert_not_called()

    def test_unusable_npm_fails_before_cache_staging_and_keeps_user_data(self):
        self.install()
        data = self.user_data()
        with patch.object(node_runtime, "npm_info", side_effect=node_runtime.NodeRuntimeError("npm cannot run")), \
                patch.object(node_runtime, "run_npm") as install:
            with self.assertRaisesRegex(node_runtime.NodeRuntimeError, "npm cannot run"):
                release.setup_node(self.workspace, npm=Path(sys.executable))
        install.assert_not_called()
        self.assertFalse((self.workspace / release.STORE / "runtimes/node").exists())
        self.assertFalse((self.workspace / release.STORE / "runtime-logs").exists())
        self.assert_data(data)

    def test_update_copy_failure_keeps_active_pointer_and_data(self):
        self.install()
        data = self.user_data()
        second = self.make_release("v2")
        with patch.object(release.shutil, "copytree", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                release.update(second, self.workspace)
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")
        self.assert_data(data)
        self.assertEqual(list((self.workspace / release.STORE / "versions").glob(".stage-*")), [])

    def test_failed_atomic_activation_retains_old_pointer_and_recoverable_new_version(self):
        self.install()
        data = self.user_data()
        second = self.make_release("v2")
        with patch.object(release.os, "replace", side_effect=OSError("switch failed")):
            with self.assertRaises(OSError):
                release.update(second, self.workspace)
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")
        self.assert_data(data)
        self.assertEqual(release.rollback(self.workspace, "v2")["active_version"], "v2")

    def test_duplicate_update_refuses_replace(self):
        self.install()
        with self.assertRaises(FileExistsError):
            release.update(self.first, self.workspace)

    def test_unmanaged_and_relocated_roots_are_not_migrations(self):
        self.install()
        moved = self.root / "moved"
        self.workspace.rename(moved)
        with self.assertRaisesRegex(release.ReleaseError, "stable path"):
            release.status(moved)

    def test_tampered_code_link_is_not_overwritten(self):
        self.install()
        (self.workspace / "scripts").unlink()
        (self.workspace / "scripts").mkdir()
        with self.assertRaisesRegex(release.ReleaseError, "code link changed"):
            release.update(self.make_release("v2"), self.workspace)

    def test_escaped_active_and_rollback_paths_are_rejected(self):
        self.install()
        for value in ("../v1", "/tmp/other", "", "x/y"):
            with self.assertRaises(release.ReleaseError):
                release.rollback(self.workspace, value)
        active = self.workspace / release.STORE / "active"
        active.unlink()
        active.symlink_to(self.first)
        with self.assertRaisesRegex(release.ReleaseError, "escapes"):
            release.status(self.workspace)

    def test_missing_rollback_does_not_change_active(self):
        self.install()
        with self.assertRaises(OSError):
            release.rollback(self.workspace, "missing")
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")

    def test_incoming_changed_contract_is_refused(self):
        contract = self.first / "support/contracts/CONTRACT_SET.json"
        contract.write_text("{}")
        with self.assertRaisesRegex(release.ReleaseError, "frozen"):
            self.install()
        self.assertFalse(self.workspace.exists())

    def test_mismatched_app_backend_is_refused(self):
        (self.first / release.APP / "Contents/Resources/bridge/scripts/__init__.py").write_text("different")
        with self.assertRaisesRegex(release.ReleaseError, "runtime differs"):
            self.install()

    def test_missing_changed_or_unlisted_app_license_evidence_is_refused(self):
        licenses = self.first / release.APP / "Contents/Resources/licenses"
        project_license = licenses / "LICENSE"
        original = project_license.read_bytes()
        cases = ("missing", "changed", "unlisted")
        for case in cases:
            with self.subTest(case=case):
                if case == "missing":
                    project_license.unlink()
                elif case == "changed":
                    project_license.write_text("different")
                else:
                    (licenses / "unexpected.txt").write_text("unlisted")
                with self.assertRaisesRegex(release.ReleaseError, "license"):
                    release.validate_release(self.first)
                project_license.parent.mkdir(parents=True, exist_ok=True)
                project_license.write_bytes(original)
                (licenses / "unexpected.txt").unlink(missing_ok=True)

    def test_redirected_app_license_evidence_is_refused(self):
        bundled = self.first / release.APP / "Contents/Resources/licenses/LICENSE"
        bundled.unlink()
        bundled.symlink_to(self.root / "outside-license")
        with self.assertRaisesRegex(release.ReleaseError, "license evidence"):
            release.validate_release(self.first)

    def test_private_payload_or_redirected_support_is_refused(self):
        private = self.first / "support/.claude/settings.local.json"
        private.write_text("secret")
        with self.assertRaisesRegex(release.ReleaseError, "private config"):
            self.install()
        private.unlink()
        (self.first / "support/scripts/leak").symlink_to(self.root)
        with self.assertRaisesRegex(release.ReleaseError, "redirected"):
            self.install()

    def test_extra_database_in_release_root_is_refused(self):
        (self.first / "formal.sqlite").write_bytes(b"not a release")
        with self.assertRaisesRegex(release.ReleaseError, "only metadata"):
            self.install()

    def test_other_update_lock_refuses_switch(self):
        self.install()
        second = self.make_release("v2")
        with (self.workspace / release.STORE / "update.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(release.ReleaseError, "another release"):
                release.update(second, self.workspace)
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")

    def test_live_workspace_worker_refuses_switch_but_other_workspace_is_allowed(self):
        self.install()
        running = subprocess.CompletedProcess([], 0, stdout=f"123 {self.workspace}/scripts/macos_app_bridge.py\n")
        with patch.object(release.subprocess, "run", return_value=running):
            with self.assertRaisesRegex(release.ReleaseError, "quit this workspace"):
                release.rollback(self.workspace, "v1")
        other = subprocess.CompletedProcess([], 0, stdout="123 /other/scripts/macos_app_bridge.py\n")
        with patch.object(release.subprocess, "run", return_value=other):
            self.assertEqual(release.rollback(self.workspace, "v1")["active_version"], "v1")

    def test_dependency_changing_update_is_not_silently_activated(self):
        self.install()
        (self.workspace / "node_modules").mkdir()
        second = self.make_release("v2")
        (second / "support/vendor/davinci-resolve-mcp/package-lock.json").write_text("changed lock")
        with self.assertRaisesRegex(release.ReleaseError, "Node dependency lock differs"):
            release.update(second, self.workspace)
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")

    def test_setup_parent_must_be_direct_native_app(self):
        parent = os.getppid()
        with self.assertRaisesRegex(release.ReleaseError, "direct parent"):
            release.validate_app_parent(parent + 100000)
        with patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="/usr/bin/python3\n")):
            with self.assertRaisesRegex(release.ReleaseError, "not MontageAgent"):
                release.validate_app_parent(parent)
        with patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="/Some App.app/Contents/MacOS/MontageAgent\n")):
            release.validate_app_parent(parent)

    def test_native_setup_ignores_only_caller_not_other_apps_or_workers(self):
        parent = os.getppid()
        own = f"{parent} {self.workspace}/Montage Agent.app/Contents/MacOS/MontageAgent\n"
        with patch.object(release, "validate_app_parent"), patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=own)):
            release.ensure_idle(self.workspace, app_pid=parent)
            with self.assertRaisesRegex(release.ReleaseError, "quit this workspace"):
                release.ensure_idle(self.workspace)
        for worker in ("Montage Agent.app/Contents/MacOS/MontageAgent", "scripts/macos_app_bridge.py", "scripts/montage_engine_mcp.py", "scripts/native_video_mlx_runner.py"):
            running = subprocess.CompletedProcess([], 0, stdout=own + f"987654 {self.workspace}/{worker}\n")
            with patch.object(release, "validate_app_parent"), patch.object(release.subprocess, "run", return_value=running):
                with self.assertRaisesRegex(release.ReleaseError, "987654"):
                    release.ensure_idle(self.workspace, app_pid=parent)

    def test_native_setup_requires_exact_active_version_before_preparation(self):
        self.install()
        with patch.object(release, "ensure_idle") as idle, patch.object(python_runtime, "prepare") as prepare:
            for expected in (None, "v2"):
                with self.assertRaisesRegex(release.ReleaseError, "active release changed"):
                    release.setup_python(self.workspace, Path(sys.executable), app_pid=123, expected_version=expected)
            idle.assert_not_called(); prepare.assert_not_called()
            with self.assertRaisesRegex(release.ReleaseError, "confirmed active release"):
                release.setup_python(self.workspace, Path(sys.executable), app_pid=123, expected_version="v1", version="v2")
            prepare.assert_not_called()
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")

    def test_native_node_and_selection_use_same_guard(self):
        self.install()
        with patch.object(release, "ensure_idle") as idle, patch.object(node_runtime, "prepare", return_value={"binding": {}}):
            report = release.setup_node(self.workspace, app_pid=123, expected_version="v1")
            idle.assert_called_once_with(self.workspace, app_pid=123)
            self.assertFalse(report["preferences_changed"])
        with patch.object(release, "ensure_idle") as idle, patch.object(python_runtime, "verify_binding") as verify:
            with self.assertRaisesRegex(release.ReleaseError, "active release changed"):
                release.use_python(self.workspace, app_pid=123, expected_version="v2")
            idle.assert_not_called(); verify.assert_not_called()

    def test_runtime_caller_option_is_not_a_release_activation_flag(self):
        with patch.object(sys, "argv", ["montage_release", "rollback", "--workspace", str(self.workspace), "--version", "v1", "--app-pid", "123"]):
            with self.assertRaises(SystemExit) as result:
                release.main()
        self.assertEqual(result.exception.code, 2)

    def test_signature_failure_is_not_an_install(self):
        with patch.object(release, "verify_app", side_effect=release.ReleaseError("signature failure")):
            with self.assertRaisesRegex(release.ReleaseError, "signature failure"):
                self.install()
        self.assertFalse(self.workspace.exists())

    def prepare_fake_runtime(self, version="v1", *, downloads=False):
        metadata = {"version": "v24.test", "abi": "137", "platform": "darwin", "arch": "arm64"}
        def install(cache, node, npm, *, allow_downloads, log):
            (cache / "node_modules").mkdir()
            log.write_text("fixture npm success")
        with patch.object(node_runtime, "node_info", return_value=metadata), \
             patch.object(node_runtime, "verify_modules"), \
             patch.object(node_runtime, "run_npm", side_effect=install):
            return release.setup_node(self.workspace, version=version, npm=Path(sys.executable), allow_downloads=downloads)

    def test_explicit_node_setup_does_not_change_data_or_shared_dependencies(self):
        self.install()
        data = self.user_data()
        (self.workspace / "node_modules").mkdir()
        shared = self.workspace / "node_modules/keep.txt"
        shared.write_text("legacy runtime")
        result = self.prepare_fake_runtime()
        self.assertFalse(result["node_runtime"]["reused"])
        self.assertFalse(result["node_runtime"]["binding"]["install_scripts_requested"])
        self.assertEqual(shared.read_text(), "legacy runtime")
        self.assert_data(data)
        self.assertIsNotNone(node_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace))

    def test_same_lock_update_reuses_its_bound_runtime_without_npm(self):
        self.install()
        initial = self.prepare_fake_runtime()
        record = initial["node_runtime"]["binding"]
        second = self.make_release("v2")
        with patch.object(node_runtime, "node_info", return_value=record["node"]), \
             patch.object(node_runtime, "verify_modules"), patch.object(node_runtime, "run_npm") as npm:
            release.update(second, self.workspace)
            self.assertEqual(node_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace), record)
            self.assertEqual(release.rollback(self.workspace, "v1")["active_version"], "v1")
            npm.assert_not_called()

    def test_dependency_changing_update_can_prepare_and_rollback_separate_runtimes(self):
        self.install()
        data = self.user_data()
        first = self.prepare_fake_runtime()["node_runtime"]["binding"]
        second = self.make_release("v2")
        (second / node_runtime.PACKAGE / "package-lock.json").write_text("changed lock")
        def install(cache, node, npm, *, allow_downloads, log):
            (cache / "node_modules").mkdir()
            log.write_text("fixture success")
        with patch.object(node_runtime, "node_info", return_value=first["node"]), \
             patch.object(node_runtime, "verify_modules"), patch.object(node_runtime, "run_npm", side_effect=install):
            with self.assertRaisesRegex(release.ReleaseError, "--prepare-node"):
                release.update(second, self.workspace)
            self.assertEqual(release.status(self.workspace)["active_version"], "v1")
            updated = release.update(second, self.workspace, prepare_node=True, npm=Path(sys.executable))
            self.assertEqual(updated["active_version"], "v2")
            other = node_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace)
            self.assertNotEqual(first["key"], other["key"])
            self.assertTrue(node_runtime.cache_ready(node_runtime.cache_path(self.workspace, first), first))
            release.rollback(self.workspace, "v1")
            self.assertEqual(node_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace), first)
        self.assert_data(data)

    def test_failed_dependency_install_keeps_old_release_data_and_log(self):
        self.install()
        data = self.user_data()
        first = self.prepare_fake_runtime()["node_runtime"]["binding"]
        second = self.make_release("v2")
        (second / node_runtime.PACKAGE / "package-lock.json").write_text("changed lock")
        def fail(cache, node, npm, *, allow_downloads, log):
            log.write_text("full fixture failure")
            raise node_runtime.NodeRuntimeError("npm failure")
        with patch.object(node_runtime, "node_info", return_value=first["node"]), \
             patch.object(node_runtime, "verify_modules"), patch.object(node_runtime, "run_npm", side_effect=fail):
            with self.assertRaisesRegex(node_runtime.NodeRuntimeError, "npm failure"):
                release.update(second, self.workspace, prepare_node=True, npm=Path(sys.executable))
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")
        self.assert_data(data)
        self.assertEqual(list((self.workspace / release.STORE / "runtimes/node").glob(".node-stage-*")), [])
        self.assertTrue(any(path.read_text() == "full fixture failure" for path in (self.workspace / release.STORE / "runtime-logs").glob("*.log")))

    def test_node_abi_mismatch_is_not_silent_runtime_reuse(self):
        self.install()
        record = self.prepare_fake_runtime()["node_runtime"]["binding"]
        changed = {**record["node"], "abi": "other"}
        with patch.object(node_runtime, "node_info", return_value=changed):
            with self.assertRaisesRegex(node_runtime.NodeRuntimeError, "ABI/version"):
                release.setup_node(self.workspace, npm=Path(sys.executable))

    def test_incoming_runtime_metadata_is_not_a_clean_release(self):
        (self.first / node_runtime.RECEIPT).write_text("{}")
        with self.assertRaisesRegex(release.ReleaseError, "only metadata"):
            self.install()

    def test_wrong_runtime_link_and_changed_lock_are_rejected(self):
        self.install()
        self.prepare_fake_runtime()
        version = self.workspace / release.STORE / "versions/v1"
        (version / "node_modules").unlink()
        (version / "node_modules").symlink_to("/tmp")
        with self.assertRaisesRegex(node_runtime.NodeRuntimeError, "not bound"):
            release.rollback(self.workspace, "v1")

    def test_npm_offline_mode_skips_scripts_and_pins_selected_node(self):
        cache = self.root / "cache"
        cache.mkdir()
        npm = self.root / "npm-cli.js"
        npm.write_text("fixture")
        with patch.object(node_runtime.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            node_runtime.run_npm(cache, Path(sys.executable), npm, allow_downloads=False, log=self.root / "npm.log")
            command = run.call_args.args[0]
            self.assertEqual(command[:2], [sys.executable, str(npm.resolve())])
            self.assertIn("--offline", command)
            self.assertIn("--ignore-scripts", command)
            node_runtime.run_npm(cache, Path(sys.executable), npm, allow_downloads=True, log=self.root / "npm-online.log")
            self.assertNotIn("--offline", run.call_args.args[0])
            self.assertNotIn("--ignore-scripts", run.call_args.args[0])

    def test_no_scripts_binding_is_not_silently_promoted_by_download_permission(self):
        self.install()
        record = self.prepare_fake_runtime()["node_runtime"]["binding"]
        with patch.object(node_runtime, "node_info", return_value=record["node"]):
            with self.assertRaisesRegex(node_runtime.NodeRuntimeError, "offline no-scripts"):
                release.setup_node(self.workspace, npm=Path(sys.executable), allow_downloads=True)

    def test_partial_binding_failure_does_not_remove_cache_or_old_user_files(self):
        self.install()
        data = self.user_data()
        metadata = {"version": "test", "abi": "137", "platform": "darwin", "arch": "arm64"}
        def install(cache, node, npm, *, allow_downloads, log):
            (cache / "node_modules").mkdir()
            log.write_text("success")
        with patch.object(node_runtime, "node_info", return_value=metadata), \
             patch.object(node_runtime, "verify_modules"), patch.object(node_runtime, "run_npm", side_effect=install), \
             patch.object(node_runtime.os, "replace", side_effect=OSError("binding failed")):
            with self.assertRaisesRegex(OSError, "binding failed"):
                release.setup_node(self.workspace, npm=Path(sys.executable))
        version = self.workspace / release.STORE / "versions/v1"
        self.assertFalse((version / node_runtime.RECEIPT).exists())
        self.assertFalse((version / "node_modules").is_symlink())
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")
        self.assert_data(data)
        self.assertEqual(len(list((self.workspace / release.STORE / "runtimes/node").glob("*/NODE_RUNTIME.json"))), 1)

    def python_requirements(self, target):
        (target / "support/requirements-macos-app.txt").write_text("mcp==1.0\n")
        (target / "support/requirements-native-video.lock").write_text("numpy==2.0\n")
        (target / "support/requirements-macos-beats.txt").write_text("librosa==0.11.0\n")

    def prepare_fake_python(self):
        self.python_requirements(self.workspace / release.STORE / "versions/v1")
        external = self.root / "existing venv"
        (external / "bin").mkdir(parents=True)
        (external / "bin/python").write_text("fixture")
        (external / "pyvenv.cfg").write_text("fixture")
        metadata = {"version": "3.13.9", "implementation": "cpython", "cache_tag": "cpython-313",
                    "platform": "darwin", "arch": "arm64", "base_executable": "/fixture/python",
                    "prefix": str(external), "base_prefix": "/fixture"}
        for name, value in (("python_info", metadata), ("verify_environment", {})):
            mock = patch.object(python_runtime, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        return release.setup_python(self.workspace, Path(sys.executable), reuse_python=external / "bin/python")

    def test_python_setup_and_selection_are_separate_preserve_data_and_provider(self):
        self.install()
        original = self.user_data()
        result = self.prepare_fake_python()
        self.assertFalse(result["python_selected"])
        self.assert_data(original)
        settings_path = self.workspace / ".claude/settings.local.json"
        settings = json.loads(settings_path.read_text())
        settings["env"] = {"PRIVATE_PROVIDER_SETTING": "keep-private"}
        settings["permissions"]["deny"] = ["Delete(*)"]
        release.write_json(settings_path, settings)
        old = {p: p.read_bytes() for p in (settings_path, self.workspace / ".claude/montage-mcp.json")}
        receipt = release.use_python(self.workspace)
        selected = str(self.workspace / release.STORE / "active/python/bin/python")
        config = json.loads((self.workspace / ".claude/montage-mcp.json").read_text())
        self.assertEqual(config["mcpServers"]["montage-engine"]["command"], selected)
        self.assertEqual(config["mcpServers"]["davinci-resolve-pro"]["command"], selected)
        self.assertEqual(config["mcpServers"]["davinci-resolve-advanced"]["env"]["AAF_PROBE_PYTHON"], selected)
        updated = json.loads(settings_path.read_text())
        self.assertEqual(updated["env"], settings["env"])
        self.assertEqual(updated["permissions"], settings["permissions"])
        self.assertTrue(receipt["generated_read_hook_changed"])
        self.assertNotIn("keep-private", json.dumps(receipt))
        for backup in receipt["config_backups"]:
            path = Path(backup)
            self.assertEqual(path.read_bytes(), old[path.with_name(path.name.split(".previous-python-")[0])])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for name, raw in original.items():
            if not name.startswith(".claude/"):
                self.assertEqual((self.workspace / name).read_bytes(), raw)
        unchanged = release.use_python(self.workspace)
        self.assertFalse(unchanged["configuration_changed"])
        self.assertEqual(len(list(settings_path.parent.glob("*.previous-python-*"))), 2)

    def test_python_same_lock_update_and_rollback_reuse_without_install(self):
        self.install()
        record = self.prepare_fake_python()["python_runtime"]["binding"]
        release.use_python(self.workspace)
        original = self.user_data()
        second = self.make_release("v2")
        self.python_requirements(second)
        with patch.object(python_runtime.subprocess, "run", wraps=subprocess.run) as run:
            release.update(second, self.workspace)
            release.rollback(self.workspace, "v1")
            release.rollback(self.workspace, "v2")
        self.assertFalse(any("pip" in call.args[0] or "venv" in call.args[0] for call in run.call_args_list))
        self.assertEqual(python_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace), record)
        self.assert_data(original)

    def test_python_changed_lock_refuses_unprepared_update_and_retains_data(self):
        self.install()
        self.prepare_fake_python()
        release.use_python(self.workspace)
        original = self.user_data()
        second = self.make_release("v2")
        self.python_requirements(second)
        (second / "support/requirements-macos-app.txt").write_text("mcp==2.0\n")
        with self.assertRaisesRegex(release.ReleaseError, "--prepare-python"):
            release.update(second, self.workspace)
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")
        self.assert_data(original)
        self.assertEqual(list((self.workspace / release.STORE / "versions").glob(".stage-*")), [])

    def test_python_preparation_failure_never_activates_new_code(self):
        self.install()
        self.prepare_fake_python()
        release.use_python(self.workspace)
        original = self.user_data()
        second = self.make_release("v2")
        self.python_requirements(second)
        (second / "support/requirements-macos-app.txt").write_text("mcp==2.0\n")
        with patch.object(python_runtime, "prepare", side_effect=python_runtime.PythonRuntimeError("pip failure")):
            with self.assertRaisesRegex(python_runtime.PythonRuntimeError, "pip failure"):
                release.update(second, self.workspace, prepare_python=True, base_python=Path(sys.executable))
        self.assertEqual(release.status(self.workspace)["active_version"], "v1")
        self.assert_data(original)

    def test_python_changed_lock_owned_runtime_switch_and_old_runtime_rollback(self):
        self.install()
        first = self.prepare_fake_python()["python_runtime"]["binding"]
        release.use_python(self.workspace)
        original = self.user_data()
        second = self.make_release("v2")
        self.python_requirements(second)
        (second / "support/requirements-macos-app.txt").write_text("mcp==2.0\n")
        def install(command, **kwargs):
            if "venv" in command:
                root = Path(command[-1])
                (root / "bin").mkdir()
                (root / "bin/python").write_text("owned fixture")
                (root / "pyvenv.cfg").write_text("fixture")
            return subprocess.CompletedProcess(command, 0)
        with patch.object(python_runtime.subprocess, "run", side_effect=install), patch.object(release, "ensure_idle"):
            release.update(second, self.workspace, prepare_python=True, base_python=Path(sys.executable))
            owned = python_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace)
            self.assertFalse(owned["external"])
            self.assertNotEqual(owned["runtime_root"], first["runtime_root"])
            self.assertEqual(owned["requirements"]["mcp"], "2.0")
            release.rollback(self.workspace, "v1")
            self.assertEqual(python_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace), first)
            release.rollback(self.workspace, "v2")
            self.assertEqual(python_runtime.validate_binding(self.workspace / release.STORE / "active", self.workspace), owned)
        self.assertTrue(Path(first["runtime_root"]).is_dir())
        self.assertTrue(Path(owned["runtime_root"]).is_dir())
        self.assert_data(original)

    def test_python_selection_failure_restores_both_original_configs(self):
        self.install()
        self.prepare_fake_python()
        original = self.user_data()
        real_replace = release._replace_private_json
        calls = []
        def replace(path, raw):
            calls.append(path)
            if len(calls) == 2:
                raise OSError("settings replace failed")
            real_replace(path, raw)
        with patch.object(release, "_replace_private_json", side_effect=replace):
            with self.assertRaisesRegex(OSError, "settings replace failed"):
                release.use_python(self.workspace)
        self.assert_data(original)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(list((self.workspace / ".claude").glob("*.previous-python-*"))), 2)

    def test_python_custom_launcher_is_preserved_and_requires_explicit_configuration(self):
        self.install()
        self.prepare_fake_python()
        path = self.workspace / ".claude/montage-mcp.json"
        document = json.loads(path.read_text())
        document["mcpServers"]["davinci-resolve-pro"]["command"] = "/custom/launcher"
        release.write_json(path, document)
        original = self.user_data()
        # user_data rewrites only fixture data, not an existing MCP config.
        with self.assertRaisesRegex(release.ReleaseError, "custom launcher"):
            release.use_python(self.workspace)
        self.assert_data(original)

    def test_python_custom_hook_is_not_rewritten_or_exposed(self):
        self.install()
        self.prepare_fake_python()
        path = self.workspace / ".claude/settings.local.json"
        document = json.loads(path.read_text())
        document["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = "/custom/hook --private"
        release.write_json(path, document)
        receipt = release.use_python(self.workspace)
        self.assertFalse(receipt["generated_read_hook_changed"])
        self.assertEqual(json.loads(path.read_text())["hooks"], document["hooks"])
        self.assertNotIn("--private", json.dumps(receipt))

    def test_python_selection_requires_runtime_and_idle_workspace(self):
        self.install()
        with self.assertRaisesRegex(release.ReleaseError, "prepare and verify"):
            release.use_python(self.workspace)
        self.prepare_fake_python()
        with patch.object(release, "ensure_idle", side_effect=release.ReleaseError("quit this workspace")):
            with self.assertRaisesRegex(release.ReleaseError, "quit this workspace"):
                release.use_python(self.workspace)

    def test_incoming_python_runtime_is_not_a_clean_package(self):
        (self.first / python_runtime.RECEIPT).write_text("{}")
        with self.assertRaisesRegex(release.ReleaseError, "only metadata"):
            self.install()


if __name__ == "__main__":
    unittest.main()
