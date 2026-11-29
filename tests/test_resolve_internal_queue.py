from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from scripts import resolve_internal_queue as queue


class InternalQueueTests(unittest.TestCase):
    def completed_session(self):
        session = queue.FileQueue.create(self.root / 'completed-session',
            allowlist={'openmontage_business': ['finish_connection', 'inspect_live']}, context=self.context)
        self.addCleanup(session.close)
        request = session.submit('openmontage_business', 'finish_connection', {})
        self.assertEqual(session.claim_next()['request_id'], request['request_id'])
        return session, request

    def test_completed_handoff_seals_new_submissions_but_preserves_current_response(self):
        session, request = self.completed_session()
        self.assertEqual(session.seal_for_completed_handoff(), request['request_id'])
        before = {p.name: p.read_bytes() for p in session.directory.iterdir()}
        with self.assertRaisesRegex(queue.QueueError, 'closing'):
            session.submit('openmontage_business', 'inspect_live', {})
        self.assertEqual(before, {p.name: p.read_bytes() for p in session.directory.iterdir()})
        session.complete(request, {'status': 'completed_task_connection_finished'})
        self.assertEqual(session.get_response(request)['status'], 'ok')

    def test_pending_request_prevents_seal_without_publishing_closing_record(self):
        session, _ = self.completed_session()
        session.submit('openmontage_business', 'inspect_live', {})
        with self.assertRaisesRegex(queue.QueueError, 'overtake'):
            session.seal_for_completed_handoff()
        self.assertIsNone(session.get_host_record('closing'))

    def test_late_producer_cannot_submit_between_idle_check_and_closing_publication(self):
        session, request = self.completed_session()
        producer = queue.FileQueue.open(session.directory); self.addCleanup(producer.close)
        in_seal, release, attempted = threading.Event(), threading.Event(), threading.Event()
        original = session._publish
        def delayed_publish(name, value):
            if name == 'host-closing.json':
                in_seal.set()
                if not release.wait(5): raise AssertionError('seal was not released')
            return original(name, value)
        def submit_late():
            attempted.set()
            return producer.submit('openmontage_business', 'inspect_live', {})
        with patch.object(session, '_publish', side_effect=delayed_publish), ThreadPoolExecutor(max_workers=2) as pool:
            sealing = pool.submit(session.seal_for_completed_handoff)
            self.assertTrue(in_seal.wait(5))
            late = pool.submit(submit_late)
            self.assertTrue(attempted.wait(5))
            self.assertFalse(late.done())
            release.set()
            self.assertEqual(sealing.result(timeout=5), request['request_id'])
            with self.assertRaisesRegex(queue.QueueError, 'closing'): late.result(timeout=5)
        self.assertEqual(len(list(session.directory.glob('request-*.json'))), 1)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="internal queue ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.context = {"project_id": "sandbox-project", "timeline_id": "duplicate-timeline"}
        self.session = queue.FileQueue.create(
            self.root / "session", allowlist={"business": {"render", "music"}},
            context=self.context, max_bytes=8192)
        self.addCleanup(self.session.close)

    def submit(self, **kwargs):
        return self.session.submit("business", "render", {"plan_sha256": "pinned"},
                                   now=100, ttl=10, **kwargs)

    def rewrite(self, filename, value):
        path = self.session.directory / filename
        path.write_text(json.dumps(value, allow_nan=False), encoding="utf-8")
        path.chmod(0o600)

    def test_new_private_session_is_pinned_and_reopened(self):
        self.assertEqual(stat.S_IMODE(self.session.directory.stat().st_mode), 0o700)
        manifest = self.session.directory / "session.json"
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
        self.assertEqual(hashlib.sha256(manifest.read_bytes()).hexdigest(), self.session.session_sha256)
        with queue.FileQueue.open(self.session.directory) as reopened:
            self.assertEqual(reopened.verify_session(self.session.session_sha256), self.session.session_sha256)
            self.assertEqual(reopened.context, self.context)
        with self.assertRaises(queue.QueueError):
            queue.FileQueue.create(self.session.directory, allowlist={"x": {"y"}}, context=self.context)

    def test_explicit_limits_allow_a_long_render_deadline(self):
        with queue.FileQueue.create(self.root / "long", allowlist={"business": {"render"}},
                                   context=self.context, max_ttl=3600) as long:
            request = long.submit("business", "render", {}, ttl=1800, now=100)
            self.assertEqual(request["expires_at"], 1900)
        for ttl in (0, -1, float("inf"), float("nan"), 10**400, True):
            with self.subTest(ttl=ttl), self.assertRaises(queue.QueueError):
                self.session.submit("business", "render", {}, ttl=ttl, now=100)

    def test_session_paths_reject_traversal_symlinks_and_weak_permissions(self):
        (self.root / "alias").symlink_to(self.session.directory, target_is_directory=True)
        for directory in (self.root / "alias", str(self.root) + "/../session", "relative"):
            with self.subTest(directory=directory), self.assertRaises(queue.QueueError):
                queue.FileQueue.open(directory)
        self.session.directory.chmod(0o755)
        with self.assertRaises(queue.QueueError):
            self.session.verify_session()
        self.session.directory.chmod(0o700)

    def test_configuration_change_or_replaced_directory_fails_closed(self):
        path = self.session.directory / "session.json"
        config = json.loads(path.read_text())
        config["context"]["timeline_id"] = "original-timeline"
        self.rewrite("session.json", config)
        with self.assertRaisesRegex(queue.QueueError, "SHA"):
            self.submit()
        config["context"] = self.context
        self.rewrite("session.json", config)
        old_path = self.root / "old-session"
        self.session.directory.rename(old_path)
        self.session.directory.mkdir(mode=0o700)
        with self.assertRaisesRegex(queue.QueueError, "directory changed"):
            self.session.verify_session()

    def test_submit_snapshots_params_and_binds_all_request_fields(self):
        params = {"nested": ["frozen"]}
        request = self.session.submit("business", "music", params, ttl=20, now=100)
        params["nested"].append("later mutation")
        self.assertEqual(request["payload"]["params"], {"nested": ["frozen"]})
        self.assertEqual(request["payload_sha256"], queue.canonical_sha256(request["payload"]))
        unsigned = {key: value for key, value in request.items() if key != "request_sha256"}
        self.assertEqual(request["request_sha256"], queue.canonical_sha256(unsigned))
        request["expires_at"] += 1
        with self.assertRaisesRegex(queue.QueueError, "SHA"):
            self.session.get_response(request, now=100)

    def test_invalid_actions_ids_and_json_are_never_published(self):
        for tool, action in (("business", "eval"), ("other", "render"), ("../business", "render")):
            with self.subTest(tool=tool, action=action), self.assertRaises(queue.QueueError):
                self.session.submit(tool, action, {}, now=100)
        for token in ("", "../escape", "A" * 32, "0" * 31):
            with self.subTest(token=token), self.assertRaises(queue.QueueError):
                self.submit(request_id=token)
        for params in ({"x": float("nan")}, {"x": float("inf")}, {1: "bad key"}, {"x": object()}, {"x": (1, 2)}):
            with self.subTest(params=params), self.assertRaises(queue.QueueError):
                self.session.submit("business", "render", params, now=100)
        with self.assertRaisesRegex(queue.QueueError, "oversized"):
            self.session.submit("business", "render", {"x": "x" * 9000}, now=100)
        self.assertEqual(list(self.session.directory.glob("request-*")), [])

    def test_duplicate_request_id_cannot_replace_an_existing_request(self):
        request = self.submit(request_id="a" * 32)
        path = self.session.directory / ("request-" + request["request_id"] + ".json")
        before = path.read_bytes()
        with self.assertRaises(queue.DuplicateRequest):
            self.submit(request_id="a" * 32)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.session.directory.glob(".tmp-*")), [])

    def test_round_trip_dispatches_only_after_exact_context_validation(self):
        request = self.submit()
        reader = Mock(return_value=self.context)
        handler = Mock(return_value={"business_status": "verified"})
        response = self.session.process_one(reader, handler, now=101)
        reader.assert_called_once_with()
        handler.assert_called_once_with("business", "render", {"plan_sha256": "pinned"})
        self.assertEqual(response["status"], "ok")
        self.assertEqual(response["result"], {"business_status": "verified"})
        for key in ("session_id", "request_id", "nonce", "request_sha256", "payload_sha256"):
            self.assertEqual(response[key], request[key])
        self.assertEqual(self.session.get_response(request, now=200), response)
        self.assertIsNone(self.session.process_one(reader, handler, now=200))

    def test_context_mismatch_and_unavailable_context_never_dispatch(self):
        for actual, status in (({**self.context, "timeline_id": "original"}, "context_mismatch"),
                               ({"project_id": "missing timeline"}, "context_unverified")):
            with self.subTest(actual=actual):
                self.submit()
                handler = Mock()
                response = self.session.process_one(lambda: actual, handler, now=101)
                self.assertEqual(response["status"], status)
                handler.assert_not_called()

    def test_context_reader_exception_never_dispatches(self):
        self.submit()
        handler = Mock()
        result = self.session.process_one(Mock(side_effect=RuntimeError("unavailable")), handler, now=101)
        self.assertEqual(result["status"], "context_unverified")
        handler.assert_not_called()

    def test_expiry_before_start_does_not_run_the_handler(self):
        request = self.submit()
        handler, reader = Mock(), Mock()
        self.assertIsNone(self.session.process_one(reader, handler, now=110))
        self.assertEqual(self.session.get_response(request, now=110)["status"], "expired")
        handler.assert_not_called()
        reader.assert_not_called()
        self.session.submit("business", "music", {}, now=110, ttl=10)
        self.assertIsNotNone(self.session.claim_next(now=111))

    def test_started_timeout_is_unknown_and_blocks_all_later_requests(self):
        request = self.submit(request_id="f" * 32)
        self.assertEqual(self.session.claim_next(now=101), request)
        self.submit(request_id="0" * 32)
        self.assertIsNone(self.session.claim_next(now=102))
        response = self.session.get_response(request, now=110)
        self.assertEqual(response["status"], "unknown")
        self.assertEqual(self.session.complete(request, {"late": "actual handler result"}, now=111), response)
        with self.assertRaises(queue.SessionBlocked):
            self.session.claim_next(now=111)
        with queue.FileQueue.open(self.session.directory) as reopened:
            with self.assertRaises(queue.SessionBlocked):
                reopened.claim_next(now=112)

    def test_handler_exception_has_unknown_outcome_and_is_not_replayed(self):
        request = self.submit()
        handler = Mock(side_effect=RuntimeError("may have partially mutated"))
        response = self.session.process_one(lambda: self.context, handler, now=101)
        self.assertEqual(response["status"], "unknown")
        self.assertEqual(self.session.get_response(request, now=102), response)
        with self.assertRaises(queue.SessionBlocked):
            self.session.process_one(lambda: self.context, handler, now=102)
        handler.assert_called_once()

    def test_deadline_is_checked_again_after_context_and_after_handler(self):
        clock = [100]
        def context_reader():
            clock[0] = 111
            return self.context
        handler = Mock()
        self.submit()
        with patch.object(queue.time, "time", side_effect=lambda: clock[0]):
            response = self.session.process_one(context_reader, handler)
        self.assertEqual(response["status"], "unknown")
        handler.assert_not_called()
        with queue.FileQueue.create(self.root / "after-handler", allowlist={"business": {"render"}},
                                    context=self.context) as other:
            other.submit("business", "render", {}, now=100, ttl=10)
            clock[0] = 100
            def late_handler(*_):
                clock[0] = 111
                return {"actual": "returned after deadline"}
            with patch.object(queue.time, "time", side_effect=lambda: clock[0]):
                response = other.process_one(lambda: self.context, late_handler)
            self.assertEqual(response["status"], "unknown")

    def test_complete_requires_a_claim_and_cannot_overwrite_known_completion(self):
        request = self.submit()
        with self.assertRaisesRegex(queue.QueueError, "not started"):
            self.session.complete(request, {}, now=101)
        self.session.claim_next(now=101)
        response = self.session.complete(request, {"known": True}, now=102)
        self.assertEqual(self.session.get_response(request, now=999), response)
        self.assertEqual(self.session.complete(request, {"other": True}, now=999), response)

    def test_invalid_or_oversized_result_is_unknown(self):
        for result in (float("nan"), "x" * 9000):
            with self.subTest(result_type=type(result).__name__):
                with queue.FileQueue.create(self.root / ("result-" + str(type(result).__name__)),
                                            allowlist={"business": {"render"}}, context=self.context,
                                            max_bytes=8192) as other:
                    other.submit("business", "render", {}, now=100)
                    response = other.process_one(lambda: self.context, lambda *_: result, now=101)
                    self.assertEqual(response["status"], "unknown")

    def test_request_and_response_tampering_are_rejected(self):
        request = self.submit()
        self.session.claim_next(now=101)
        response = self.session.complete(request, {}, now=102)
        filename = "response-" + request["request_id"] + ".json"
        for field in ("nonce", "session_id", "request_id", "request_sha256", "payload_sha256"):
            with self.subTest(field=field):
                self.rewrite(filename, {**response, field: "forged"})
                with self.assertRaises(queue.QueueError):
                    self.session.get_response(request, now=103)
        for change in ({"status": {}}, {"completed_at": 10**400}, {"status": "ok", "error": "forged"}):
            self.rewrite(filename, {**response, **change})
            with self.assertRaises(queue.QueueError):
                self.session.get_response(request, now=103)
        request["payload"]["context"]["timeline_id"] = "original"
        request["payload_sha256"] = queue.canonical_sha256(request["payload"])
        request["request_sha256"] = queue.canonical_sha256({k: v for k, v in request.items() if k != "request_sha256"})
        self.rewrite("request-" + request["request_id"] + ".json", request)
        with self.assertRaisesRegex(queue.QueueError, "context"):
            self.session.claim_next(now=103)

    def test_input_files_reject_symlinks_fifo_oversize_and_duplicate_json_keys(self):
        name = "request-" + "b" * 32 + ".json"
        path = self.session.directory / name
        outside = self.root / "outside.json"
        outside.write_text("untouched")
        path.symlink_to(outside)
        with self.assertRaises(queue.QueueError):
            self.session.claim_next(now=100)
        self.assertEqual(outside.read_text(), "untouched")
        path.unlink()
        os.mkfifo(path, 0o600)
        with self.assertRaises(queue.QueueError):
            self.session.claim_next(now=100)
        path.unlink()
        for text in ('{"nonce":1,"nonce":2}', '{"value":NaN}', '{"value":1e999}', " " * 9000):
            path.write_text(text)
            path.chmod(0o600)
            with self.subTest(text=text[:30]), self.assertRaises(queue.QueueError):
                self.session.claim_next(now=100)

    def test_weak_file_mode_and_denied_reads_or_publication_fail_closed(self):
        request = self.submit()
        path = self.session.directory / ("request-" + request["request_id"] + ".json")
        path.chmod(0o640)
        with self.assertRaisesRegex(queue.QueueError, "unsafe"):
            self.session.claim_next(now=101)
        path.chmod(0o600)
        original_open = queue.os.open
        def denied_request(name, *args, **kwargs):
            if isinstance(name, str) and name.startswith("request-"):
                raise PermissionError("sandbox denies request access")
            return original_open(name, *args, **kwargs)
        with patch.object(queue.os, "open", side_effect=denied_request):
            with self.assertRaisesRegex(queue.QueueError, "unsafe"):
                self.session.claim_next(now=101)
        def denied_publication(name, *args, **kwargs):
            if isinstance(name, str) and name.startswith(".tmp-"):
                raise PermissionError("sandbox denies queue publication")
            return original_open(name, *args, **kwargs)
        with patch.object(queue.os, "open", side_effect=denied_publication):
            with self.assertRaisesRegex(queue.QueueError, "publication failed"):
                self.session.claim_next(now=101)
        self.assertEqual(list(self.session.directory.glob("started-*")), [])
        self.assertEqual(list(self.session.directory.glob("response-*")), [])
        self.assertEqual(list(self.session.directory.glob(".tmp-*")), [])

    def test_two_host_consumers_must_compete_for_exclusive_startup_record(self):
        barrier = threading.Barrier(2)
        def start_host(index):
            with queue.FileQueue.open(self.session.directory) as other:
                barrier.wait(timeout=5)
                try:
                    other.publish_host_record("started", {"candidate_host": index})
                    return "started"
                except queue.DuplicateRequest:
                    return "refused"
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(start_host, (1, 2)))
        self.assertCountEqual(results, ["started", "refused"])
        self.assertIn(self.session.get_host_record("started")["details"]["candidate_host"], (1, 2))
        self.assertEqual(list(self.session.directory.glob(".tmp-*")), [])

    def test_future_requests_and_noncanonical_filenames_are_rejected(self):
        self.submit()
        with self.assertRaisesRegex(queue.QueueError, "future"):
            self.session.claim_next(now=99)
        (self.session.directory / "request-evil.json").write_text("{}")
        with self.assertRaisesRegex(queue.QueueError, "filename"):
            self.session.claim_next(now=100)

    def test_host_evidence_uses_fixed_names_and_session_binding(self):
        started = self.session.publish_host_record("started", {"capability": "read-only"})
        self.assertEqual(self.session.get_host_record("started"), started)
        self.assertIsNone(self.session.get_host_record("stopped"))
        with self.assertRaises(queue.DuplicateRequest):
            self.session.publish_host_record("started", {})
        with self.assertRaises(queue.QueueError):
            self.session.publish_host_record("../escape", {})
        self.rewrite("host-started.json", {**started, "session_id": "other"})
        with self.assertRaises(queue.QueueError):
            self.session.get_host_record("started")


if __name__ == "__main__":
    unittest.main()
