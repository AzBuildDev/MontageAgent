import copy
import hashlib
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_source_color_preduplicate as recovery
from scripts import resolve_internal_connection as connection
from scripts import resolve_internal_transport as transport
from scripts.resolve_internal_queue import FileQueue


class PreduplicateTests(unittest.IsolatedAsyncioTestCase):
    cut_count = 9
    actions = recovery.LEGACY_ACTIONS[:-1]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.job = self.root / ('work/openmontage-app-' + 'a' * 32)
        self.child = self.root / ('work/openmontage-app-' + 'b' * 32)
        self.job.mkdir(parents=True)
        self.child.mkdir()
        self.plan = str(self.job / 'assembly-plan.json')
        self.sha = 'a' * 64
        self.context = {'project_id': 'project', 'timeline_id': 'working'}
        self.receipt = {'project': {'id': 'project', 'name': 'Project'},
            'working_timeline': {'id': 'working', 'name': 'Working'},
            'source_timeline': {'id': 'source', 'name': 'Source'}}
        self.candidates = [{'timeline_item_id': str(i)} for i in range(self.cut_count)]
        self.timeline = {'id': 'working'}
        self.geometry = [{'transform': {}, 'crop': {}} for _ in range(self.cut_count)]
        self.grades = [{'item': {'id': str(i)}, 'color_groups': {}} for i in range(self.cut_count)]
        self.pipeline = {'pipeline': 'same'}
        self.native = [{'cut_index': i + 1} for i in range(self.cut_count)]
        self.rows = [{'id': 'source', 'name': 'Source', 'index': 1},
                     {'id': 'working', 'name': 'Working', 'index': 2}]
        self.plan_value = {'shots': [{} for _ in range(self.cut_count)]}
        self.inspection_path = self.job / ('source-color-inspection-' + 'c' * 32 + '.json')
        self.inspection = {'pipeline': self.pipeline, 'native_source_bindings': self.native, 'sources': []}
        self.write(self.inspection_path, self.inspection)
        self.inspection_sha = self.sha_file(self.inspection_path)
        self.prepared_path = self.job / ('source-color-preparation-' + 'd' * 32 + '.json')
        self.prepared = {'status': 'source_color_prepared_pending_execution', 'plan_sha256': self.sha,
            'job_id': self.job.name, 'look': 'natural_sdr', 'blockers': [],
            'inspection_receipt_path': str(self.inspection_path), 'inspection_sha256': self.inspection_sha,
            'cuts': [{'cut_index': i + 1, 'recipe': {}} for i in range(self.cut_count)],
            'review_timeline': self.timeline, 'review_candidates': self.candidates,
            'review_geometry': self.geometry, 'before_grades': self.grades, 'pipeline': self.pipeline}
        self.write(self.prepared_path, self.prepared)
        self.prepared_sha = self.sha_file(self.prepared_path)
        self.write(self.job / 'source-color-current.json', {'receipt_path': str(self.inspection_path), 'receipt_sha256': self.inspection_sha})
        self.write(self.job / 'source-color-execution-claim.json', {'child_job_id': self.child.name, 'prepared_sha256': self.prepared_sha})
        self.write(Path(self.plan), self.plan_value)
        self.write(self.job / 'resolve-receipt.json', self.receipt)
        self.check = self.job / 'picture-check-test.json'
        self.write(self.check, {'checked': True})
        self.write(self.job / 'picture-check-current.json', {'receipt_path': str(self.check), 'plan_sha256': self.sha})
        self.operation_path = self.child / 'source-color-operation.json'
        backup = self.child / 'BeforeTechnicalColor.drp'
        backup.write_bytes(b'original project backup')
        export = self.child / 'original-grade-1'
        export.mkdir()
        (export / 'grade.drx').write_bytes(b'original neutral export which failed verification')
        (export / 'frame.png').write_bytes(b'pixels')
        self.operation = {'format': 'openmontage-source-color-execution-1', 'parent_job_id': self.job.name,
            'plan_sha256': self.sha, 'receipt_path': str(self.operation_path),
            'prepared_receipt_path': str(self.prepared_path), 'prepared_sha256': self.prepared_sha,
            'status': 'failed_requires_inspection', 'grade_applied': False, 'applied': [],
            'visual_verified': False, 'final_film': False, 'project_backup': str(backup),
            'error': 'native source color grade verification failed; retained exports require inspection'}
        self.write(self.operation_path, self.operation)
        self.write(self.job / 'source-color-execution-current.json', {'receipt_path': str(self.operation_path), 'receipt_sha256': self.sha_file(self.operation_path)})
        folder = self.root / ('work/resolve-connection-' + 'e' * 32)
        folder.mkdir()
        self.queue = FileQueue.create(folder / 'session', context=self.context,
            allowlist={transport.BUSINESS_TOOL: sorted(transport._ACTION_KEYS)}, max_ttl=1800)
        self.addCleanup(self.queue.close)
        self.origin = {'session_directory': str(self.queue.directory), 'session_sha256': self.queue.session_sha256}
        pins = {str(self.root / 'scripts/audited.py'): 'f' * 64}
        relative = {'scripts/audited.py': 'f' * 64}
        self.manifest = {'session_directory': str(self.queue.directory), 'session_id': self.queue.session_id,
            'expected_session_sha256': self.queue.session_sha256, 'expected_code_hashes': pins,
            'business_binding': {'workspace': str(self.root), 'plan_path': self.plan, 'plan_sha256': self.sha,
                'artifact_sha256': {str(p): self.sha_file(p) for p in (Path(self.plan), self.job / 'resolve-receipt.json')}}}
        self.manifest_path = folder / 'launch_manifest.json'
        self.write(self.manifest_path, self.manifest)
        startup = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
        detail = {'startup_manifest_sha256': startup, 'business_plan_path': self.plan,
            'business_plan_sha256': self.sha, 'session_id': self.queue.session_id,
            'session_sha256': self.queue.session_sha256}
        self.queue.publish_host_record('started', detail)
        base = {'plan_path': self.plan, 'plan_sha256': self.sha}
        review = {'path': str(self.job / 'frame.png'), 'observation': 'subject visible',
            'orientation_correct': True, 'mirror_checked': True, 'framing_acceptable': True}
        preparation_count = 0
        for action in self.actions:
            params = dict(base)
            if action == 'commit_picture_review':
                params.update(reviews=[review], ai_report_path=None)
                result = {'status': 'picture_checked', 'receipt_path': str(self.check)}
            elif action == 'inspect_source_color':
                result = {'source_color_receipt_path': str(self.inspection_path)}
            elif action == 'prepare_source_color':
                params.update(inspection_receipt_path=str(self.inspection_path), look='natural_sdr')
                prior_path = self.prepared_path
                prior = self.prepared
                if self.cut_count == 8 and preparation_count == 0:
                    prior_path = self.job / ('source-color-preparation-' + 'f' * 32 + '.json')
                    prior = {**self.prepared, 'status': 'source_color_preparation_blocked',
                             'blockers': [{'code': 'picture_review_required', 'cut_indices': []}]}
                    self.write(prior_path, prior)
                preparation_count += 1
                result = {'source_color_preparation_path': str(prior_path),
                          'source_color_preparation_status': prior['status']}
            elif action == 'capture_picture':
                capture = self.job / ('preview-' + '1' * 32) / 'operation.json'
                capture.parent.mkdir()
                frames = capture.parent / 'frames'
                frames.mkdir()
                rows = []
                for i in range(self.cut_count * 3):
                    frame = frames / (str(i) + '.png')
                    frame.write_bytes(b'sample pixels' + str(i).encode())
                    rows.append({'path': str(frame)})
                result = {'status': 'frames_ready_for_review', 'job_id': self.job.name,
                          'plan_sha256': self.sha, 'receipt_path': str(capture),
                          'frame_capture_receipt': str(capture), 'frames': rows,
                          'review_timeline': self.timeline, 'review_geometry': self.geometry,
                          'review_candidates': self.candidates}
                self.write(capture, result)
            else:
                result = {'status': 'live_inspected', 'current': self.timeline,
                          'candidates': self.candidates, 'geometry': self.geometry, 'final_film': False}
            self.queue.submit(transport.BUSINESS_TOOL, action, params)
            self.queue.process_one(lambda: self.context, lambda *_: result)
        self.request = self.queue.submit(transport.BUSINESS_TOOL, 'apply_source_color',
            {**base, 'prepared_receipt_path': str(self.prepared_path)})
        def fail(*_):
            raise ValueError('neutral verification failed')
        self.queue.process_one(lambda: self.context, fail)
        self.queue.publish_host_record('stopped', {**detail, 'failed_business_action': 'apply_source_color',
            'business_error_type': 'ExceptionGroup', 'last_response_status': 'unknown', 'cleanup_errors': [],
            'status': 'new_working_copy_reconnect_required'})
        self.addCleanup(patch.stopall)
        patch.object(recovery, 'AUDITED_PIN_COUNT', 1).start()
        code_set = hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if self.cut_count == 8:
            patch.object(recovery, 'DCI_PIN_COUNT', 1).start()
            patch.object(recovery, 'DCI_CODESET', code_set).start()
            patch.object(recovery, 'AUDITED_CODESET', '0' * 64).start()
        else:
            patch.object(recovery, 'AUDITED_CODESET', code_set).start()
        patch('scripts.openmontage_preview.load_job', return_value=(self.job, self.plan_value, self.receipt)).start()
        patch('scripts.openmontage_preview.checked_picture', return_value={'checked': True}).start()
        patch('scripts.openmontage_source_color_preparation.load_inspection', return_value=(self.inspection, self.inspection_sha)).start()
        self.read = lambda p: p.read_bytes()

    def write(self, path, value):
        path.write_text(json.dumps(value))

    def sha_file(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def bind(self):
        return recovery.failed_binding(self.root, self.plan, self.sha, self.origin, self.read)

    async def run_inspect(self, lists=None, counts=None, projects=None, grades=None):
        lists = iter(lists or [copy.deepcopy(self.rows), copy.deepcopy(self.rows)])
        counts = iter(counts or [2, 2])
        projects = iter(projects or ['project', 'project'])
        self.calls = []
        async def call(tool, action, params=None):
            self.calls.append((tool, action))
            if (tool, action) == ('project_manager', 'get_current'):
                return {'id': next(projects)}
            if (tool, action) == ('timeline', 'get_current'):
                return self.timeline
            if (tool, action) == ('project_manager', 'project_settings_snapshot'):
                return {'timeline_count': next(counts)}
            if (tool, action) == ('timeline', 'list'):
                return {'timelines': next(lists)}
            raise AssertionError('unexpected native call ' + tool + '.' + action)
        with patch('scripts.openmontage_preview.inspect_live', new=AsyncMock(return_value=(self.timeline, self.candidates, self.geometry))), \
             patch('scripts.openmontage_source_color_job._raw_pipeline', new=AsyncMock(return_value=self.pipeline)), \
             patch('scripts.openmontage_source_color_job._native_sources', new=AsyncMock(return_value=self.native)), \
             patch('scripts.openmontage_style.read_grades', new=AsyncMock(return_value=self.grades if grades is None else grades)), \
             patch('scripts.openmontage_audio.audio_tracks', new=AsyncMock(return_value=[])):
            return await recovery.inspect_failed(call, self.bind(), self.read)

    async def test_limited_retirement_preserves_unknown_and_claim_and_forbids_old_task(self):
        old = {str(p): p.read_bytes() for p in self.queue.directory.iterdir()}
        claim = (self.job / 'source-color-execution-claim.json').read_bytes()
        first = await self.run_inspect()
        self.assertEqual(self.calls.count(('timeline', 'list')), 2)
        self.assertTrue(first['target_duplicate_absent'])
        self.assertTrue(first['limited_baseline_verified'])
        self.assertFalse(first['full_grade_parameters_verified'])
        self.assertFalse(first['source_timeline_full_state_verified'])
        self.assertNotIn('parent_unchanged', first)
        self.assertEqual(first['recovery_scope'], 'independent_fresh_task')
        second = await self.run_inspect()
        self.assertEqual(first, second)
        self.assertEqual(self.calls, [], 'repeated retired readback must not replay any native action')
        self.assertEqual(old, {str(p): p.read_bytes() for p in self.queue.directory.iterdir()})
        self.assertEqual(claim, (self.job / 'source-color-execution-claim.json').read_bytes())
        self.assertEqual(self.queue._response(self.request)['status'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'independent fresh'):
            recovery.reject_retired_job(self.job)
        from scripts.resolve_internal_bootstrap import load_fresh_plan
        with self.assertRaisesRegex(ValueError, 'already attempted'):
            load_fresh_plan(self.root, self.plan, self.sha)
        from scripts.resolve_source_color_recovery import reject_replay
        with self.assertRaisesRegex(ValueError, 'quarantined'):
            reject_replay(self.job, str(self.prepared_path), self.sha)

    async def test_target_name_exists_blocks(self):
        rows = self.rows + [{'id': 'child', 'name': self.bind()['target_timeline_name'], 'index': 3}]
        with self.assertRaisesRegex(ValueError, 'absent duplicate'):
            await self.run_inspect(lists=[rows], counts=[3])
        self.assertFalse(list(self.job.glob('source-color-preduplicate-retirement-*')))

    async def test_partial_list_is_not_absence_proof(self):
        with self.assertRaisesRegex(ValueError, 'complete timeline'):
            await self.run_inspect(lists=[self.rows[:1]], counts=[2])

    async def test_list_changed_between_reads_blocks(self):
        changed = self.rows + [{'id': 'extra', 'name': 'Extra', 'index': 3}]
        with self.assertRaisesRegex(ValueError, 'list or limited'):
            await self.run_inspect(lists=[self.rows, changed], counts=[2, 3])

    async def test_project_switched_blocks(self):
        with self.assertRaisesRegex(ValueError, 'project context'):
            await self.run_inspect(projects=['project', 'other'])

    async def test_grade_metadata_change_blocks_without_neutral_verifier(self):
        with self.assertRaisesRegex(ValueError, 'baseline changed'):
            await self.run_inspect(grades=[{'changed': True}] * 9)

    def test_forged_old_code_hashes_rejected(self):
        self.manifest['expected_code_hashes'][str(self.root / 'scripts/audited.py')] = '0' * 64
        self.write(self.manifest_path, self.manifest)
        with self.assertRaisesRegex(ValueError, 'audited'):
            self.bind()

    def test_changed_original_artifact_rejected(self):
        Path(self.plan).write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            self.bind()

    def test_unknown_mixed_write_rejected(self):
        self.queue.submit(transport.BUSINESS_TOOL, 'render_final', {'plan_path': self.plan, 'plan_sha256': self.sha})
        with self.assertRaisesRegex(ValueError, 'pending'):
            self.bind()

    def test_completed_mixed_write_rejected(self):
        path = self.queue.directory / ('response-' + self.request['request_id'] + '.json')
        raw = path.read_bytes()
        value = json.loads(raw)
        value.update(status='ok', result={}, error=None)
        self.write(path, value)
        self.queue.submit(transport.BUSINESS_TOOL, 'render_final', {'plan_path': self.plan, 'plan_sha256': self.sha})
        self.queue.process_one(lambda: self.context, lambda *_: {})
        path.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, 'other write'):
            self.bind()

    def test_published_child_rejected(self):
        self.write(self.child / 'assembly-plan.json', {})
        with self.assertRaisesRegex(ValueError, 'published child'):
            self.bind()

    def test_claim_pointer_tamper_rejected(self):
        self.write(self.job / 'source-color-execution-claim.json', {'child_job_id': self.child.name, 'prepared_sha256': '0' * 64})
        with self.assertRaisesRegex(ValueError, 'claim/preparation'):
            self.bind()

    async def test_retirement_tamper_blocks_and_does_not_repair_marker(self):
        result = await self.run_inspect()
        target = recovery._retirement_path(self.bind())
        result['full_grade_parameters_verified'] = True
        self.write(target, result)
        (self.child / 'source-color-quarantine.json').unlink()
        with self.assertRaisesRegex(ValueError, 'invalid limited'):
            await self.run_inspect()
        self.assertFalse((self.child / 'source-color-quarantine.json').exists())

    async def test_retained_export_change_after_readback_blocks_status(self):
        value = await self.run_inspect()
        (self.child / 'original-grade-1/grade.drx').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'invalid limited'):
            recovery.validate_retirement(self.bind(), value, self.read)

    def test_host_only_allows_read_only_recovery_actions(self):
        from scripts import resolve_internal_host as host
        group = host.NATIVE_ACTIONS_BY_BUSINESS['inspect_preduplicate_color']
        self.assertIn('list', group['timeline'])
        for tool, action in [('timeline', 'duplicate'), ('timeline', 'set_current'),
                ('timeline_item_color', 'safe_apply_drx'), ('timeline_item_color', 'add_version'),
                ('project_manager', 'save'), ('gallery_stills', 'grab_and_export')]:
            self.assertNotIn(action, group.get(tool, set()))
        queue = SimpleNamespace(context=self.context, allowlist={transport.BUSINESS_TOOL: ['inspect_live', 'apply_source_color']})
        with patch.object(host, 'verify_business_binding'):
            with self.assertRaisesRegex(host.HostError, 'preduplicate recovery is inspect-only'):
                host.InternalHost(None, None, queue, None, session_sha256='b' * 64,
                    code_guard=lambda: None, business_binding={'mode': recovery.MODE})

    def test_orphan_response_rejected(self):
        self.write(self.queue.directory / ('response-' + '1' * 32 + '.json'), {})
        with self.assertRaisesRegex(ValueError, 'complete envelopes'):
            self.bind()

    async def test_status_unlocks_only_independent_fresh_task_and_checks_retirement(self):
        result = await self.run_inspect()
        folder = self.root / ('work/resolve-connection-' + '2' * 32)
        folder.mkdir()
        with FileQueue.create(folder / 'session', context=self.context,
                allowlist={transport.BUSINESS_TOOL: ['inspect_live']}, max_ttl=1800) as queue:
            connection._new(folder / 'recovery-origin.json', self.origin)
            connection._new(folder / 'console_launcher.py', b'# scratch fixture')
            connection._new(folder / 'connection.json', {'format': connection.FORMAT,
                'session_id': queue.session_id, 'session_sha256': queue.session_sha256,
                'plan_path': self.plan, 'plan_sha256': self.sha,
                'launcher_sha256': hashlib.sha256(b'# scratch fixture').hexdigest()})
            connection._new(self.root / 'work' / transport.CONFIG_FILENAME,
                {'format': 'resolve-internal-transport-1', 'session_directory': str(queue.directory),
                 'session_sha256': queue.session_sha256, 'client_code_sha256': 'b' * 64})
            queue.publish_host_record('started', {'started_at': time.time() - 1, 'expires_at': time.time() + 60})
            queue.submit(transport.BUSINESS_TOOL, 'inspect_live', {'plan_path': self.plan, 'plan_sha256': self.sha})
            queue.process_one(lambda: self.context, lambda *_: result)
            queue.publish_host_record('stopped', {'status': 'request_limit'})
            with patch.object(transport, 'client_code_sha256', return_value='b' * 64):
                status = connection.inspect(self.root)
                self.assertEqual(status['state'], 'verified', status)
                self.assertTrue(status['can_prepare'])
                self.assertEqual(status['recovery_scope'], 'independent_fresh_task')
                with self.assertRaisesRegex(ValueError, '旧 MCP 已停用'):
                    connection.prepare(self.root, self.plan, self.sha)
                from scripts.openmontage_resolve import plan_sha256
                fresh = self.root / ('work/openmontage-app-' + '3' * 32)
                fresh.mkdir()
                plan = {'format': 'openmontage-resolve-assembly-1', 'shots': []}
                sha = plan_sha256(plan)
                plan['plan_sha256'] = sha
                self.write(fresh / 'assembly-plan.json', plan)
                with patch.object(connection, '_runtime', side_effect=RuntimeError('fresh guard passed')):
                    with self.assertRaisesRegex(ValueError, '旧 MCP 已停用'):
                        connection.prepare(self.root, str(fresh / 'assembly-plan.json'), sha)
                (self.child / 'source-color-quarantine.json').write_text('{}')
                rejected = connection.inspect(self.root)
                self.assertEqual(rejected['state'], 'invalid', rejected)
                self.assertFalse(rejected['can_prepare'])

    async def test_duplicate_timeline_ids_are_not_complete_proof(self):
        rows = [self.rows[0], {**self.rows[1], 'id': 'source'}]
        with self.assertRaisesRegex(ValueError, 'complete timeline'):
            await self.run_inspect(lists=[rows])

    async def test_malformed_timeline_id_fails_closed(self):
        rows = [self.rows[0], {**self.rows[1], 'id': []}]
        with self.assertRaisesRegex(ValueError, 'complete timeline'):
            await self.run_inspect(lists=[rows])

    async def test_missing_count_cannot_prove_absence(self):
        with self.assertRaisesRegex(ValueError, 'complete timeline'):
            await self.run_inspect(counts=[None])

    async def test_geometry_change_does_not_create_retirement(self):
        self.geometry[0] = {'transform': {'zoom_x': 2}, 'crop': {}}
        with self.assertRaisesRegex(ValueError, 'baseline changed'):
            await self.run_inspect()
        self.assertFalse(list(self.job.glob('source-color-preduplicate-retirement-*')))

    def test_duplicate_manifest_fields_rejected(self):
        text = self.manifest_path.read_text()
        self.manifest_path.write_text('{"session_id":"forged",' + text[1:])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.bind()

    async def test_partial_retirement_can_only_finish_immutable_markers(self):
        value = await self.run_inspect()
        target = recovery._retirement_path(self.bind())
        before = target.read_bytes()
        (self.job / 'source-color-quarantine.json').unlink()
        (self.child / 'source-color-quarantine.json').unlink()
        again = await self.run_inspect()
        self.assertEqual(self.calls, [])
        self.assertEqual(value, again)
        self.assertEqual(before, target.read_bytes())
        recovery.validate_retirement(self.bind(), value, self.read)

    def test_overlapping_original_operations_rejected(self):
        requests = sorted((self.queue._request(self.queue._read(p.name)) for p in self.queue.directory.glob('request-*.json')),
                          key=lambda r: r['created_at'])
        first, second = requests[:2]
        path = self.queue.directory / ('response-' + first['request_id'] + '.json')
        value = json.loads(path.read_bytes())
        value['completed_at'] = self.queue._started(second)['started_at'] + 0.000001
        self.write(path, value)
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.bind()


class DciPreduplicateTests(PreduplicateTests):
    cut_count = 8
    actions = recovery.DCI_ACTIONS[:-1]

    def test_audited_dci_profile_pins_captured_frames_and_both_preparations(self):
        binding = self.bind()
        self.assertEqual(binding['failed_request_id'], self.request['request_id'])
        self.assertEqual(len([p for p in binding['artifact_sha256'] if '/frames/' in p]), 24)
        self.assertIn(str(self.prepared_path), binding['artifact_sha256'])
        self.assertIn(str(self.job / ('source-color-preparation-' + 'f' * 32 + '.json')),
                      binding['artifact_sha256'])

    def test_first_preparation_other_blocker_rejected(self):
        p = self.job / ('source-color-preparation-' + 'f' * 32 + '.json')
        value = json.loads(p.read_text())
        value['blockers'] = [{'code': 'unknown_source', 'cut_indices': [1]}]
        self.write(p, value)
        with self.assertRaisesRegex(ValueError, 'earlier audited preparation'):
            self.bind()

    async def test_captured_frame_change_invalidates_existing_retirement(self):
        value = await self.run_inspect()
        frame = next(self.job.glob('preview-*/frames/*.png'))
        frame.write_bytes(b'changed pixels')
        with self.assertRaisesRegex(ValueError, 'invalid limited'):
            recovery.validate_retirement(self.bind(), value, self.read)

    def test_exact_cut_count_cannot_adopt_shorter_plan(self):
        self.plan_value['shots'].pop()
        with self.assertRaisesRegex(ValueError, 'exact complete'):
            self.bind()
