"""Metadata and npm preflight, independent of mocked installation fixtures."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import montage_node_runtime as runtime


class NodeRuntimeProbeTests(unittest.TestCase):
    metadata = {"version": "v22.0.0", "abi": "127", "platform": "darwin", "arch": "arm64"}

    def test_wrong_host_arch_old_version_and_non_node_rejected(self):
        for changes in ({"platform": "linux"}, {"arch": "x64"}, {"version": "v18.16.9"},
                        {"version": "v16.20.0"}, {"version": "Python 3.13.9"}, {"version": "v22.0.0-rc.1"}):
            with self.subTest(changes=changes), patch.object(runtime.subprocess, "run", return_value=
                    subprocess.CompletedProcess([], 0, stdout=json.dumps({**self.metadata, **changes}))):
                with self.assertRaisesRegex(runtime.NodeRuntimeError, "Node 18.17.*arm64"):
                    runtime.node_info(Path("/fixture/node"))

    def test_supported_versions_probe_isolated_from_node_hooks(self):
        for version in ("v18.17.0", "v20.0.0", "v25.0.0"):
            expected = {**self.metadata, "version": version}
            with self.subTest(version=version), patch.dict(os.environ, {"NODE_OPTIONS": "--require /private/hook", "NODE_PATH": "/private/modules"}), \
                    patch.object(runtime.subprocess, "run", return_value=
                        subprocess.CompletedProcess([], 0, stdout=json.dumps(expected))) as run:
                self.assertEqual(runtime.node_info(Path("/fixture/node")), expected)
                self.assertEqual(run.call_args.args[0][0], "/fixture/node")
                self.assertNotIn("NODE_OPTIONS", run.call_args.kwargs["env"])
                self.assertNotIn("NODE_PATH", run.call_args.kwargs["env"])
                self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_node_minimum_matches_vendored_engine_declaration(self):
        package = Path(__file__).resolve().parents[1] / "vendor/davinci-resolve-mcp/package.json"
        self.assertEqual(json.loads(package.read_text())["engines"]["node"], ">=18.17")

    def test_failed_or_non_node_probe_provides_selection_error(self):
        for reply, message in (
            (subprocess.CompletedProcess([], 1, stdout="", stderr="wrong binary"), "wrong binary"),
            (subprocess.CompletedProcess([], 0, stdout="", stderr=""), "select the Node executable"),
            (subprocess.CompletedProcess([], 0, stdout="[]", stderr=""), "identity is unavailable"),
        ):
            with self.subTest(message=message), patch.object(runtime.subprocess, "run", return_value=reply):
                with self.assertRaisesRegex(runtime.NodeRuntimeError, message):
                    runtime.node_info(Path("/selected/not-node"))

    def test_npm_missing_does_not_launch_subprocess(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(runtime.subprocess, "run") as run:
            with self.assertRaisesRegex(runtime.NodeRuntimeError, "npm CLI path"):
                runtime.npm_info(Path("/selected/node"), Path(folder) / "missing")
            run.assert_not_called()

    def test_npm_probe_uses_selected_node_and_external_cli_without_shell(self):
        with tempfile.TemporaryDirectory(prefix="npm CLI space ") as folder:
            cli = Path(folder) / "separate npm ; no shell.js"
            cli.write_text("fixture")
            with patch.dict(os.environ, {"NODE_OPTIONS": "--require /private/hook"}), \
                    patch.object(runtime.subprocess, "run", return_value=
                        subprocess.CompletedProcess([], 0, stdout="10.9.2\n")) as run:
                self.assertEqual(runtime.npm_info(Path("/selected/node"), cli), "10.9.2")
            self.assertEqual(run.call_args.args[0], ["/selected/node", str(cli.resolve()), "--version"])
            self.assertTrue(run.call_args.kwargs["env"]["PATH"].startswith("/selected" + os.pathsep))
            self.assertNotIn("NODE_OPTIONS", run.call_args.kwargs["env"])
            self.assertNotIn("shell", run.call_args.kwargs)

    def test_npm_nonzero_or_unrecognizable_version_keeps_actionable_error(self):
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(folder) / "npm.js"; cli.write_text("fixture")
            for reply in (subprocess.CompletedProcess([], 1, stdout="", stderr="unsupported Node"),
                          subprocess.CompletedProcess([], 0, stdout="not npm", stderr="")):
                with self.subTest(reply=reply), patch.object(runtime.subprocess, "run", return_value=reply):
                    with self.assertRaisesRegex(runtime.NodeRuntimeError, "npm CLI cannot run") as error:
                        runtime.npm_info(Path("/selected/node"), cli)
                    self.assertIn(reply.stderr or reply.stdout, str(error.exception))


if __name__ == "__main__":
    unittest.main()
