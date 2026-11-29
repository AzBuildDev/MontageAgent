import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_source_color_isolation as isolation


class IsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / 'work').mkdir()
        self.job = self.root / 'work/parent-job'; self.job.mkdir()
        self.output = self.root / 'work/source-color-isolation-test'
        self.timelines = [{'id': name, 'name': name, 'index': index}
                          for index, name in enumerate(('source', 'parent', 'child'), 1)]
        self.current = self.timelines[1]
        self.items = [{'id': 'p1', 'name': 'clip1', 'start': 0, 'end': 5, 'duration': 5},
                      {'id': 'p2', 'name': 'clip2', 'start': 5, 'end': 10, 'duration': 5}]
        self.child_items = [{**row, 'id': 'c' + str(n)} for n, row in enumerate(self.items, 1)]
        self.receipt = {'project': {'id': 'project'}, 'source_timeline': self.timelines[0],
                        'working_timeline': self.timelines[1], 'timeline_items': self.items,
                        'timeline_fps': 24}
        self.candidates = [{'timeline_item_id': 'p' + str(n), 'source_start_frame': n,
                            'frames': [{'record_frame': n}, {'record_frame': n}]} for n in (1, 2)]
        self.child_candidates = [{**row, 'timeline_item_id': 'c' + str(n)}
                                 for n, row in enumerate(self.candidates, 1)]
        self.grade = {'item': {'errors': [], 'versions': {'errors': [], 'current': {'versionType': 0}},
                              'color_group': None}, 'color_groups': {'count': 0}}
        self.geometry = [{'rotation': 0}, {'rotation': 0}]
        self.prepared = {'inspection_receipt_path': str(self.job / 'inspection.json'),
                         'before_grades': [self.grade, self.grade], 'review_candidates': self.candidates,
                         'review_geometry': self.geometry, 'look': 'natural_sdr'}
        self.originals = []
        for n in (1, 2):
            path = self.job / f'original-{n}.drx'; path.write_bytes(b'original')
            self.originals.append(str(path))
        self.binding = {'plan_path': str(self.job / 'assembly-plan.json'), 'plan_sha256': 'a' * 64,
                        'origin': {}, 'prepared_receipt_path': str(self.job / 'prepared.json'),
                        'child_job_id': 'child-job', 'original_grade_paths': self.originals,
                        'applied_item_ids': ['c1'], 'failed_request_id': 'b' * 32,
                        'parent_context': {'project_id': 'project', 'timeline_id': 'parent'}}
        self.calls = []
        self.export_count = 0
        self.parent_checks = 0
        self.changed_grade = False
        self.changed_after = False
        self.changed_final_export = False
        self.changed_evidence = False
        self.bad_child_grade = False
        self.raw_neutral_failure = False

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action))
        if (tool, action) == ('resolve_control', 'get_page'): return {'page': 'edit'}
        if (tool, action) == ('resolve_control', 'open_page'): return {'success': True}
        if (tool, action) == ('project_manager', 'get_current'): return {'id': 'project'}
        if (tool, action) == ('timeline', 'list'): return {'timelines': self.timelines}
        if (tool, action) == ('timeline', 'set_current'):
            self.current = self.timelines[params['index'] - 1]; return {'success': True}
        if (tool, action) == ('timeline', 'get_current'): return self.current
        if (tool, action) == ('timeline', 'get_items'): return {'items': self.child_items}
        self.fail('unexpected native operation ' + str((tool, action)))

    async def prepare(self, *args, **kwargs):
        self.assertFalse(kwargs['publish'])
        self.assertEqual(kwargs['inspection_output_root'].parent, self.output)
        self.parent_checks += 1
        result = copy.deepcopy(self.prepared)
        if self.changed_after and self.parent_checks == 3: result['changed'] = True
        if self.changed_final_export and self.parent_checks == 4: result['changed'] = True
        return result

    async def export(self, call, advanced, candidate, folder, fps):
        self.export_count += 1
        folder.mkdir(); path = folder / 'current.drx'; path.write_bytes(b'current')
        return path, {'nodes': [{'gain': 2 if self.changed_grade else 1}]}

    async def run_inspect(self):
        count = 0
        def bind(*args):
            nonlocal count
            count += 1
            return {**self.binding, **({'changed': True} if self.changed_evidence and count > 1 else {})}
        def read(path):
            return (self.prepared if path.name == 'prepared.json'
                    else {'working_timeline': self.timelines[2]}), 'hash'
        def neutral(*args):
            if self.raw_neutral_failure: raise ValueError('raw neutral grade mismatch')
            return {}
        child_grades = [copy.deepcopy(self.grade), copy.deepcopy(self.grade)]
        if self.bad_child_grade: child_grades[0]['item']['versions']['current']['versionType'] = 1
        with patch.object(isolation, 'bind_failed_origin', side_effect=bind), \
             patch.object(isolation, 'load_job', return_value=(self.job, {'shots': [{}, {}]}, self.receipt)), \
             patch.object(isolation, 'read_object_with_sha', side_effect=read), \
             patch.object(isolation, 'prepare_source_color', side_effect=self.prepare), \
             patch.object(isolation, 'export_clip_grade', side_effect=self.export), \
             patch.object(isolation, 'native_grade_content', side_effect=lambda value: value['nodes']), \
             patch.object(isolation, 'inspect_live', new=AsyncMock(return_value=(self.timelines[2], self.child_candidates, self.geometry))), \
             patch.object(isolation, 'read_grades', new=AsyncMock(return_value=child_grades)), \
             patch('scripts.openmontage_source_color_execution.verify_native', side_effect=neutral):
            return await isolation.inspect_isolation(self.call, AsyncMock(return_value={'nodes': [{'gain': 1}]}),
                                                     self.root, self.binding, self.output)

    async def test_observation_requires_before_child_and_after_and_never_authorizes(self):
        result = await self.run_inspect()
        self.assertTrue(result['native_isolation_verified'])
        self.assertFalse(result['execution_authorized'])
        self.assertEqual(result['original_outcome'], 'unknown')
        self.assertEqual(len(result['exports']), 6)
        self.assertEqual(self.parent_checks, 4)
        self.assertEqual(self.current['id'], 'parent')
        self.assertFalse(any(action in {'duplicate', 'safe_apply_drx', 'add_version', 'save', 'append_to_timeline'}
                             for _, action in self.calls))

    async def test_changed_actual_parent_grade_rejected_before_child(self):
        self.changed_grade = True
        with self.assertRaisesRegex(ValueError, 'actual grade differs'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')
        self.assertEqual(self.export_count, 1)

    async def test_parent_changed_after_child_rejected(self):
        self.changed_after = True
        with self.assertRaisesRegex(ValueError, 'parent source'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')


    async def test_parent_change_during_final_export_pass_is_rejected(self):
        self.changed_final_export = True
        with self.assertRaisesRegex(ValueError, 'parent changed during native grade exports'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')
        self.assertEqual(self.export_count, 6)

    async def test_changed_child_source_range_rejected(self):
        self.child_candidates[0]['source_start_frame'] = 99
        with self.assertRaisesRegex(ValueError, 'sources, ranges'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')

    async def test_shared_remote_child_grade_rejected(self):
        self.bad_child_grade = True
        with self.assertRaisesRegex(ValueError, 'local unshared'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')

    async def test_changed_origin_rejected_after_first_parent_exports(self):
        self.changed_evidence = True
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')

    async def test_raw_native_grade_mismatch_is_not_hidden_by_equal_parsed_params(self):
        self.raw_neutral_failure = True
        with self.assertRaisesRegex(ValueError, 'raw neutral'):
            await self.run_inspect()
        self.assertEqual(self.current['id'], 'parent')

    async def test_ambiguous_child_identity_rejected(self):
        self.timelines.append(dict(self.timelines[2]))
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            await self.run_inspect()
        self.assertFalse(self.output.exists())

    async def test_retained_publication_resume_makes_no_native_calls(self):
        call = AsyncMock(side_effect=AssertionError('native call during receipt resume'))
        retained = {'status': 'source_color_failed_isolated', 'original_outcome': 'unknown'}
        with patch('scripts.resolve_source_color_postclaim.resume_retirement', return_value=retained), \
             patch.object(isolation, 'inspect_isolation', AsyncMock()) as inspect:
            self.assertEqual(await isolation.inspect_failed_with_call(call, {}), retained)
        call.assert_not_awaited()
        inspect.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
