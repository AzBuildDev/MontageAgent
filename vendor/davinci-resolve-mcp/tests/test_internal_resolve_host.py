"""Offline isolation tests for the startup-only internal Resolve binding."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = """
import builtins
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import threading
import types
from unittest import mock

# Every child is sealed before importing server code: even an unexpected
# default/recovery path cannot launch an app or an external helper process.
class ForbiddenPopen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        raise AssertionError('offline test forbids subprocess.Popen')
subprocess.Popen = ForbiddenPopen
subprocess.run = mock.Mock(side_effect=AssertionError('offline test forbids subprocess.run'))
os.system = mock.Mock(side_effect=AssertionError('offline test forbids os.system'))

class Host:
    def __init__(self):
        self.live = True
        self.probes = []
    def GetVersion(self):
        self.probes.append(threading.current_thread())
        return [21, 1, 0, 14] if self.live else None
    def GetProductName(self):
        return 'Offline test Resolve'
    def GetVersionString(self):
        return '21.1.0.14'

host = Host()
sdk = types.ModuleType('DaVinciResolveScript')
sdk.scriptapp = mock.Mock(side_effect=AssertionError('unexpected external connection'))
sys.modules['DaVinciResolveScript'] = sdk

def load_internal(value=host):
    spec = importlib.util.spec_from_file_location('src.server', Path('src/server.py'))
    module = importlib.util.module_from_spec(spec)
    module._INTERNAL_RESOLVE_BOOTSTRAP = value
    sys.modules['src.server'] = module
    spec.loader.exec_module(module)
    return module
"""


class InternalResolveHostTests(unittest.TestCase):
    def run_case(self, code):
        result = subprocess.run(
            [sys.executable, "-c", BOOTSTRAP + "\n" + textwrap.dedent(code)],
            cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=40,
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-4000:])

    def test_internal_import_preserves_environment_and_never_imports_sdk(self):
        self.run_case("""
            os.environ['RESOLVE_SCRIPT_API'] = 'unchanged-api'
            os.environ['RESOLVE_SCRIPT_LIB'] = 'unchanged-library'
            original_import = builtins.__import__
            def guarded_import(name, *args, **kwargs):
                if name in {'DaVinciResolveScript', 'fusionscript'}:
                    raise AssertionError('internal import attempted external SDK')
                return original_import(name, *args, **kwargs)
            with mock.patch('builtins.__import__', side_effect=guarded_import):
                server = load_internal()
            assert host.probes == []
            assert os.environ['RESOLVE_SCRIPT_API'] == 'unchanged-api'
            assert os.environ['RESOLVE_SCRIPT_LIB'] == 'unchanged-library'
            assert server.RESOLVE_MODULES_PATH not in sys.path
            assert server.dvr_script is None
            with mock.patch.object(server, '_try_connect', side_effect=AssertionError('reconnect')), \\
                 mock.patch.object(server, '_launch_resolve', side_effect=AssertionError('launch')):
                assert server.get_resolve() is host
                assert server.resolve_control('launch')['success'] is True
            assert not sdk.scriptapp.called
        """)

    def test_stale_internal_handle_is_permanently_fail_closed(self):
        self.run_case("""
            server = load_internal()
            assert server.get_resolve() is host
            host.live = False
            with mock.patch.object(server, '_try_connect', side_effect=AssertionError('reconnect')), \\
                 mock.patch.object(server, '_launch_resolve', side_effect=AssertionError('launch')):
                assert server.get_resolve() is None
                before = len(host.probes)
                host.live = True
                server.resolve = Host()
                assert server.get_resolve() is None
                assert len(host.probes) == before
            assert not sdk.scriptapp.called
        """)

    def test_cross_thread_access_does_not_probe_native_handle(self):
        self.run_case("""
            server = load_internal()
            replies = []
            thread = threading.Thread(target=lambda: replies.append(server.get_resolve()))
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert replies == [None]
            assert host.probes == []
            assert server.get_resolve() is host
            assert host.probes == [threading.current_thread()]
        """)

    def test_internal_external_connection_helpers_are_disabled(self):
        self.run_case("""
            server = load_internal()
            with mock.patch.object(server.subprocess, 'Popen', side_effect=AssertionError('process launch')), \\
                 mock.patch.object(server.time, 'sleep', side_effect=AssertionError('retry sleep')):
                assert server._resolve_scriptapp() is None
                assert server._try_connect() is None
                assert server._launch_resolve() is False
            assert host.probes == []
            assert not sdk.scriptapp.called
        """)

    def test_invalid_startup_binding_is_rejected_without_external_fallback(self):
        self.run_case("""
            try:
                load_internal(None)
            except ValueError as error:
                assert 'existing native Resolve object' in str(error)
            else:
                raise AssertionError('invalid host accepted')
            assert not sdk.scriptapp.called
        """)

    def test_default_external_connection_and_stale_recovery_are_preserved(self):
        self.run_case("""
            os.environ['DAVINCI_RESOLVE_INTERNAL_HOST'] = '1'
            import src.server as server
            assert server._INTERNAL_RESOLVE_ENABLED is False
            assert server.dvr_script is sdk
            assert os.environ['RESOLVE_SCRIPT_API'] == server.RESOLVE_API_PATH
            assert os.environ['RESOLVE_SCRIPT_LIB'] == server.RESOLVE_LIB_PATH
            # Fail the test before any real app launch, even if a regression
            # breaks the mocked connection below.
            server._launch_resolve = mock.Mock(side_effect=AssertionError('unmocked launch'))
            sdk.scriptapp.side_effect = None
            sdk.scriptapp.return_value = host
            server.resolve = None
            assert server.get_resolve() is host
            assert sdk.scriptapp.call_count == 1
            assert server.get_resolve() is host
            assert sdk.scriptapp.call_count == 1
            host.live = False
            replacement = Host()
            sdk.scriptapp.return_value = replacement
            assert server.get_resolve() is replacement
            assert sdk.scriptapp.call_count == 2
            server.resolve = None
            sdk.scriptapp.return_value = None
            with mock.patch.object(server, '_launch_resolve', return_value=False) as launch:
                assert server.get_resolve() is None
                launch.assert_called_once_with()
        """)


if __name__ == "__main__":
    unittest.main()
