"""Disk-backed client-loss contracts, not native Resolve acceptance."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import resolve_internal_connection as connection
from scripts import resolve_internal_queue as queue
from scripts import resolve_internal_transport as transport


class RecoveryNoReplayAcceptanceTests(unittest.TestCase):
    ACTIONS = ("assemble", "apply_music", "render_final")

    def snapshot(self, directory):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in directory.iterdir() if p.is_file()}

    def exercise(self, action, late_after_timeout):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "work").mkdir()
            context = {"project_id": "test-project", "timeline_id": "test-copy"}
            directory = root / "work/session"
            with queue.FileQueue.create(directory, context=context,
                    allowlist={transport.BUSINESS_TOOL: self.ACTIONS}) as client:
                client.publish_host_record("started", {"started_at": 99, "expires_at": 500})
                request = client.submit(transport.BUSINESS_TOOL, action,
                    {"plan_path": str(root / "test-plan.json"), "plan_sha256": "a" * 64},
                    now=100, ttl=10)
                claimed = client.claim_next(now=101)
                self.assertEqual(claimed, request)
                session_hash = client.session_sha256
            # Client handle is gone. The host owns its already claimed request.
            connection._new(root / "work" / transport.CONFIG_FILENAME,
                {"format": "resolve-internal-transport-1", "session_directory": str(directory),
                 "session_sha256": session_hash, "client_code_sha256": "b" * 64})
            original = self.snapshot(directory)
            with patch.object(transport, "client_code_sha256", return_value="b" * 64), \
                    patch.object(connection.time, "time", return_value=105):
                state = connection.inspect(root)
                self.assertEqual(state["state"], "outcome_unknown")
                self.assertEqual(state["unresolved_count"], 1)
                self.assertFalse(state["can_prepare"])
                self.assertEqual(self.snapshot(directory), original)
            with queue.FileQueue.open(directory) as host:
                dispatch = Mock(return_value={"native_identity": "one-original-operation"})
                self.assertIsNone(host.process_one(lambda: context, dispatch, now=105))
                dispatch.assert_not_called()
                if late_after_timeout:
                    terminal = host.get_response(request, now=110)
                    self.assertEqual(terminal["status"], "unknown")
                    self.assertEqual(host.complete(request, {"late": True}, now=111), terminal)
                    with self.assertRaises(queue.SessionBlocked):
                        host.process_one(lambda: context, dispatch, now=112)
                else:
                    terminal = host.complete(request, dispatch(), now=106)
                    self.assertEqual(terminal["status"], "ok")
                    self.assertIsNone(host.process_one(lambda: context, dispatch, now=107))
                    dispatch.assert_called_once_with()
                host.publish_host_record("stopped", {"status": "stop_button"})
            before_readback = self.snapshot(directory)
            with patch.object(transport, "client_code_sha256", return_value="b" * 64), \
                    patch.object(connection.time, "time", return_value=120):
                for _ in range(3):
                    state = connection.inspect(root)
                    self.assertEqual(state["request_count"], 1)
                    self.assertEqual(state["state"], "outcome_unknown" if late_after_timeout else "stopped")
                    self.assertEqual(state["can_prepare"], not late_after_timeout)
                self.assertEqual(self.snapshot(directory), before_readback)
            for name, digest in original.items():
                self.assertEqual(before_readback[name], digest)
            with queue.FileQueue.open(directory) as restarted:
                self.assertEqual(restarted._request(restarted._read("request-" + request["request_id"] + ".json")), request)
                self.assertEqual(restarted.get_response(request, now=120), terminal)

    def test_client_loss_then_host_completion_is_read_only_recoverable(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.exercise(action, False)

    def test_timeout_then_late_host_result_never_unlocks_replay(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.exercise(action, True)
