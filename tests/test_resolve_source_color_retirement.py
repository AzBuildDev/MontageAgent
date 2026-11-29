import copy
import hashlib
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts import resolve_source_color_postclaim as recovery


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.parent = self.root / 'work/parent'; self.parent.mkdir(parents=True)
        self.child = self.root / 'work/child'; self.child.mkdir()
        self.output = self.root / 'work/source-color-isolation-test'; self.output.mkdir()
        self.binding = {'mode': recovery.MODE, 'workspace': str(self.root), 'plan_path': str(self.parent / 'assembly-plan.json'),
            'plan_sha256': 'a' * 64, 'origin': {'session_directory': 'retained', 'session_sha256': 'b' * 64},
            'prepared_receipt_path': str(self.parent / 'prepared.json'), 'prepared_sha256': 'c' * 64,
            'context': {'project_id': 'project', 'timeline_id': 'parent'}, 'child_job_id': 'child',
            'child_timeline_id': 'child-timeline', 'failed_request_id': 'd' * 32,
            'original_grade_paths': ['original1', 'original2'], 'applied_item_ids': ['child1']}
        exports = []
        for scope in ('parent-before', 'failed-child', 'parent-after'):
            for index in (1, 2):
                directory = self.output / (scope + '-' + str(index)); directory.mkdir()
                path = directory / 'Original.drx'; path.write_bytes(b'exported')
                exports.append({'scope': scope, 'cut_index': index, 'path': str(path),
                                'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        self.observation = {'status': 'postclaim_isolation_observed_pending_retirement',
            'native_isolation_verified': True, 'parent_unchanged': True, 'original_outcome': 'unknown',
            'execution_authorized': False, 'failed_request_id': self.binding['failed_request_id'],
            'child_timeline_id': 'child-timeline', 'child_item_ids': ['child1', 'child2'],
            'exports': exports, 'final_film': False}
        patcher = patch.object(recovery, 'bind_failed_origin', return_value=self.binding)
        patcher.start(); self.addCleanup(patcher.stop)

    def test_durable_retirement_keeps_unknown_and_blocks_both_tasks(self):
        result = recovery.publish_retirement(self.binding, self.observation)
        self.assertEqual(result['original_outcome'], 'unknown')
        self.assertFalse(result['execution_authorized'])
        recovery.validate_retirement(self.binding, result)
        for job in (self.parent, self.child):
            with self.assertRaisesRegex(ValueError, 'quarantined'):
                recovery.reject_quarantined_job(job)
        clean = self.root / 'work/new'; clean.mkdir()
        recovery.reject_quarantined_job(clean)
        self.assertEqual(recovery.publish_retirement(self.binding, self.observation), result)

    def test_changed_export_cannot_publish_or_unlock(self):
        Path(self.observation['exports'][0]['path']).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'export binding'):
            recovery.publish_retirement(self.binding, self.observation)
        self.assertFalse(list(self.parent.iterdir()))

    def test_missing_child_marker_prevents_validation(self):
        result = recovery.publish_retirement(self.binding, self.observation)
        (self.child / 'source-color-quarantine.json').unlink()
        with self.assertRaises(FileNotFoundError):
            recovery.validate_retirement(self.binding, result)
        with self.assertRaisesRegex(ValueError, 'quarantined'):
            recovery.reject_quarantined_job(self.parent)

    def test_failure_between_markers_never_returns_success_and_preserves_parent_block(self):
        from scripts.source_color_receipts import publish_json
        def publish(path, value):
            if path.name == 'source-color-quarantine.json': raise OSError('disk full')
            return publish_json(path, value)
        with patch('scripts.source_color_receipts.publish_json', side_effect=publish):
            with self.assertRaisesRegex(OSError, 'disk full'):
                recovery.publish_retirement(self.binding, self.observation)
        with self.assertRaisesRegex(ValueError, 'quarantined'):
            recovery.reject_quarantined_job(self.parent)
        self.assertFalse((self.child / 'source-color-quarantine.json').exists())
        result = recovery.publish_retirement(self.binding, self.observation)
        recovery.validate_retirement(self.binding, result)

    def test_false_isolation_or_changed_binding_never_retires(self):
        for field, value in [('native_isolation_verified', False), ('original_outcome', 'ok'),
                             ('execution_authorized', True), ('child_timeline_id', 'parent'),
                             ('child_item_ids', ['child1', 'child1'])]:
            with self.subTest(field=field):
                observation = {**self.observation, field: value}
                with self.assertRaises(ValueError):
                    recovery.publish_retirement(self.binding, observation)
        self.assertFalse(list(self.parent.iterdir()))

    def test_export_scope_or_boolean_index_cannot_satisfy_coverage(self):
        for mutation in ('missing', 'boolean', 'duplicate'):
            observation = copy.deepcopy(self.observation)
            if mutation == 'missing': observation['exports'].pop()
            if mutation == 'boolean': observation['exports'][0]['cut_index'] = True
            if mutation == 'duplicate': observation['exports'][1] = observation['exports'][0]
            with self.assertRaisesRegex(ValueError, 'exports incomplete'):
                recovery.publish_retirement(self.binding, observation)

    def test_existing_retirement_is_never_overwritten(self):
        result = recovery.publish_retirement(self.binding, self.observation)
        changed = {**self.observation, 'additional': 'different'}
        with self.assertRaisesRegex(ValueError, 'already differs'):
            recovery.publish_retirement(self.binding, changed)
        recovery.validate_retirement(self.binding, result)

    def test_resume_missing_parent_does_not_create_evidence(self):
        self.assertIsNone(recovery.resume_retirement(self.binding))
        self.assertFalse(list(self.parent.iterdir()))

    def test_resume_after_parent_publication_repairs_only_missing_marker(self):
        result = recovery.publish_retirement(self.binding, self.observation)
        target = recovery._retirement_path(self.binding)
        original = target.read_bytes()
        (self.child / 'source-color-quarantine.json').unlink()
        self.assertEqual(recovery.resume_retirement(self.binding), result)
        self.assertEqual(target.read_bytes(), original)
        recovery.validate_retirement(self.binding, result)

    def test_resume_after_queue_response_loss_uses_identical_receipt(self):
        result = recovery.publish_retirement(self.binding, self.observation)
        before = {p: p.read_bytes() for d in (self.parent, self.child) for p in d.iterdir()}
        self.assertEqual(recovery.resume_retirement(self.binding), result)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_resume_never_repairs_tampered_marker(self):
        recovery.publish_retirement(self.binding, self.observation)
        marker = self.child / 'source-color-quarantine.json'
        marker.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'marker changed'):
            recovery.resume_retirement(self.binding)
        self.assertEqual(marker.read_text(), '{}')

    def test_resume_rejects_changed_exports_before_repair(self):
        recovery.publish_retirement(self.binding, self.observation)
        marker = self.child / 'source-color-quarantine.json'; marker.unlink()
        Path(self.observation['exports'][0]['path']).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'export binding'):
            recovery.resume_retirement(self.binding)
        self.assertFalse(marker.exists())

    def test_resume_rejects_changed_origin_before_repair(self):
        recovery.publish_retirement(self.binding, self.observation)
        marker = self.child / 'source-color-quarantine.json'; marker.unlink()
        with patch.object(recovery, 'bind_failed_origin', return_value={}):
            with self.assertRaisesRegex(ValueError, 'origin evidence changed'):
                recovery.resume_retirement(self.binding)
        self.assertFalse(marker.exists())

    def test_connection_requires_stopped_host_and_durable_resumed_receipt(self):
        import time
        from scripts import resolve_internal_connection as connection
        from scripts import resolve_internal_transport as transport
        from scripts.resolve_internal_queue import FileQueue
        result = recovery.publish_retirement(self.binding, self.observation)
        folder = self.root / 'work/resolve-connection-readback'; folder.mkdir()
        with FileQueue.create(folder / 'session', context=self.binding['context'],
                allowlist={transport.BUSINESS_TOOL: ['inspect_live']}) as queue:
            connection._new(folder / 'recovery-origin.json', self.binding['origin'])
            launcher = folder / 'console_launcher.py'; connection._new(launcher, b'# fixture')
            connection._new(folder / 'connection.json', {'format': connection.FORMAT,
                'session_id': queue.session_id, 'session_sha256': queue.session_sha256,
                'plan_path': self.binding['plan_path'], 'plan_sha256': self.binding['plan_sha256'],
                'launcher_sha256': hashlib.sha256(launcher.read_bytes()).hexdigest()})
            connection._new(self.root / 'work' / transport.CONFIG_FILENAME,
                {'format': 'resolve-internal-transport-1', 'session_directory': str(queue.directory),
                 'session_sha256': queue.session_sha256, 'client_code_sha256': transport.client_code_sha256()})
            queue.publish_host_record('started', {'started_at': time.time()-1, 'expires_at': time.time()+60})
            with patch('scripts.resolve_internal_bootstrap.failed_binding',
                       return_value={**self.binding, 'mode': recovery.MODE}):
                queue.submit(transport.BUSINESS_TOOL, 'inspect_live',
                    {k: self.binding[k] for k in ('plan_path', 'plan_sha256')})
                queue.process_one(lambda: self.binding['context'], lambda *_: result)
                self.assertFalse(connection.inspect(self.root)['can_prepare'])
                queue.publish_host_record('stopped', {'status': 'readback_finished'})
                state = connection.inspect(self.root)
                self.assertTrue(state['can_prepare'])
                self.assertEqual(state['recovery_scope'], 'independent_fresh_task')
                marker = self.child / 'source-color-quarantine.json'; marker.unlink()
                self.assertFalse(connection.inspect(self.root)['can_prepare'])
                self.assertEqual(recovery.resume_retirement(self.binding), result)
                self.assertTrue(connection.inspect(self.root)['can_prepare'])

    def navigation_fixture(self):
        binding = {**self.binding, 'parent_context': self.binding['context']}
        state = {'project': 'project', 'timeline': 'child-timeline', 'selected': []}
        timelines = [SimpleNamespace(GetUniqueId=lambda: 'parent'),
                     SimpleNamespace(GetUniqueId=lambda: 'child-timeline')]
        def select(timeline):
            state['selected'].append(timeline.GetUniqueId())
            state['timeline'] = timeline.GetUniqueId()
            return True
        project = SimpleNamespace(GetUniqueId=lambda: state['project'],
            GetCurrentTimeline=lambda: SimpleNamespace(GetUniqueId=lambda: state['timeline']),
            GetTimelineCount=lambda: len(timelines), GetTimelineByIndex=lambda n: timelines[n-1],
            SetCurrentTimeline=select)
        manager = SimpleNamespace(GetCurrentProject=lambda: project,
            GetCurrentDatabase=lambda: {'DbType': 'Disk', 'DbName': 'Local'})
        return binding, state, timelines, SimpleNamespace(GetProjectManager=lambda: manager), project

    def test_recovery_navigates_only_known_child_to_parent(self):
        binding, state, _, resolve, _ = self.navigation_fixture()
        with patch.object(recovery, 'bind_failed_origin', return_value=binding):
            recovery.select_recovery_parent(resolve, binding)
            recovery.select_recovery_parent(resolve, binding)
        self.assertEqual(state['selected'], ['parent'])

    def test_recovery_navigation_rejects_unrelated_or_ambiguous_context(self):
        for case in ('project', 'timeline', 'duplicate', 'changed_binding', 'failed_selection',
                     'wrong_selection', 'cloud', 'project_changed'):
            binding, state, timelines, resolve, project = self.navigation_fixture()
            if case == 'project': state['project'] = 'foreign'
            if case == 'timeline': state['timeline'] = 'foreign'
            if case == 'duplicate': timelines.append(timelines[0])
            if case == 'failed_selection': project.SetCurrentTimeline = lambda _: False
            if case == 'wrong_selection': project.SetCurrentTimeline = lambda _: True
            if case == 'cloud': resolve.GetProjectManager().GetCurrentDatabase = lambda: {'DbType': 'Cloud', 'DbName': 'Cloud'}
            if case == 'project_changed':
                original = project.GetTimelineByIndex
                def changed(index):
                    state['project'] = 'foreign'
                    return original(index)
                project.GetTimelineByIndex = changed
            with self.subTest(case=case), patch.object(recovery, 'bind_failed_origin',
                    return_value={} if case == 'changed_binding' else binding):
                with self.assertRaises(ValueError):
                    recovery.select_recovery_parent(resolve, binding)
            self.assertEqual(state['selected'], [])


if __name__ == '__main__':
    unittest.main()
