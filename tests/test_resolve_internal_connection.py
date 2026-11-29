import hashlib
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import resolve_internal_connection as connection
from scripts import resolve_internal_transport as transport
from scripts.resolve_internal_queue import FileQueue
from scripts.resolve_internal_instance import host_instance


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "work").mkdir()
        self.plan = str(self.root / "work/openmontage-app-test/assembly-plan.json")
        from scripts.openmontage_resolve import plan_sha256
        plan = {"format": "openmontage-resolve-assembly-1", "shots": []}
        self.sha = plan_sha256(plan)
        plan["plan_sha256"] = self.sha
        Path(self.plan).parent.mkdir()
        Path(self.plan).write_text(json.dumps(plan))
        self.context = {"project_id": "p", "timeline_id": "t"}
        self.code = patch.object(transport, "client_code_sha256", return_value="b" * 64)
        self.code.start()
        self.addCleanup(self.code.stop)

    def session(self, started=True, stopped=False, expiry=None):
        folder = self.root / "work/old"
        folder.mkdir()
        queue = FileQueue.create(folder / "session", context=self.context,
            allowlist={transport.BUSINESS_TOOL: sorted(transport._ACTION_KEYS)}, max_ttl=1800)
        self.addCleanup(queue.close)
        connection._new(self.root / "work" / transport.CONFIG_FILENAME,
            {"format": "resolve-internal-transport-1", "session_directory": str(queue.directory),
             "session_sha256": queue.session_sha256, "client_code_sha256": "b" * 64})
        if started:
            queue.publish_host_record("started", {"started_at": time.time() - 10,
                "expires_at": expiry or time.time() + 3600})
        if stopped:
            queue.publish_host_record("stopped", {"status": "stop_button"})
        return queue

    def request(self, q):
        return q.submit(transport.BUSINESS_TOOL, "inspect_live",
                       {"plan_path": self.plan, "plan_sha256": self.sha})

    def test_absent_is_unconfigured_not_connected(self):
        value = connection.inspect(self.root)
        self.assertEqual(value["state"], "unconfigured")
        self.assertFalse(value["can_verify"])

    def test_starting_claim_not_verified(self):
        self.session()
        value = connection.inspect(self.root)
        self.assertEqual(value["state"], "awaiting_verification")
        self.assertFalse(value["can_prepare"])
        self.assertIsNone(value["last_verified_at"])

    def test_unknown_blocks_new_session_even_after_stopped(self):
        q = self.session(stopped=True)
        request = self.request(q)
        q.claim_next()
        before = sorted(p.name for p in q.directory.iterdir())
        value = connection.inspect(self.root)
        self.assertEqual(value["state"], "outcome_unknown")
        self.assertFalse(value["can_prepare"])
        self.assertEqual(before, sorted(p.name for p in q.directory.iterdir()),
                         "status reads must not publish timeout responses")
        with self.assertRaises(ValueError):
            connection.prepare(self.root, self.plan, self.sha)
        self.assertIsNone(q._response(request))

    def test_expired_unstarted_request_is_never_replayed(self):
        q = self.session(stopped=True)
        q.submit(transport.BUSINESS_TOOL, "inspect_live",
                 {"plan_path": self.plan, "plan_sha256": self.sha}, now=time.time() - 60, ttl=1)
        value = connection.inspect(self.root)
        self.assertEqual(value["state"], "stopped")
        self.assertTrue(value["can_prepare"])
        self.assertEqual(len(list(q.directory.glob("request-*"))), 1)
        self.assertEqual(len(list(q.directory.glob("response-*"))), 0)

    def test_only_successful_inspect_proves_verification(self):
        q = self.session()
        self.request(q)
        q.process_one(lambda: self.context, lambda *_: {"status": "live_inspected",
            "current": {"id": "t"}, "final_film": False, "geometry": [], "candidates": []})
        value = connection.inspect(self.root)
        self.assertEqual(value["state"], "verified")
        self.assertIsNotNone(value["last_verified_at"])

    def test_queue_ok_with_wrong_timeline_is_not_verified(self):
        q = self.session()
        self.request(q)
        q.process_one(lambda: self.context, lambda *_: {"status": "live_inspected",
            "current": {"id": "different"}, "final_film": False, "geometry": [], "candidates": []})
        self.assertEqual(connection.inspect(self.root)["state"], "awaiting_verification")

    def test_queue_ok_with_failure_payload_is_not_verified(self):
        q = self.session()
        self.request(q)
        q.process_one(lambda: self.context, lambda *_: {"status": "live_inspected",
            "current": {"id": "t"}, "final_film": False, "geometry": [], "candidates": [],
            "error": "failed"})
        self.assertEqual(connection.inspect(self.root)["state"], "awaiting_verification")

    def test_code_change_is_visible_without_accepting_old_code(self):
        self.session(stopped=True)
        with patch.object(transport, "client_code_sha256", return_value="c" * 64):
            value = connection.inspect(self.root)
            self.assertEqual(value["state"], "code_changed")
            self.assertFalse(value["can_verify"])
            self.assertTrue(value["can_prepare"])
            with self.assertRaises(ValueError):
                transport._config(self.root)

    def test_cancel_only_unstarted_empty_session(self):
        q = self.session(started=False)
        self.assertTrue(connection.inspect(self.root)["can_cancel"])
        value = connection.cancel_prepared(self.root)
        self.assertEqual(value["state"], "cancelled")
        self.assertTrue(value["can_prepare"])
        self.assertIsNotNone(q.get_host_record("cancelled"))
        self.assertEqual(list(q.directory.glob("request-*")), [])

    def test_cannot_cancel_started_or_pending(self):
        q = self.session(started=False)
        self.request(q)
        with self.assertRaises(ValueError):
            connection.cancel_prepared(self.root)
        self.assertIsNone(q.get_host_record("cancelled"))

    def test_malformed_and_symlink_config_fail_closed(self):
        path = self.root / "work" / transport.CONFIG_FILENAME
        connection._new(path, b'{"format":1,"format":2}')
        value = connection.inspect(self.root)
        self.assertEqual(value["state"], "invalid")
        self.assertFalse(value["can_prepare"])
        path.unlink()
        other = self.root / "other"
        other.write_text("{}")
        path.symlink_to(other)
        self.assertEqual(connection.inspect(self.root)["state"], "invalid")

    def test_process_lock_prevents_replacement_even_after_expiry(self):
        self.session(expiry=time.time() - 1)
        with host_instance(self.root):
            with self.assertRaisesRegex(ValueError, "旧 MCP 已停用"):
                connection.prepare(self.root, self.plan, self.sha)
            with self.assertRaises(ValueError):
                with host_instance(self.root):
                    self.fail("second host obtained lock")
        with host_instance(self.root):
            pass






    def test_retired_prepare_preserves_existing_session_without_loading_host(self):
        q=self.session(stopped=True)
        before={p.name:p.read_bytes() for p in q.directory.iterdir()}
        with patch.object(connection,'_host',side_effect=AssertionError('old host loaded')), \
             patch.object(connection,'_runtime',side_effect=AssertionError('old runtime loaded')):
            for recover in (False,True):
                with self.assertRaisesRegex(ValueError,'旧 MCP 已停用'):
                    connection.prepare(self.root,self.plan,self.sha,recover_failed=recover)
        self.assertEqual(before,{p.name:p.read_bytes() for p in q.directory.iterdir()})

    def test_retired_menu_install_preserves_unowned_script(self):
        target=self.root/'menu'/connection.MENU_NAME;target.parent.mkdir();target.write_text('user script')
        with patch.object(connection,'_menu_path',return_value=target):
            with self.assertRaisesRegex(ValueError,'旧 MCP 已停用'):
                connection.install_menu(self.root)
        self.assertEqual(target.read_text(),'user script')

    def test_bridge_rejects_extra_fields_and_missing_workspace_before_manager(self):
        from scripts import macos_app_bridge as bridge
        with patch.object(bridge, "_safe_workspace", return_value=self.root), \
             patch.object(connection, "prepare") as prepare:
            for params in [
                {"plan_path": self.plan, "plan_sha256": self.sha},
                {"workspace_root": str(self.root), "plan_path": self.plan,
                 "plan_sha256": self.sha, "auto_retry": True},
            ]:
                with self.assertRaises(ValueError):
                    bridge._command({"command": "prepare_internal_resolve_connection", "params": params})
            prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
