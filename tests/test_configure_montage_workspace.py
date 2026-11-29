from __future__ import annotations

import tempfile
import json
import os
import shlex
import subprocess
import sys
import venv
import unittest
from pathlib import Path

from scripts.configure_montage_workspace import build_documents, write_documents


class ConfigureMontageWorkspaceTests(unittest.TestCase):
    def test_generated_documents_use_only_selected_checkout_paths(self) -> None:
        workspace = Path("/tmp/MontageAgent")
        python = workspace / ".venv/bin/python"
        node = Path("/usr/local/bin/node")
        vendor = workspace / "vendor/davinci-resolve-mcp"
        mcp, settings = build_documents(
            workspace=workspace,
            python=python,
            node=node,
            resolve_mcp_root=vendor,
            resolve_script_host="127.0.0.1",
        )
        workspace = workspace.resolve()
        python = Path(os.path.abspath(python))
        vendor = vendor.resolve()
        self.assertEqual(
            set(mcp["mcpServers"]),
            {"davinci-resolve-pro", "davinci-resolve-advanced", "montage-engine"},
        )
        self.assertTrue(all(server["alwaysLoad"] is True for server in mcp["mcpServers"].values()))
        engine = mcp["mcpServers"]["montage-engine"]
        self.assertEqual(engine["command"], str(python))
        self.assertEqual(engine["env"]["MONTAGE_AGENT_WORKSPACE"], str(workspace))
        self.assertEqual(settings["permissions"]["allow"], [f"Read({workspace}/**)"])
        rendered = repr((mcp, settings))
        self.assertNotIn("/Users/" + "az", rendered)

    def test_hook_quotes_spaces_and_shell_metacharacters(self) -> None:
        workspace = Path("/tmp/Montage workspace ' quoted $name")
        python = workspace / ".venv/bin/python"
        _, settings = build_documents(workspace=workspace, python=python,
                                      node=Path("/usr/bin/node"), resolve_mcp_root=workspace / "vendor")
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertEqual(shlex.split(command), [str(python), str(workspace.resolve() / ".claude/hooks/require_local_vision.py")])

    def test_generated_python_keeps_real_venv_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="Montage space ") as tmp:
            root = Path(tmp).resolve()
            venv.EnvBuilder(with_pip=False).create(root / ".venv")
            python = root / ".venv/bin/python"
            mcp, _ = build_documents(workspace=root, python=python, node=Path(sys.executable),
                                     resolve_mcp_root=root / "vendor")
            command = mcp["mcpServers"]["montage-engine"]["command"]
            result = subprocess.run([command, "-c", "import json,sys; print(json.dumps([sys.prefix,sys.base_prefix]))"],
                                    check=True, text=True, capture_output=True)
            prefix, base = json.loads(result.stdout)
            self.assertEqual(Path(prefix), root / ".venv")
            self.assertNotEqual(prefix, base)

    def test_vendor_path_follows_active_release_after_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "old/vendor").mkdir(parents=True)
            (root / "new/vendor").mkdir(parents=True)
            (root / "vendor").symlink_to("old/vendor")
            mcp, _ = build_documents(workspace=root, python=Path(sys.executable),
                                     node=Path(sys.executable), resolve_mcp_root=root / "vendor")
            command_path = Path(mcp["mcpServers"]["davinci-resolve-pro"]["args"][0])
            self.assertEqual(command_path, root / "vendor/src/server.py")
            (root / "vendor").unlink()
            (root / "vendor").symlink_to("new/vendor")
            self.assertEqual(command_path.resolve(), root / "new/vendor/src/server.py")

    def test_local_configuration_omits_remote_resolve_host(self) -> None:
        workspace = Path("/tmp/MontageAgent")
        mcp, _ = build_documents(
            workspace=workspace,
            python=workspace / ".venv/bin/python",
            node=Path("/usr/local/bin/node"),
            resolve_mcp_root=workspace / "vendor/davinci-resolve-mcp",
        )
        env = mcp["mcpServers"]["davinci-resolve-pro"]["env"]
        self.assertNotIn("RESOLVE_SCRIPT_HOST", env)

    def test_remote_configuration_preserves_explicit_resolve_host(self) -> None:
        workspace = Path("/tmp/MontageAgent")
        mcp, _ = build_documents(
            workspace=workspace,
            python=workspace / ".venv/bin/python",
            node=Path("/usr/local/bin/node"),
            resolve_mcp_root=workspace / "vendor/davinci-resolve-mcp",
            resolve_script_host=" 192.0.2.15 ",
        )
        env = mcp["mcpServers"]["davinci-resolve-pro"]["env"]
        self.assertEqual(env["RESOLVE_SCRIPT_HOST"], "192.0.2.15")

    def test_writer_refuses_existing_config_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            first = ({"mcpServers": {}}, {"permissions": {"allow": []}})
            write_documents(workspace, *first, force=False)
            with self.assertRaises(FileExistsError):
                write_documents(workspace, *first, force=False)
            mcp_path, settings_path = write_documents(workspace, *first, force=True)
            self.assertTrue(mcp_path.is_file())
            self.assertTrue(settings_path.is_file())


if __name__ == "__main__":
    unittest.main()
