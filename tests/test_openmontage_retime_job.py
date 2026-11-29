"""Coordinator regression fixtures do not prove live Resolve or pixels."""
import asyncio
import copy
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import openmontage_retime_job as speed
from scripts import openmontage_native_history as history
from scripts import openmontage_retime as curves
from tests.test_openmontage_effects import DissolveFixture


class SpeedJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        self.job = self.workspace / 'work/openmontage-app-speed-parent'
        self.job.mkdir(parents=True)
        fixture = DissolveFixture()
        fixture.setUp()
        self.fixture = fixture
        self.receipt = {**fixture.receipt, 'project': {'name': 'Synthetic', 'id': 'project'},
            'working_timeline': {'id': 'parent', 'name': 'Parent'}, 'source_timeline': {'id': 'original'},
            'openmontage_plan_sha256': 'plan'}
        self.current = {**fixture.current, 'id': 'parent', 'name': 'Parent'}
        self.geometry = [{'transform': {'RotationAngle': 0}, 'crop': {}}] * 3
        self.before = (self.current, fixture.candidates, self.geometry)
        self.picture = {'candidates': [{'picture_repair': {'transform_after': row['transform'],
            'crop_after': row['crop']}} for row in self.geometry]}
        self.requests = [{'cut': 1, 'speed': 0.5}]
        self.sequence = {'entry': 'SeqContainer/working.xml'}
        self.calls = []
        self.import_error = None
        self.export_ok = True

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == 'phase18a_inventory_snapshot':
            return {'clips': self.fixture.media}
        if action in {'export_project', 'export_timeline_checked'}:
            Path(params['path']).write_bytes(b'synthetic native archive')
            return {'success': self.export_ok}
        if action == 'list':
            return {'timelines': [{'id': 'parent', 'name': 'Parent', 'index': 1}]}
        if action == 'import_timeline_checked':
            raise self.import_error or RuntimeError('synthetic reply lost after import')
        raise AssertionError('unexpected live action: ' + action)

    def patches(self):
        stack = ExitStack()
        stack.enter_context(patch.object(speed, 'checked_picture', return_value=self.picture))
        stack.enter_context(patch.object(speed, 'inspect_live', new=AsyncMock(return_value=self.before)))
        stack.enter_context(patch.object(speed, 'indexed_limits', return_value=self.fixture.limits))
        stack.enter_context(patch.object(speed, 'capture_frames', new=AsyncMock(return_value=[{'fixture': True}])))
        stack.enter_context(patch.object(speed, 'read_grades', new=AsyncMock(return_value=[])))
        stack.enter_context(patch.object(speed, 'select_exported_sequence', return_value=self.sequence))
        stack.enter_context(patch.object(speed, 'bind_exported_timeline', return_value=self.sequence))
        def author(_workspace, _source, target, *_args):
            target.write_bytes(b'synthetic maps only')
            return {'bindings': ['synthetic binding']}
        stack.enter_context(patch.object(speed, 'author_native_retimes', side_effect=author))
        return stack

    async def prepare(self):
        with self.patches():
            return await speed.prepare_retimes(self.call, self.workspace, self.job, {},
                self.receipt, 'plan', self.requests)

    async def test_preparation_initializes_baseline_before_exports_and_changes_no_timeline(self):
        events = []
        async def grades(*_args):
            events.append('grade-read')
            return []
        async def capture(*_args):
            events.append('baseline')
            return [{'fixture': True}]
        real_call = self.call
        async def call(*args):
            events.append(args[1])
            return await real_call(*args)
        parent = copy.deepcopy(self.receipt)
        with self.patches(), patch.object(speed, 'capture_frames', new=capture), patch.object(speed, 'read_grades', new=grades):
            result = await speed.prepare_retimes(call, self.workspace, self.job, {}, self.receipt, 'plan', self.requests)
        self.assertLess(events.index('baseline'), events.index('export_project'))
        self.assertLess(events.index('grade-read'), events.index('baseline'))
        self.assertEqual(events[events.index('baseline') + 1], 'grade-read')
        self.assertEqual(result['status'], 'retime_prepared_pending_native_import')
        self.assertFalse(result['native_import_verified'])
        self.assertFalse(result['live_timeline_modified'])
        self.assertFalse(result['final_film'])
        self.assertEqual(self.receipt, parent)
        self.assertEqual(json.loads(Path(result['receipt_path']).read_text()), result)
        self.assertEqual([action for _, action, _ in self.calls],
            ['phase18a_inventory_snapshot', 'export_project', 'export_timeline_checked'])

    async def test_grade_read_failure_stops_before_baseline_or_native_exports(self):
        with self.patches(), patch.object(speed, 'read_grades', new=AsyncMock(side_effect=ValueError('grade read failed'))), \
                patch.object(speed, 'capture_frames', new=AsyncMock()) as capture:
            with self.assertRaisesRegex(ValueError, 'grade read failed'):
                await speed.prepare_retimes(self.call, self.workspace, self.job, {}, self.receipt, 'plan', self.requests)
            capture.assert_not_awaited()
        self.assertFalse(any(action.startswith('export') for _, action, _ in self.calls))
        self.assertEqual(speed.retime_state(self.job, 'plan')['retime_preparation_status'], 'failed')

    async def test_baseline_cannot_initialize_links_by_changing_active_or_inactive_grades(self):
        for field in ('current', 'remote'):
            with self.subTest(field=field):
                before = [{'item': {'id': 'clip', 'versions': {'current': 'v1', 'remote': ['r1']}}}]
                after = copy.deepcopy(before)
                after[0]['item']['versions'][field] = 'v2' if field == 'current' else ['r1', 'r2']
                self.calls.clear()
                with self.patches(), patch.object(speed, 'read_grades', new=AsyncMock(side_effect=[before, after])):
                    with self.assertRaisesRegex(ValueError, 'baseline initialization'):
                        await speed.prepare_retimes(self.call, self.workspace, self.job, {}, self.receipt, 'plan', self.requests)
                self.assertFalse(any(action.startswith('export') for _, action, _ in self.calls))
                self.assertEqual(speed.retime_state(self.job, 'plan')['retime_preparation_status'], 'failed')

    async def test_grade_change_during_authoring_cannot_publish_preparation(self):
        before = [{'item': {'id': 'clip', 'versions': {'current': 'v1'}}}]
        after = [{'item': {'id': 'clip', 'versions': {'current': 'v2'}}}]
        with self.patches(), patch.object(speed, 'read_grades', new=AsyncMock(side_effect=[before, before, after])):
            with self.assertRaisesRegex(ValueError, 'changed during speed preparation'):
                await speed.prepare_retimes(self.call, self.workspace, self.job, {}, self.receipt, 'plan', self.requests)
        self.assertEqual(speed.retime_state(self.job, 'plan')['retime_preparation_status'], 'failed')
        self.assertFalse(any(action == 'import_timeline_checked' for _, action, _ in self.calls))

    async def test_unchecked_or_out_of_index_requests_stop_before_exports(self):
        with self.patches(), patch.object(speed, 'checked_picture', return_value=None):
            with self.assertRaisesRegex(ValueError, 'picture checks'):
                await speed.prepare_retimes(self.call, self.workspace, self.job, {}, self.receipt, 'plan', self.requests)
        self.requests = [{'cut': 1, 'speed': 3}]
        with self.assertRaisesRegex(ValueError, 'indexed source range'):
            await self.prepare()
        self.assertFalse(any(action.startswith('export') for _, action, _ in self.calls))
        self.assertFalse((self.job / 'retime-preparation-current.json').exists())

    async def test_failed_export_and_cancelled_capture_are_retained_not_prepared(self):
        self.export_ok = False
        with self.assertRaisesRegex(ValueError, 'project backup'):
            await self.prepare()
        pointer = json.loads((self.job / 'retime-preparation-current.json').read_text())
        self.assertEqual(json.loads(Path(pointer['receipt_path']).read_text())['status'], 'failed')
        with self.patches(), patch.object(speed, 'capture_frames', new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await speed.prepare_retimes(self.call, self.workspace, self.job, {}, self.receipt, 'plan', self.requests)
        pointer = json.loads((self.job / 'retime-preparation-current.json').read_text())
        self.assertEqual(json.loads(Path(pointer['receipt_path']).read_text())['status'], 'cancelled')

    async def test_lost_import_reply_is_once_only_and_restores_parent(self):
        prepared = await self.prepare()
        self.calls = []
        with self.patches() as stack:
            stack.enter_context(patch.object(speed, 'verify_prepared_retimes', return_value={'fixture': True}))
            stack.enter_context(patch.object(speed, 'source_snapshot', new=AsyncMock(return_value={'original': True})))
            stack.enter_context(patch.object(speed, 'audio_tracks', new=AsyncMock(return_value=[])))
            stack.enter_context(patch.object(speed, 'read_audio_bindings', new=AsyncMock(return_value=[])))
            stack.enter_context(patch.object(speed, 'read_grades', new=AsyncMock(return_value=[])))
            stack.enter_context(patch.object(speed, 'read_pipeline', new=AsyncMock(return_value={'pipeline': 'fixed'})))
            opened = stack.enter_context(patch.object(speed, 'open_working_copy', new=AsyncMock()))
            def archive(path):
                # A DRT clone is not the parent's native project grade baseline.
                if path == Path(prepared['native_timeline_export']):
                    raise AssertionError('pre-import grade check must use DRP backup')
                return {self.sequence['entry']: b'backup root' if path == Path(prepared['project_backup']) else b'live root'}
            stack.enter_context(patch.object(speed, '_archive', side_effect=archive))
            stack.enter_context(patch.object(speed, '_parse_sequence', side_effect=lambda value: value.decode()))
            compared = stack.enter_context(patch.object(history, 'compare_recovered_parameters', return_value=True))
            with self.assertRaisesRegex(RuntimeError, 'reply lost'):
                await speed.execute_prepared_retimes(self.call, self.workspace, self.job, {}, self.receipt,
                    'plan', prepared['receipt_path'])
            opened.assert_awaited_once_with(self.call, self.receipt)
            compared.assert_called_once_with(self.workspace, 'live root', 'backup root')
            with self.assertRaisesRegex(ValueError, 'latest unattempted'):
                await speed.execute_prepared_retimes(self.call, self.workspace, self.job, {}, self.receipt,
                    'plan', prepared['receipt_path'])
        attempt = Path(prepared['receipt_path']).with_name('import-attempt.json')
        result = json.loads(attempt.read_text())
        self.assertEqual(result['status'], 'failed_requires_inspection')
        self.assertTrue(result['original_and_parent_unchanged'])
        self.assertFalse(result['native_import_verified'])
        self.assertFalse(result['canonical_job_created'])
        self.assertEqual(sum(action == 'import_timeline_checked' for _, action, _ in self.calls), 1)

    async def test_stale_preparation_or_foreign_path_never_import(self):
        old = await self.prepare()
        await self.prepare()
        with self.patches():
            with self.assertRaisesRegex(ValueError, 'latest unattempted'):
                await speed.execute_prepared_retimes(self.call, self.workspace, self.job, {}, self.receipt,
                    'plan', old['receipt_path'])
        for path in (self.workspace / 'other/retime-x/operation.json', self.job / 'other/operation.json'):
            with self.assertRaisesRegex(ValueError, 'parent job'):
                speed.preparation_path(self.job, str(path))
        self.assertFalse(any(action == 'import_timeline_checked' for _, action, _ in self.calls))

    async def test_bridge_commands_are_closed_and_route_preparation_separately(self):
        from scripts import macos_app_bridge as bridge
        base = {'workspace_root': str(self.workspace), 'plan_path': str(self.job / 'assembly-plan.json'), 'plan_sha256': 'plan'}
        for command, operation, option, value in (
            ('inspect_openmontage_retimes', 'run_retime_inspection', None, None),
            ('prepare_openmontage_retimes', 'run_retime_preparation', 'requests', self.requests),
            ('execute_openmontage_retimes', 'run_retime_execution', 'retime_receipt_path', '/fixture/operation.json')):
            params = {**base, **({option: value} if option else {})}
            with patch.object(speed, operation, new=AsyncMock(return_value={'fixture': True})) as action:
                self.assertEqual(bridge._command({'command': command, 'params': params}), {'fixture': True})
                arguments = (self.workspace, base['plan_path'], 'plan') + ((value,) if option else ())
                action.assert_awaited_once_with(*arguments)
                with self.assertRaisesRegex(bridge.BlueprintError, 'exact job'):
                    bridge._command({'command': command, 'params': {**params, 'force': True}})
                self.assertEqual(action.await_count, 1)

    async def test_publication_creates_child_receipts_without_old_picture_or_final_approval(self):
        from scripts import openmontage_preview as preview
        from scripts import openmontage_audio as audio
        from scripts import openmontage_rhythm as rhythm
        from scripts.openmontage_resolve import plan_sha256
        plan = {'format': 'openmontage-resolve-assembly-1', 'shots': self.receipt['shots'],
            'duration_seconds': 3, 'deferred_components': []}
        sha = plan_sha256(plan)
        plan['plan_sha256'] = sha
        self.receipt.update(status='assembled_pending_audio_render', openmontage_plan_sha256=sha,
            picture_check_receipt='/synthetic/old-picture.json', picture_preview='/synthetic/old-preview.mp4',
            project_export='/synthetic/old-project.drp')
        prep = self.job / 'retime-publication/operation.json'
        prep.parent.mkdir()
        execution = prep.with_name('import-attempt.json')
        current = {**self.current, 'id': 'independent', 'name': 'Speed'}
        native = {'status': 'native_retime_variant_pending_review', 'native_import_verified': True,
            'original_and_parent_unchanged': True, 'job_id': self.job.name, 'plan_sha256': sha,
            'canonical_job_created': False, 'receipt_path': str(execution), 'prepared_receipt_path': str(prep),
            'working_timeline': current, 'timeline_items': self.fixture.items,
            'retime_variant': {'parent_job_id': self.job.name, 'workspace_root': str(self.workspace), 'curves': []}}
        execution.write_text(json.dumps(native))
        child_before = (current, self.fixture.candidates, self.geometry)
        original_receipt = copy.deepcopy(self.receipt)
        with (patch.object(speed, 'inspect_live', new=AsyncMock(side_effect=[self.before, child_before, child_before, self.before])),
              patch.object(speed, 'source_snapshot', new=AsyncMock(return_value={'original': True})),
              patch.object(speed, 'open_working_copy', new=AsyncMock()),
              patch.object(audio, 'inherit_applied_music', new=AsyncMock()) as inherit,
              patch.object(preview, 'capture_job_frames', new=AsyncMock(return_value=[{'fixture': True}])),
              patch.object(rhythm, 'rhythm_artifacts', return_value=None),
              patch.object(rhythm, 'copy_rhythm_artifacts') as copied):
            result = await speed.publish_retime_job(self.call, self.workspace, self.job, plan, self.receipt, sha, native)
        child = self.workspace / 'work' / result['retime_job_id']
        _, _, receipt = preview.load_job(self.workspace, str(child / 'assembly-plan.json'), sha)
        self.assertEqual(result['status'], 'retime_variant_pending_review')
        self.assertNotEqual(child, self.job)
        self.assertEqual(receipt['working_timeline'], current)
        self.assertEqual(receipt['source_timeline'], original_receipt['working_timeline'])
        for name in ('picture_check_receipt', 'picture_preview', 'project_export'):
            self.assertNotIn(name, receipt)
        for name in ('picture-check-current.json', 'final-current.json', 'picture-ai-current.json'):
            self.assertFalse((child / name).exists())
        self.assertEqual(self.receipt, original_receipt)
        copied.assert_called_once_with(self.job, child, sha, None)
        self.assertEqual(inherit.await_args.kwargs['binding_method'], 'native_speed_import_inherited_track_no_audio_append')
        self.assertFalse(result['final_film'])
        with self.assertRaisesRegex(ValueError, 'one completed native import'):
            await speed.publish_retime_job(self.call, self.workspace, self.job, plan, self.receipt, sha, native)

    async def test_failed_child_publication_is_visible_without_breaking_all_job_listing(self):
        from scripts import macos_app_bridge as bridge
        from scripts.openmontage_resolve import plan_sha256
        plan = {'format': 'openmontage-resolve-assembly-1', 'shots': self.receipt['shots'],
            'duration_seconds': 3, 'deferred_components': []}
        sha = plan_sha256(plan)
        plan['plan_sha256'] = sha
        (self.job / 'assembly-plan.json').write_text(json.dumps(plan))
        (self.job / 'retime-job-operation.json').write_text(json.dumps({
            'retime_job_id': self.job.name, 'plan_sha256': sha, 'status': 'failed_requires_inspection',
            'error': 'synthetic parent restore failed', 'canonical_job_created': True}))
        # Do not consume this incomplete receipt as an eligible assembled job.
        (self.job / 'resolve-receipt.json').write_text(json.dumps({'partial': True}))
        result = bridge._list_openmontage_jobs({'workspace_root': str(self.workspace)}, self.workspace)
        self.assertEqual(len(result['jobs']), 1)
        self.assertEqual(result['jobs'][0]['status'], 'execution_failed_requires_inspection')
        self.assertEqual(result['jobs'][0]['execution_failure_message'], 'synthetic parent restore failed')

    async def test_publication_attempt_status_overrides_successful_native_import_status(self):
        prepared = await self.prepare()
        path = Path(prepared['receipt_path'])
        for name, status in (('import-attempt.json', 'native_retime_variant_pending_review'),
                             ('retime-job-attempt.json', 'failed_requires_inspection')):
            attempt = path.with_name(name)
            attempt.write_text(json.dumps({'job_id': self.job.name, 'plan_sha256': 'plan',
                'receipt_path': str(attempt), 'status': status, 'canonical_job_created': False}))
        state = speed.retime_state(self.job, 'plan')
        self.assertEqual(state['retime_execution_status'], 'failed_requires_inspection')
        self.assertEqual(state['retime_execution_receipt_path'], str(path.with_name('retime-job-attempt.json')))

    def test_choices_recompile_every_option_and_never_hide_stale_source(self):
        f = self.fixture
        rows = speed.speed_choices(self.receipt, self.current, f.candidates, f.media, f.limits)
        self.assertEqual(len(rows), 3)
        self.assertIn('slow-fast', [row['id'] for row in rows[0]['options']])
        for row in rows:
            for option in row['options']:
                curve, = curves.compile_retimes(self.receipt, self.current, f.candidates, f.media, f.limits, [option['request']])
                self.assertEqual(option['segment_speeds'], curve['segment_speeds'])
        f.limits['clip:attempt:2']['source_sha256'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'binding changed'):
            speed.speed_choices(self.receipt, self.current, f.candidates, f.media, f.limits)

    def test_review_candidates_rebinds_ids_and_samples_actual_curve_not_normal_speed(self):
        f = self.fixture
        compiled = curves.compile_retimes(self.receipt, self.current, f.candidates, f.media, f.limits, self.requests)
        verified = {'clips': [{'item': {**item, 'id': 'new-' + item['id']}, 'source_start_frame': 48,
            'source_end_frame': 60 if index == 0 else 72} for index, item in enumerate(f.items)]}
        reviewed = speed.review_candidates(verified, f.candidates, compiled)
        self.assertEqual(reviewed[0]['timeline_item_id'], 'new-item-0')
        self.assertEqual([row['expected_source_frame'] for row in reviewed[0]['frames']], [48, 54, 59])
        self.assertEqual(reviewed[0]['source_end_frame'], 60)
        self.assertEqual(f.candidates[0]['timeline_item_id'], 'item-0')

    def test_every_speed_sample_needs_a_child_owned_observation(self):
        f = self.fixture
        compiled = curves.compile_retimes(self.receipt, self.current, f.candidates, f.media, f.limits, self.requests)
        frames = []
        for sample in curves.speed_review_frames(compiled[0]):
            image = self.job / f"sample-{sample['record_frame']}.png"
            image.write_bytes(b'synthetic image fixture, not visual evidence')
            frames.append({'cut_index': 1, 'record_frame': sample['record_frame'], 'path': str(image)})
        receipt = {'retime_variant': {'curves': compiled}}
        checked = {'retime_review': {'frames': frames, 'observations': [{'path': row['path']} for row in frames]}}
        speed.checked_retime_frames(self.job, receipt, checked)
        checked['retime_review']['observations'].pop()
        with self.assertRaisesRegex(ValueError, 'every current curve sample'):
            speed.checked_retime_frames(self.job, receipt, checked)
        checked['retime_review']['observations'] = [{'path': row['path']} for row in frames]
        Path(frames[0]['path']).unlink()
        with self.assertRaisesRegex(ValueError, 'frame is missing'):
            speed.checked_retime_frames(self.job, receipt, checked)
