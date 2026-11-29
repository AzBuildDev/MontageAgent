"""Static tests for generated Montage Agent Claude/MCP configuration."""

from __future__ import annotations

import unittest
from pathlib import Path

from scripts.configure_montage_workspace import build_documents


WORKSPACE = Path("/tmp/MontageAgent").resolve()
PYTHON = WORKSPACE / ".venv/bin/python"
NODE = Path("/usr/local/bin/node")
RESOLVE_MCP = WORKSPACE / "vendor/davinci-resolve-mcp"


class MontageMcpConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mcp, cls.settings = build_documents(
            workspace=WORKSPACE,
            python=PYTHON,
            node=NODE,
            resolve_mcp_root=RESOLVE_MCP,
            resolve_script_host="127.0.0.1",
        )

    def test_exactly_three_servers(self) -> None:
        self.assertEqual(
            set(self.mcp["mcpServers"]),
            {"davinci-resolve-pro", "davinci-resolve-advanced", "montage-engine"},
        )

    def test_engine_server_uses_generated_absolute_paths(self) -> None:
        server = self.mcp["mcpServers"]["montage-engine"]
        self.assertEqual(server["type"], "stdio")
        self.assertEqual(server["command"], str(PYTHON))
        self.assertEqual(server["args"], [str(WORKSPACE / "scripts/montage_engine_mcp.py")])
        self.assertEqual(
            server["env"],
            {
                "MONTAGE_AGENT_WORKSPACE": str(WORKSPACE),
                "MONTAGE_AGENT_RUN_ROOT": str(WORKSPACE / ".montage-agent-runs"),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )

    def test_resolve_servers_do_not_inherit_engine_environment(self) -> None:
        for name in ("davinci-resolve-pro", "davinci-resolve-advanced"):
            env = self.mcp["mcpServers"][name]["env"]
            self.assertNotIn("MONTAGE_AGENT_WORKSPACE", env)
            self.assertNotIn("MONTAGE_AGENT_RUN_ROOT", env)
            self.assertNotIn("PYTHONDONTWRITEBYTECODE", env)

    def test_settings_allow_only_workspace_read_and_local_vision_hook(self) -> None:
        allows = self.settings["permissions"]["allow"]
        self.assertEqual(allows, [f"Read({WORKSPACE}/**)"])
        self.assertFalse([item for item in allows if item.startswith("Bash(")])
        hook = self.settings["hooks"]["PreToolUse"][0]
        self.assertEqual(hook["matcher"], "Read")
        command = hook["hooks"][0]["command"]
        self.assertEqual(
            command,
            f"{PYTHON} {WORKSPACE}/.claude/hooks/require_local_vision.py",
        )

    def test_generated_config_has_no_developer_path(self) -> None:
        self.assertNotIn("/Users/" + "az", repr((self.mcp, self.settings)))


if __name__ == "__main__":
    unittest.main()
