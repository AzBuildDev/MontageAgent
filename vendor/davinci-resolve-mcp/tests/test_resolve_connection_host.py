"""Regression tests for explicit Resolve scripting-host selection."""

import os
import unittest
from unittest import mock

import src.server as server


class _LiveResolve:
    def GetVersion(self):
        return [20, 2, 3, 6]

    def GetProductName(self):
        return "DaVinci Resolve Studio"

    def GetVersionString(self):
        return "20.2.3.6"


class _ScriptModule:
    def __init__(self, handle):
        self.handle = handle
        self.calls = []

    def scriptapp(self, *args):
        self.calls.append(args)
        return self.handle


class ResolveScriptHostTest(unittest.TestCase):
    def test_explicit_host_is_passed_to_scriptapp(self):
        handle = _LiveResolve()
        module = _ScriptModule(handle)
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": "192.168.3.188"}), \
             mock.patch.object(server, "dvr_script", module), \
             mock.patch.object(server, "resolve", None):
            self.assertIs(server._try_connect(), handle)
        self.assertEqual(module.calls, [("Resolve", "192.168.3.188")])

    def test_empty_host_keeps_standard_discovery_call(self):
        handle = _LiveResolve()
        module = _ScriptModule(handle)
        with mock.patch.dict(os.environ, {"RESOLVE_SCRIPT_HOST": ""}), \
             mock.patch.object(server, "dvr_script", module), \
             mock.patch.object(server, "resolve", None):
            self.assertIs(server._try_connect(), handle)
        self.assertEqual(module.calls, [("Resolve",)])


if __name__ == "__main__":
    unittest.main()
