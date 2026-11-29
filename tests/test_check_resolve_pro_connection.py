from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_resolve_pro_connection as checker


class _ProjectManager:
    def GetCurrentProject(self):
        return None


class _Resolve:
    def GetProjectManager(self):
        return _ProjectManager()

    def GetProductName(self):
        return "DaVinci Resolve Studio"

    def GetVersionString(self):
        return "20.2.3.6"

    def GetVersion(self):
        return [20, 2, 3, 6, ""]


class _ScriptModule:
    def __init__(self):
        self.calls = []

    def scriptapp(self, *args):
        self.calls.append(args)
        return _Resolve()


class ResolveConnectionCheckTests(unittest.TestCase):
    def test_environment_host_is_used(self):
        module = _ScriptModule()
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": "192.168.3.188"}), \
             mock.patch.dict(sys.modules, {"DaVinciResolveScript": module}):
            result = checker.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(module.calls, [("Resolve", "192.168.3.188")])
        self.assertEqual(result["compatibility"], "supported")

    def test_mcp_config_host_is_used_when_environment_is_empty(self):
        module = _ScriptModule()
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "montage-mcp.json"
            config.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "davinci-resolve-pro": {
                                "env": {"RESOLVE_SCRIPT_HOST": "10.0.0.25"}
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": ""}), \
                 mock.patch.object(checker, "MCP_CONFIG", config), \
                 mock.patch.dict(sys.modules, {"DaVinciResolveScript": module}):
                result = checker.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(module.calls, [("Resolve", "10.0.0.25")])

    def test_missing_host_uses_local_discovery(self):
        module = _ScriptModule()
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "montage-mcp.json"
            config.write_text(
                json.dumps({"mcpServers": {"davinci-resolve-pro": {"env": {}}}}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": ""}), \
                 mock.patch.object(checker, "MCP_CONFIG", config), \
                 mock.patch.dict(sys.modules, {"DaVinciResolveScript": module}):
                result = checker.connect()
        self.assertTrue(result["ok"])
        self.assertEqual(module.calls, [("Resolve",)])


if __name__ == "__main__":
    unittest.main()
