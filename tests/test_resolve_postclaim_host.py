import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_internal_host as host
from scripts import resolve_internal_connection as connection
from scripts import resolve_source_color_postclaim as recovery
from scripts.resolve_internal_queue import FileQueue
from tests.test_resolve_internal_host import FakeResolve, FakeBmd, FakeServer


class PostclaimHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.context = {'project_id': 'project-1', 'timeline_id': 'timeline-1'}
        self.queue = FileQueue.create(Path(self.temp.name).resolve() / 'session', context=self.context,
            allowlist={host.BUSINESS_TOOL: ['inspect_live']})
        self.addCleanup(self.queue.close)
        self.native = FakeResolve()
        self.binding = {'mode': recovery.MODE, 'workspace': str(host.ROOT),
            'plan_path': str(host.ROOT / 'work/openmontage-app-parent/assembly-plan.json'),
            'plan_sha256': 'a' * 64, 'context': self.context, 'origin': {}}

    def controller(self):
        with patch.object(host, 'verify_business_binding'), patch.object(recovery, 'select_recovery_parent'):
            return host.InternalHost(self.native, FakeBmd(), self.queue, FakeServer(self.native),
                session_sha256=self.queue.session_sha256, code_guard=lambda: None,
                business_binding=self.binding)

    def test_dispatch_calls_only_postclaim_inspector_and_ends_host(self):
        controller = self.controller()
        inspector = AsyncMock(return_value={'status': recovery.STATUS})
        with patch.object(host, 'verify_business_binding'), \
             patch('scripts.resolve_source_color_isolation.inspect_failed_with_call', inspector), \
             patch('scripts.resolve_source_color_recovery.inspect_failed') as legacy:
            result = controller._dispatch_business('inspect_live',
                {'plan_path': self.binding['plan_path'], 'plan_sha256': self.binding['plan_sha256']})
        self.assertEqual(result['status'], recovery.STATUS)
        inspector.assert_awaited_once()
        legacy.assert_not_called()
        self.assertTrue(controller._context_changing_dispatched)
        self.assertIsNone(controller._active_business_action)

    def test_no_mutation_action_can_be_dispatched_in_recovery(self):
        controller = self.controller()
        for action in ('apply_source_color', 'assemble', 'apply_music', 'render_final', 'isolate_source_color'):
            with self.subTest(action=action), self.assertRaises(host.HostError):
                controller._dispatch_business(action, {})

    def test_native_recovery_allowlist_includes_inspection_but_no_edit_calls(self):
        allowed = host.SOURCE_COLOR_ISOLATION_ALLOWLIST
        required = [('timeline', 'list'), ('timeline', 'set_current'), ('timeline', 'export'),
                    ('timeline_markers', 'set_current_timecode'), ('timeline_markers', 'get_current_video_item'),
                    ('gallery_stills', 'grab_and_export'), ('timeline_item_color', 'grade_boundary_report'),
                    ('resolve_control', 'get_page'), ('resolve_control', 'open_page')]
        for tool, action in required: self.assertIn(action, allowed[tool])
        controller = self.controller(); controller._active_business_action = 'isolate_source_color'
        forbidden = [('timeline', 'duplicate'), ('timeline_item_color', 'safe_apply_drx'),
                     ('timeline_item_color', 'add_version'), ('media_pool', 'append_to_timeline'),
                     ('project_manager', 'save'), ('render', 'safe_execute_delivery')]
        for tool, action in forbidden:
            with self.subTest(tool=tool, action=action), self.assertRaises(host.HostError):
                asyncio.run(controller._business_call(tool, action, {}))

    def test_structural_recovery_receipt_never_accepts_success_or_execution_permission(self):
        value = {'status': recovery.STATUS, 'context': self.context, 'parent_unchanged': True,
                 'native_isolation_verified': True, 'original_outcome': 'unknown',
                 'execution_authorized': False, 'final_film': False,
                 'original_preparation_replay_forbidden': True, 'failed_request_id': 'b' * 32}
        self.assertTrue(connection._valid_inspection(value, self.context))
        for key, change in [('original_outcome', 'ok'), ('execution_authorized', True),
                            ('native_isolation_verified', False), ('parent_unchanged', False)]:
            self.assertFalse(connection._valid_inspection({**value, key: change}, self.context))


if __name__ == '__main__':
    unittest.main()
