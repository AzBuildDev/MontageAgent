from __future__ import annotations

import sys
import ast
import asyncio
import json
import threading
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts import resolve_internal_host as host
from scripts import resolve_internal_queue as protocol


class NativeRegistryContractTests(unittest.TestCase):
    def test_every_business_tool_is_a_real_native_server_entrypoint(self):
        # Check the actual registered server surface, independently of fake
        # handlers. A permissive fake must not invent a project_summary tool.
        tree = ast.parse(host.SERVER_PATH.read_text())
        functions = {node.name for node in tree.body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertLessEqual(host.NATIVE_TOOL_NAMES, functions)


@contextmanager
def isolated_src_runtime():
    """Other suite modules legitimately load src; restore their exact objects."""
    saved = {name: module for name, module in sys.modules.items()
             if name == "src" or name.startswith("src.")}
    for name in saved:
        sys.modules.pop(name, None)
    try:
        yield
    finally:
        for name in list(sys.modules):
            if name == "src" or name.startswith("src."):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


class Auto:
    def __getattr__(self, name):
        value = Auto()
        setattr(self, name, value)
        return value


class FakeTimer:
    def __init__(self, options):
        self.ID = options["ID"]
        self.active = False
        self.stops = 0

    def Start(self):
        self.active = True

    def Stop(self):
        self.stops += 1
        self.active = False


class FakeWindow:
    def __init__(self):
        self.On = Auto()
        self.hidden = False

    def Show(self):
        pass

    def Hide(self):
        self.hidden = True


class FakeUI:
    def __init__(self):
        self.timer = None

    def Label(self, options):
        return options

    def Button(self, options):
        return options

    def VGroup(self, children):
        return children

    def Timer(self, options):
        self.timer = FakeTimer(options)
        return self.timer


class FakeBmd:
    def __init__(self, *, deliver_timer=True, before_step=None):
        self.deliver_timer = deliver_timer
        self.before_step = before_step
        self.dispatcher = None

    def UIDispatcher(self, ui):
        bmd = self

        class Dispatcher:
            def __init__(self):
                self.On = Auto()
                self.window = None
                self.done = False
                self.waits = []

            def AddWindow(self, *_args):
                self.window = FakeWindow()
                return self.window

            def ExitLoop(self):
                self.done = True

            def StepLoop(self, wait=False):
                self.waits.append(wait)
                if bmd.before_step:
                    bmd.before_step(self)
                if bmd.deliver_timer and ui.timer.active and not self.done:
                    self.On.Timeout({"who": ui.timer.ID, "what": "Timeout"})
                return self.done

        self.dispatcher = Dispatcher()
        return self.dispatcher


class FakeResolve:
    def __init__(self):
        self.ui = FakeUI()
        self.context_reads = 0
        self.version_reads = 0
        self.project_id = "project-1"
        self.timeline_id = "timeline-1"
        self.fusion_reads = 0

    def Fusion(self):
        self.fusion_reads += 1
        return types.SimpleNamespace(UIManager=self.ui)

    def GetProjectManager(self):
        self.context_reads += 1
        native = self
        timeline = types.SimpleNamespace(GetUniqueId=lambda: native.timeline_id)
        project = types.SimpleNamespace(GetUniqueId=lambda: native.project_id,
                                        GetCurrentTimeline=lambda: timeline)
        return types.SimpleNamespace(GetCurrentProject=lambda: project)

    def GetVersionString(self):
        self.version_reads += 1
        return "21.1.0.14"


class FakeServer:
    def __init__(self, native):
        self.native = native
        self._INTERNAL_RESOLVE_ENABLED = True
        self._INTERNAL_RESOLVE_HOST = native

    def get_resolve(self):
        return self.native

    def resolve_control(self, action, params):
        assert (action, params) == ("get_version", {})
        return {"version_string": self.native.GetVersionString()}


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class InternalHostTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.queue = protocol.FileQueue.create(
            str(Path(self.temporary.name).resolve() / "session"),
            allowlist=host.READ_ONLY_ALLOWLIST,
            context={"project_id": "project-1", "timeline_id": "timeline-1"})
        self.addCleanup(self.queue.close)
        self.native = FakeResolve()
        self.server = FakeServer(self.native)
        self.clock = FakeClock()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(host.time, "monotonic", self.clock.monotonic).start()
        mock.patch.object(host.time, "sleep", self.clock.sleep).start()

    def controller(self, *, bmd=None, guard=lambda: None, **limits):
        return host.InternalHost(
            self.native, bmd or FakeBmd(), self.queue, self.server,
            session_sha256=self.queue.session_sha256, code_guard=guard,
            lifetime_seconds=limits.pop("lifetime_seconds", 0.1), **limits)

    def test_two_independent_requests_run_in_one_session_and_cleanup(self):
        first = self.queue.submit("resolve_control", "get_version", {})
        second = self.queue.submit("internal_host", "get_context", {})
        bmd = FakeBmd()
        controller = self.controller(bmd=bmd, max_requests=2)
        result = controller.run()
        self.assertEqual(result["status"], "request_limit_reached")
        self.assertEqual(result["processed_requests"], 2)
        self.assertEqual(self.native.version_reads, 1)
        self.assertEqual(self.native.context_reads, 3)  # two gates plus context result
        self.assertEqual(self.queue.get_response(first)["status"], "ok")
        self.assertEqual(self.queue.get_response(second)["status"], "ok")
        self.assertEqual(self.queue.get_host_record("stopped")["details"]["status"],
                         "request_limit_reached")
        self.assertFalse(self.native.ui.timer.active)
        self.assertTrue(bmd.dispatcher.window.hidden)
        self.assertTrue(all(wait is False for wait in bmd.dispatcher.waits))
        started = self.queue.get_host_record("started")["details"]
        self.assertAlmostEqual(started["expires_at"] - started["started_at"], 0.1, places=5)

    def test_empty_session_ticks_do_not_read_native_context_or_version(self):
        controller = self.controller()
        result = controller.run()
        self.assertEqual(result["status"], "lifetime_expired")
        self.assertGreater(result["ticks"], 0)
        self.assertEqual(self.native.context_reads, 0)
        self.assertEqual(self.native.version_reads, 0)

    def test_missing_timer_events_still_exit_on_deadline(self):
        result = self.controller(bmd=FakeBmd(deliver_timer=False)).run()
        self.assertEqual(result["status"], "lifetime_expired")
        self.assertEqual(result["ticks"], 0)
        self.assertLessEqual(result["elapsed_seconds"], 0.12)

    def test_changed_active_context_blocks_dispatch_and_stops(self):
        request = self.queue.submit("resolve_control", "get_version", {})
        self.native.timeline_id = "different-timeline"
        result = self.controller().run()
        self.assertEqual(result["status"], "request_context_mismatch")
        self.assertEqual(self.native.version_reads, 0)
        self.assertEqual(self.queue.get_response(request)["status"], "context_mismatch")

    def test_code_pin_failure_stops_before_claiming_a_request(self):
        request = self.queue.submit("resolve_control", "get_version", {})
        calls = []

        def guard():
            calls.append(1)
            if len(calls) >= 2:
                raise host.HostError("changed source")

        result = self.controller(guard=guard).run()
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(self.native.context_reads, 0)
        self.assertIsNone(self.queue.get_response(request))

    def test_session_tamper_stops_before_native_dispatch(self):
        request = self.queue.submit("resolve_control", "get_version", {})
        original = self.queue.verify_session
        checks = []

        def verify(*args):
            checks.append(1)
            if len(checks) > 2:
                raise protocol.QueueError("changed session")
            return original(*args)

        with mock.patch.object(self.queue, "verify_session", side_effect=verify):
            result = self.controller().run()
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(self.native.context_reads, 0)
        self.assertIsNone(self.queue.get_response(request))

    def test_second_host_cannot_claim_or_publish_false_stopped_record(self):
        self.queue.publish_host_record("started", {"owner": "first host"})
        result = self.controller().run()
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(self.native.fusion_reads, 0)
        self.assertIsNone(self.queue.get_host_record("stopped"))

    def test_unknown_dispatch_outcome_stops_and_is_not_replayed(self):
        request = self.queue.submit("resolve_control", "get_version", {})
        with mock.patch.object(self.server, "resolve_control", side_effect=RuntimeError("native error")):
            result = self.controller(max_requests=2).run()
        self.assertEqual(result["status"], "request_unknown")
        self.assertEqual(self.queue.get_response(request)["status"], "unknown")
        with self.assertRaises(protocol.SessionBlocked):
            self.queue.claim_next()

    def test_stop_button_exits_without_dispatch(self):
        def close(dispatcher):
            dispatcher.window.On.StopInternalHost.Clicked({})

        result = self.controller(bmd=FakeBmd(before_step=close)).run()
        self.assertEqual(result["status"], "stop_button")
        self.assertEqual(self.native.context_reads, 0)

    def test_other_thread_is_rejected_before_native_access(self):
        controller = self.controller()
        other = object()
        with mock.patch.object(host.threading, "current_thread", return_value=other):
            with self.assertRaises(host.HostError):
                controller._context()
        self.assertEqual(self.native.context_reads, 0)

    def test_closed_registry_refuses_params_actions_and_unknown_tools(self):
        for tool, action, params in (("resolve_control", "quit", {}),
                                     ("internal_host", "get_context", {"code": "x"}),
                                     ("GetVersionString", "get", {})):
            with self.subTest(tool=tool, action=action):
                with self.assertRaises(host.HostError):
                    host.dispatch_read_only(self.server, tool, action, params)
        self.assertEqual(self.native.version_reads, 0)

    def test_session_cannot_expand_fixed_registry(self):
        self.queue.allowlist["resolve_control"].append("quit")
        with self.assertRaises(host.HostError):
            self.controller()

    def test_invalid_lifetime_and_limits_refused(self):
        for limits in ({"lifetime_seconds": float("nan")}, {"lifetime_seconds": 4000},
                       {"max_requests": True}, {"poll_interval_ms": 0}):
            with self.subTest(limits=limits):
                with self.assertRaises(host.HostError):
                    self.controller(**limits)

    def test_source_manifest_cannot_omit_required_files(self):
        with self.assertRaises(host.HostError):
            host.verify_code_hashes({})

    def test_source_manifest_covers_business_and_client_python_sources(self):
        paths = host._source_paths()
        for name in ("openmontage_preview.py", "openmontage_audio.py",
                     "resolve_internal_transport.py", "macos_app_bridge.py"):
            self.assertIn(host.ROOT / "scripts" / name, paths)

    def test_business_queue_requires_startup_job_binding(self):
        self.queue.allowlist[host.BUSINESS_TOOL] = ["inspect_live"]
        with self.assertRaises(host.HostError):
            self.controller()

    def _business_controller(self, *, module, allowed_actions=("inspect_live",), **limits):
        # The session file must match its in-memory allowlist. Create a new real
        # queue instead of silently modifying the existing session configuration.
        self.queue.close()
        self.queue = protocol.FileQueue.create(
            str(Path(self.temporary.name).resolve() / "business-session"),
            allowlist={host.BUSINESS_TOOL: list(allowed_actions)},
            context={"project_id": "project-1", "timeline_id": "timeline-1"})
        self.addCleanup(self.queue.close)
        binding = {"workspace": str(host.ROOT), "plan_path": str(host.ROOT / "work" / "bound-plan"),
                   "plan_sha256": "a" * 64, "artifact_sha256": {}}
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(host, "verify_business_binding", return_value=(None, None, None)).start()
        mock.patch.dict(sys.modules, {"scripts.resolve_internal_transport": module}).start()
        for tool in host.NATIVE_TOOL_NAMES:
            if tool != "resolve_control":
                setattr(self.server, tool, lambda _action, _params: {"id": "timeline-1"})
        return self.controller(business_binding=binding, **limits), binding

    def test_inspect_business_uses_owner_thread_callback_and_one_context_gate(self):
        called_on = []
        module = types.ModuleType("scripts.resolve_internal_transport")
        module.validate_business_params = lambda action, params: None

        async def execute(call, workspace, action, params, *, inspector_python=None):
            called_on.append(threading.current_thread())
            self.assertIsNone(inspector_python)
            current = await call("timeline", "get_current", {})
            return {"status": "live_inspected", "current": current,
                    "candidates": [], "geometry": [], "final_film": False}

        module.execute_business_with_call = execute
        controller, binding = self._business_controller(module=module)
        request = self.queue.submit(host.BUSINESS_TOOL, "inspect_live", {
            "plan_path": binding["plan_path"], "plan_sha256": binding["plan_sha256"]})
        result = controller.run()
        self.assertEqual(result["status"], "request_limit_reached")
        self.assertEqual(self.queue.get_response(request)["result"]["status"], "live_inspected")
        self.assertEqual(called_on, [threading.current_thread()])
        self.assertEqual(self.native.context_reads, 1)
        self.assertEqual(self.native.version_reads, 0)

    def test_finish_completed_connection_stops_owner_host_without_business_or_native_edits(self):
        module = types.ModuleType('scripts.resolve_internal_transport')
        module.validate_business_params = lambda action, params: None
        module.execute_business_with_call = mock.AsyncMock()
        controller, binding = self._business_controller(module=module, allowed_actions=('finish_connection',))
        request = self.queue.submit(host.BUSINESS_TOOL, 'finish_connection', {
            'plan_path': binding['plan_path'], 'plan_sha256': binding['plan_sha256']})
        with (mock.patch('scripts.openmontage_preview.load_job', return_value=(Path(binding['plan_path']).parent, {}, {})),
              mock.patch('scripts.openmontage_preview.final_state', return_value={'final_status': 'completed'})):
            result = controller.run()
        self.assertEqual(result['status'], 'completed_task_connection_finished')
        reply = self.queue.get_response(request)
        self.assertEqual(reply['status'], 'ok')
        self.assertFalse(reply['result']['native_edits_performed'])
        self.assertEqual(reply['result']['plan_path'], binding['plan_path'])
        module.execute_business_with_call.assert_not_called()

    def test_finish_connection_rejects_other_pending_request_and_unaccepted_output(self):
        module = types.ModuleType('scripts.resolve_internal_transport')
        module.validate_business_params = lambda action, params: None
        module.execute_business_with_call = mock.AsyncMock()
        controller, binding = self._business_controller(module=module,
            allowed_actions=('finish_connection', 'inspect_live'), max_requests=3)
        params = {'plan_path': binding['plan_path'], 'plan_sha256': binding['plan_sha256']}
        request = self.queue.submit(host.BUSINESS_TOOL, 'finish_connection', params)
        self.queue.submit(host.BUSINESS_TOOL, 'inspect_live', params)
        with (mock.patch('scripts.openmontage_preview.load_job', return_value=(Path(binding['plan_path']).parent, {}, {})),
              mock.patch('scripts.openmontage_preview.final_state', return_value={'final_status': 'completed'})):
            result = controller.run()
        self.assertEqual(result['status'], 'request_unknown')
        self.assertFalse(controller._finish_connection_requested)
        self.assertEqual(self.queue.get_response(request)['status'], 'unknown')
        module.execute_business_with_call.assert_not_called()

    def test_business_request_cannot_substitute_another_plan(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        module.validate_business_params = lambda action, params: None
        module.execute_business_with_call = mock.AsyncMock()
        controller, binding = self._business_controller(module=module)
        request = self.queue.submit(host.BUSINESS_TOOL, "inspect_live", {
            "plan_path": binding["plan_path"] + "-other", "plan_sha256": binding["plan_sha256"]})
        result = controller.run()
        self.assertEqual(result["status"], "request_unknown")
        self.assertEqual(self.queue.get_response(request)["status"], "unknown")
        module.execute_business_with_call.assert_not_called()

    def test_inspector_is_startup_only_and_does_not_replace_sys_executable(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        module.validate_business_params = lambda action, params: None
        module._checked_inspector_python = mock.Mock(return_value=Path("/pinned/python"))
        descriptor = {"path": "/pinned/python", "sha256": "b" * 64}
        seen = []

        async def execute(call, workspace, action, params, *, inspector_python=None):
            seen.append(inspector_python)
            return {"status": "live_inspected"}

        module.execute_business_with_call = execute
        before = sys.executable
        controller, binding = self._business_controller(module=module, inspector_python=descriptor)
        self.queue.submit(host.BUSINESS_TOOL, "inspect_live", {
            "plan_path": binding["plan_path"], "plan_sha256": binding["plan_sha256"]})
        self.assertEqual(controller.run()["status"], "request_limit_reached")
        self.assertEqual(seen, [descriptor])
        self.assertIsNot(seen[0], descriptor)
        self.assertEqual(sys.executable, before)

    def test_readonly_session_cannot_add_an_independent_inspector(self):
        with self.assertRaises(host.HostError):
            self.controller(inspector_python={"path": "/pinned/python", "sha256": "b" * 64})

    def test_unapproved_session_cannot_dispatch_business_or_native_writes(self):
        controller = self.controller()
        with self.assertRaises(host.HostError):
            controller._dispatch_business("apply_music", {})
        for tool, action in (("timeline", "set_current"),
                             ("timeline_item_color", "safe_apply_drx"),
                             ("resolve_control", "quit")):
            with self.subTest(tool=tool, action=action):
                with self.assertRaises(host.HostError):
                    asyncio.run(controller._business_call(tool, action, {}))

    def test_business_callback_preserves_error_rejection(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        controller, _ = self._business_controller(module=module)
        controller._active_business_action = "inspect_live"
        for result in (None, [], {"success": False}, {"error": "native refused"}):
            self.server.timeline = lambda _action, _params: result
            with self.subTest(result=result):
                with self.assertRaises(host.HostError):
                    asyncio.run(controller._business_call("timeline", "get_current", {}))

    def test_capture_dispatch_has_only_capture_specific_native_capability(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        module.validate_business_params = lambda action, params: None
        seen = []

        async def execute(call, workspace, action, params, *, inspector_python=None):
            seen.append(action)
            await call("resolve_control", "get_page", {})
            await call("timeline", "candidate_review_capture", {"timeline_id": "timeline-1"})
            with self.assertRaises(host.HostError):
                await call("media_pool", "append_to_timeline", {})
            return {"status": "frames_ready_for_review"}

        module.execute_business_with_call = execute
        controller, binding = self._business_controller(
            module=module, allowed_actions=("capture_picture",))
        self.server.resolve_control = lambda action, params: {"page": "color"}
        request = self.queue.submit(host.BUSINESS_TOOL, "capture_picture", {
            "plan_path": binding["plan_path"], "plan_sha256": binding["plan_sha256"]})
        self.assertEqual(controller.run()["status"], "request_limit_reached")
        self.assertEqual(seen, ["capture_picture"])
        self.assertEqual(self.queue.get_response(request)["result"]["status"], "frames_ready_for_review")
        self.assertIsNone(controller._active_business_action)

    def test_mutation_unknown_is_not_replayed_and_clears_active_capability(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        module.validate_business_params = lambda action, params: None

        async def execute(call, workspace, action, params, *, inspector_python=None):
            await call("media_pool", "append_to_timeline", {"clip_infos": []})
            raise RuntimeError("lost response after possible append")

        module.execute_business_with_call = execute
        controller, binding = self._business_controller(
            module=module, allowed_actions=("apply_music",), max_requests=2)
        append = mock.Mock(return_value={"success": True})
        self.server.media_pool = append
        request = self.queue.submit(host.BUSINESS_TOOL, "apply_music", {
            "plan_path": binding["plan_path"], "plan_sha256": binding["plan_sha256"],
            "music_receipt_path": "/bound/job/music.json"})
        self.assertEqual(controller.run()["status"], "request_unknown")
        self.assertEqual(append.call_count, 1)
        self.assertEqual(self.queue.get_response(request)["status"], "unknown")
        self.assertIsNone(controller._active_business_action)
        with self.assertRaises(protocol.SessionBlocked):
            self.queue.claim_next()
        with self.assertRaises(protocol.DuplicateRequest):
            self.queue.submit(host.BUSINESS_TOOL, "apply_music", request["payload"]["params"],
                              request_id=request["request_id"], nonce=request["nonce"])
        self.assertEqual(append.call_count, 1)

    def test_wrong_business_context_never_enters_mutating_handler(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        module.validate_business_params = lambda action, params: None
        module.execute_business_with_call = mock.AsyncMock()
        controller, binding = self._business_controller(module=module, allowed_actions=("apply_music",))
        self.native.timeline_id = "source-timeline-instead-of-duplicate"
        request = self.queue.submit(host.BUSINESS_TOOL, "apply_music", {
            "plan_path": binding["plan_path"], "plan_sha256": binding["plan_sha256"],
            "music_receipt_path": "/bound/job/music.json"})
        self.assertEqual(controller.run()["status"], "request_context_mismatch")
        self.assertEqual(self.queue.get_response(request)["status"], "context_mismatch")
        module.execute_business_with_call.assert_not_called()

    def test_commit_and_reinspect_cannot_acquire_render_or_append_capability(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        controller, _ = self._business_controller(module=module)
        for operation in ("inspect_live", "commit_picture_review", "reinspect_final"):
            controller._active_business_action = operation
            for tool, action in (("render", "safe_execute_delivery"),
                                 ("media_pool", "append_to_timeline"),
                                 ("timeline", "add_track")):
                with self.subTest(operation=operation, tool=tool, action=action):
                    with self.assertRaises(host.HostError):
                        asyncio.run(controller._business_call(tool, action, {}))

    def test_soundtrack_reinspection_cannot_edit_save_select_import_append_or_render(self):
        module = types.ModuleType("scripts.resolve_internal_transport")
        controller, _ = self._business_controller(module=module)
        controller._active_business_action = "reinspect_music"
        for tool, action in (("project_manager", "save"), ("project_manager", "export_project"),
                             ("timeline", "set_current"), ("timeline", "add_track"),
                             ("media_pool", "safe_import_media"), ("media_pool", "append_to_timeline"),
                             ("render", "safe_execute_delivery")):
            with self.subTest(tool=tool, action=action), self.assertRaises(host.HostError):
                asyncio.run(controller._business_call(tool, action, {}))

    def test_unknown_action_and_extra_params_fail_before_business_execution(self):
        module = types.ModuleType("scripts.resolve_internal_transport")

        def validate(action, params):
            if set(params) != {"plan_path", "plan_sha256"}:
                raise ValueError("closed request shape")

        module.validate_business_params = validate
        module.execute_business_with_call = mock.AsyncMock()
        controller, binding = self._business_controller(module=module, allowed_actions=("capture_picture",))
        with self.assertRaises(host.HostError):
            controller._dispatch_business("execute_python", {})
        with self.assertRaises(ValueError):
            controller._dispatch_business("capture_picture", {
                "plan_path": binding["plan_path"], "plan_sha256": binding["plan_sha256"],
                "operation": "render"})
        module.execute_business_with_call.assert_not_called()

    def test_job_artifact_hash_changes_fail_before_business_import(self):
        root = Path(self.temporary.name).resolve()
        job = root / "work" / "openmontage-app-test"
        job.mkdir(parents=True)
        plan = job / "assembly-plan.json"
        receipt = job / "resolve-receipt.json"
        plan.write_text("{}")
        receipt.write_text(json.dumps({"project": {"id": "project-1"},
                                       "working_timeline": {"id": "timeline-1"}}))
        with mock.patch.object(host, "ROOT", root):
            binding = host.prepare_business_binding(root, plan, "a" * 64)
            receipt.write_text(receipt.read_text() + " ")
            with self.assertRaisesRegex(host.HostError, "artifact changed"):
                host.verify_business_binding(binding, self.queue.context)




    def test_retired_host_entrypoints_never_load_modules_or_touch_resolve(self):
        original_path=list(sys.path)
        for entry in (host.run_host,host._run_host_locked):
            with self.subTest(entry=entry.__name__), \
                 mock.patch.dict(sys.modules,{'src':types.ModuleType('src')}), \
                 mock.patch.object(host,'_runtime_check',side_effect=AssertionError('runtime checked')), \
                 mock.patch.object(host,'_exec_pinned_module',side_effect=AssertionError('legacy module loaded')) as loader:
                with self.assertRaisesRegex(host.HostError,'旧 MCP 已停用'):
                    entry(self.native,FakeBmd(),session_directory=str(self.queue.directory),
                        expected_session_sha256=self.queue.session_sha256,expected_code_hashes={},
                        dependency_directory=self.temporary.name)
                loader.assert_not_called()
        self.assertEqual(sys.path,original_path)
        self.assertEqual(self.native.fusion_reads,0)
        self.assertIsNone(self.queue.get_host_record('started'))

    def test_cancelled_session_refuses_start_before_native_ui(self):
        self.queue.publish_host_record("cancelled", {"cancelled_at": 1.0})
        controller = host.InternalHost(self.native, FakeBmd(), self.queue, self.server,
            session_sha256=self.queue.session_sha256, code_guard=lambda: None)
        with self.assertRaisesRegex(host.HostError, "cancelled"):
            controller.run()
        self.assertEqual(self.native.fusion_reads, 0)
        self.assertIsNone(self.queue.get_host_record("started"))


if __name__ == "__main__":
    unittest.main()
