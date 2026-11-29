from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import montage_python_runtime as runtime


class PythonRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="Python runtime space ")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.version = self.workspace / runtime.STORE / "versions/v1"
        support = self.version / "support"
        support.mkdir(parents=True)
        (support / "requirements-macos-app.txt").write_text("-r requirements-native-video.lock\nmcp==1.0\n")
        (support / "requirements-native-video.lock").write_text("numpy==2.0\npydantic==2.0\njsonschema==4.0\n")
        (support / "requirements-macos-beats.txt").write_text("librosa==0.11.0\n")
        self.external = self.workspace / "existing venv"
        self.make_venv(self.external)
        self.metadata = {"version": "3.13.9", "implementation": "cpython", "cache_tag": "cpython-313",
                         "platform": "darwin", "arch": "arm64", "base_executable": "/fixture/python3.13",
                         "prefix": str(self.external), "base_prefix": "/fixture"}
        self.info = patch.object(runtime, "python_info", return_value=self.metadata)
        self.info.start()
        self.addCleanup(self.info.stop)
        self.smoke = patch.object(runtime, "verify_environment")
        self.smoke.start()
        self.addCleanup(self.smoke.stop)

    @staticmethod
    def make_venv(root):
        (root / "bin").mkdir(parents=True, exist_ok=True)
        (root / "bin/python").write_text("fixture executable")
        (root / "pyvenv.cfg").write_text("home = /fixture\n")

    def reuse(self):
        return runtime.prepare(self.version, self.workspace, Path("/fixture/python"), reuse_python=self.external / "bin/python")

    def fake_install(self, command, **kwargs):
        if "venv" in command:
            self.make_venv(Path(command[-1]))
        kwargs["stdout"].write("complete fixture setup\n")
        return subprocess.CompletedProcess(command, 0)

    def test_requirements_are_fixed_normalized_and_profile_bound(self):
        self.assertNotIn("librosa", runtime.requirements(self.version, "app"))
        self.assertEqual(runtime.requirements(self.version, "beats")["librosa"], "0.11.0")
        source = self.version / "support/requirements-native-video.lock"
        source.write_text("Some_Package==1.0\nsome.package==1.0\n")
        self.assertEqual(runtime.requirements(self.version, "app")["some-package"], "1.0")
        source.write_text("some-package==1.0\nsome_package==2.0\n")
        with self.assertRaisesRegex(runtime.PythonRuntimeError, "conflicting"):
            runtime.requirements(self.version, "app")
        for content in ("--index-url https://example.invalid", "numpy @ https://example.invalid/wheel", "-r other.txt", "numpy>=2"):
            source.write_text(content)
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "fixed package"):
                runtime.requirements(self.version, "app")

    def test_environment_ignores_pip_config_and_python_injection(self):
        with patch.dict(os.environ, {"PIP_INDEX_URL": "private", "PIP_EXTRA_INDEX_URL": "other", "PIP_CONFIG_FILE": "bad",
                                    "PYTHONPATH": "bad", "PYTHONHOME": "bad", "KEEP_TEST_VALUE": "yes"}):
            clean = runtime.clean_environment()
        self.assertEqual(clean["PIP_CONFIG_FILE"], os.devnull)
        self.assertEqual(clean["KEEP_TEST_VALUE"], "yes")
        self.assertNotIn("PIP_INDEX_URL", clean)
        self.assertNotIn("PIP_EXTRA_INDEX_URL", clean)
        self.assertNotIn("PYTHONPATH", clean)
        self.assertNotIn("PYTHONHOME", clean)

    def test_reuse_is_readonly_and_does_not_install_or_copy(self):
        before = {p.relative_to(self.external): p.read_bytes() for p in self.external.rglob("*") if p.is_file()}
        with patch.object(runtime.subprocess, "run") as run:
            first = self.reuse()
            again = self.reuse()
        run.assert_not_called()
        self.assertTrue(first["reused"] and again["reused"])
        self.assertTrue(first["binding"]["external"])
        self.assertEqual(runtime.validate_binding(self.version, self.workspace), first["binding"])
        self.assertEqual(before, {p.relative_to(self.external): p.read_bytes() for p in self.external.rglob("*") if p.is_file()})

    def test_global_python_is_not_reused_as_venv(self):
        with patch.object(runtime, "python_info", return_value={**self.metadata, "prefix": "/fixture"}):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "isolated"):
                self.reuse()
        self.assertFalse((self.version / runtime.RECEIPT).exists())

    def test_binding_is_immutable_when_requested_base_changes(self):
        record = self.reuse()["binding"]
        different = {**self.metadata, "version": "3.14.0"}
        def info(executable):
            return different if executable == Path("/other/python") else self.metadata
        with patch.object(runtime, "python_info", side_effect=info):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "another Python binding"):
                runtime.prepare(self.version, self.workspace, Path("/other/python"))
        self.assertEqual(runtime.validate_binding(self.version, self.workspace), record)

    def test_changed_interpreter_and_changed_requirements_refuse_reuse(self):
        self.reuse()
        with patch.object(runtime, "python_info", return_value={**self.metadata, "version": "3.14.0"}):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "interpreter changed"):
                runtime.verify_binding(self.version, self.workspace)
        (self.version / "support/requirements-macos-app.txt").write_text("mcp==2.0\n")
        with self.assertRaisesRegex(runtime.PythonRuntimeError, "pinned requirements"):
            runtime.validate_binding(self.version, self.workspace)

    def test_wrong_and_dangling_binding_links_are_not_written_through(self):
        outside = self.workspace / "not created"
        (self.version / runtime.RECEIPT).symlink_to(outside)
        with self.assertRaisesRegex(runtime.PythonRuntimeError, "redirected"):
            self.reuse()
        self.assertFalse(outside.exists())
        (self.version / runtime.RECEIPT).unlink()
        self.reuse()
        (self.version / "python").unlink()
        (self.version / "python").symlink_to("/wrong")
        with self.assertRaisesRegex(runtime.PythonRuntimeError, "match its receipt"):
            runtime.validate_binding(self.version, self.workspace)

    def test_fresh_runtime_uses_final_unique_location_and_offline_wheels(self):
        wheels = self.workspace / "wheel directory"
        wheels.mkdir()
        with patch.object(runtime.subprocess, "run", side_effect=self.fake_install) as run:
            result = runtime.prepare(self.version, self.workspace, Path("/fixture/python"), wheels=wheels)
        calls = [call.args[0] for call in run.call_args_list]
        root = Path(result["binding"]["runtime_root"])
        self.assertEqual(calls[0][-1], str(root))
        self.assertIn("--no-index", calls[1])
        self.assertNotIn("--index-url", calls[1])
        self.assertIn("--only-binary=:all:", calls[1])
        self.assertEqual(calls[1][-3:], ["--find-links", str(wheels), "--no-index"])
        self.assertEqual(runtime.validate_binding(self.version, self.workspace), result["binding"])
        self.assertFalse(result["reused"])
        self.assertTrue((root / runtime.RECEIPT).exists())
        self.assertNotIn(".stage-", str(root))

    def test_downloads_require_explicit_flag_and_fixed_pypi(self):
        with patch.object(runtime.subprocess, "run", side_effect=self.fake_install) as run:
            runtime.prepare(self.version, self.workspace, Path("/fixture/python"), allow_downloads=True)
        self.assertEqual(run.call_args.args[0][-2:], ["--index-url", "https://pypi.org/simple"])
        self.assertNotIn("--no-index", run.call_args.args[0])

    def test_failed_install_retains_logs_but_no_completed_binding(self):
        def fail(command, **kwargs):
            if "venv" in command:
                return self.fake_install(command, **kwargs)
            kwargs["stdout"].write("full fixture pip failure\n")
            return subprocess.CompletedProcess(command, 9)
        with patch.object(runtime.subprocess, "run", side_effect=fail):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "pip install exited 9"):
                runtime.prepare(self.version, self.workspace, Path("/fixture/python"))
        self.assertIsNone(runtime.validate_binding(self.version, self.workspace))
        roots = list((self.workspace / runtime.STORE / "runtimes/python").iterdir())
        self.assertEqual(len(roots), 1)
        self.assertTrue((roots[0] / "SETUP_FAILED.json").exists())
        self.assertFalse((roots[0] / runtime.RECEIPT).exists())
        with patch.object(runtime.subprocess, "run", side_effect=self.fake_install):
            ready = runtime.prepare(self.version, self.workspace, Path("/fixture/python"))
        self.assertNotEqual(Path(ready["binding"]["runtime_root"]), roots[0])
        self.assertTrue((roots[0] / "SETUP_FAILED.json").exists())

    def test_binding_failure_preserves_verified_runtime_without_half_binding(self):
        with patch.object(runtime.subprocess, "run", side_effect=self.fake_install), \
             patch.object(runtime.os, "replace", side_effect=OSError("bind failed")):
            with self.assertRaisesRegex(OSError, "bind failed"):
                runtime.prepare(self.version, self.workspace, Path("/fixture/python"))
        self.assertIsNone(runtime.validate_binding(self.version, self.workspace))
        self.assertEqual(len(list((self.workspace / runtime.STORE / "runtimes/python").glob("*/PYTHON_RUNTIME.json"))), 1)
        self.assertEqual(list(self.version.glob(".python-binding-*")), [])

    def test_storage_redirect_and_relative_wheel_directory_refuse_before_install(self):
        with self.assertRaisesRegex(runtime.PythonRuntimeError, "local wheel"):
            runtime.prepare(self.version, self.workspace, Path("/fixture/python"), wheels=Path("relative"))
        outside = self.workspace / "outside"
        outside.mkdir()
        (self.workspace / runtime.STORE / "runtimes").symlink_to(outside)
        with self.assertRaisesRegex(runtime.PythonRuntimeError, "redirected"):
            runtime.prepare(self.version, self.workspace, Path("/fixture/python"))
        self.assertEqual(list(outside.iterdir()), [])

    def test_same_requirements_cache_checks_interpreter_before_binding(self):
        record = self.reuse()["binding"]
        second = self.version.parent / "v2"
        import shutil
        shutil.copytree(self.version / "support", second / "support")
        with patch.object(runtime, "python_info", return_value={**self.metadata, "version": "3.14.0"}):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "cached Python interpreter changed"):
                runtime.use_cached(second, self.workspace, profile="app", prior=record)
        self.assertIsNone(runtime.validate_binding(second, self.workspace))
        self.assertTrue(runtime.use_cached(second, self.workspace, profile="app", prior=record))
        self.assertEqual(runtime.validate_binding(second, self.workspace), record)


class PythonRuntimeProbeTests(unittest.TestCase):
    def test_python_probe_rejects_wrong_platform_arch_and_version(self):
        metadata = {"platform": "darwin", "arch": "arm64", "implementation": "cpython", "version": "3.13.9"}
        for changes in ({"platform": "linux"}, {"arch": "x86_64"}, {"version": "3.11.0"}, {"implementation": "pypy"}):
            reply = subprocess.CompletedProcess([], 0, stdout=json.dumps({**metadata, **changes}))
            with patch.object(runtime.subprocess, "run", return_value=reply):
                with self.assertRaisesRegex(runtime.PythonRuntimeError, "CPython 3.12"):
                    runtime.python_info(Path("/fixture/python"))

    def test_smoke_requires_exact_pins_and_pip_check(self):
        wrong = subprocess.CompletedProcess([], 0, stdout='{"mcp":"other"}')
        with patch.object(runtime.subprocess, "run", return_value=wrong):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "pinned versions"):
                runtime.verify_environment(Path("/fixture/python"), {"mcp": "1.0"})
        right = subprocess.CompletedProcess([], 0, stdout='{"mcp":"1.0"}')
        broken = subprocess.CompletedProcess([], 1, stdout="dependency conflict", stderr="")
        with patch.object(runtime.subprocess, "run", side_effect=[right, broken]):
            with self.assertRaisesRegex(runtime.PythonRuntimeError, "dependency conflict"):
                runtime.verify_environment(Path("/fixture/python"), {"mcp": "1.0"})


if __name__ == "__main__":
    unittest.main()
