"""Adversarial boundaries of the read-only recovered timeline attachment."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts.resolve_production_actions import ProductionActionError
from scripts.resolve_production_backend import OfficialProductionBackend, execute_official_business
from scripts.resolve_capture_backend import OfficialCaptureBackend
from scripts.resolve_recovered_timeline_backend import (RecoveredTimelineBackend,
    RecoveredGradeCheckpointBackend, RecoveredSourceClockBackend, RecoveredCaptureBackend,
    capture_recovered_timeline, validate_recovered_capture_publication,
    bind_recovered_capture_for_review, check_recovered_capture_for_review, RecoveredReviewBackend,
    validate_published_recovered_review, commit_recovered_picture, validate_recovered_review_observations)
from scripts.resolve_backend import canonical
from scripts.resolve_task_backend import OFFICIAL


class RecoveredAttachmentTests(unittest.IsolatedAsyncioTestCase):
    def test_recovered_observations_require_exact_frames_and_color_flags(self):
        frames = [{'path': f'/frame-{i}.png', 'record_frame': i, 'cut_index': 1} for i in range(3)]
        observations = [{'path': f['path'], 'observation': 'visible frame', 'orientation_correct': True,
                         'mirror_checked': True, 'framing_acceptable': True, 'color_acceptable': True} for f in frames]
        checked = {'review_method': 'explicit_frame_observations', 'source_color_review': 'explicit_frame_observations',
                   'candidates': [{'timeline_item_id': 'item', 'frame_observations': observations,
                       'frames': [{'absolute_path': f['path'], 'record_frame': f['record_frame']} for f in frames]}]}
        capture = {'frames': frames}; receipt = {'timeline_items': [{'id': 'item'}]}
        validate_recovered_review_observations(capture, checked, receipt)
        observations[1]['color_acceptable'] = False
        with self.assertRaisesRegex(ValueError, 'complete explicit observation'):
            validate_recovered_review_observations(capture, checked, receipt)
        observations[1]['color_acceptable'] = True
        checked['candidates'][0]['frames'][1]['absolute_path'] = '/other.png'
        with self.assertRaisesRegex(ValueError, 'frame identities'):
            validate_recovered_review_observations(capture, checked, receipt)

    async def test_official_dispatch_selects_validated_color_and_never_falls_back_for_unknown_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); receipt = root / 'resolve-receipt.json'
            receipt.write_text(json.dumps({'source_color_variant': {'publication_kind': 'checkpoint_recovery'}})); receipt.chmod(0o600)
            base = {'plan_path': str(root / 'assembly-plan.json'), 'plan_sha256': 'a' * 64}
            with patch('scripts.resolve_task_backend._has_backend_marker', return_value=True), \
                 patch('scripts.resolve_production_backend.task_backend', return_value={'backend': OFFICIAL}), \
                 patch('scripts.openmontage_preview.load_job', return_value=(root,{},{})), \
                 patch('scripts.resolve_color_lineage.bind_color_lineage') as bind, \
                 patch('scripts.resolve_recovered_timeline_backend.inspect_recovered_timeline', new_callable=AsyncMock, return_value={'inspection': True}) as inspect, \
                 patch('scripts.resolve_recovered_timeline_backend.capture_recovered_timeline', new_callable=AsyncMock, return_value={'recovered': True}) as capture, \
                 patch('scripts.resolve_music_backend.apply_recovered_music', new_callable=AsyncMock, return_value={'music': True}) as music, \
                 patch('scripts.resolve_recovered_timeline_backend.commit_recovered_picture', new_callable=AsyncMock, return_value={'review': True}) as review:
                self.assertEqual(await execute_official_business(root, 'inspect_live', base), {'inspection': True})
                self.assertEqual(await execute_official_business(root, 'capture_picture', base), {'recovered': True})
                args = {**base, 'reviews': [], 'ai_report_path': None}
                self.assertEqual(await execute_official_business(root, 'commit_picture_review', args), {'review': True})
                music_args = {**base, 'music_receipt_path': str(root / 'music.json')}
                self.assertEqual(await execute_official_business(root, 'apply_music', music_args), {'music': True})
                inspect.assert_awaited_once(); capture.assert_awaited_once(); review.assert_awaited_once(); music.assert_awaited_once()
                receipt.write_text(json.dumps({'source_color_variant': {'parent_job_id': 'ordinary'}})); receipt.chmod(0o600)
                self.assertEqual(await execute_official_business(root, 'capture_picture', base), {'recovered': True})
                self.assertEqual(await execute_official_business(root, 'inspect_live', base), {'inspection': True})
                self.assertEqual(await execute_official_business(root, 'commit_picture_review', args), {'review': True})
                receipt.write_text(json.dumps({'source_color_variant': {'publication_kind': 'other'}})); receipt.chmod(0o600)
                bind.side_effect=ValueError('unknown color lineage')
                with patch('scripts.resolve_capture_backend.capture_official_timeline', new_callable=AsyncMock) as plain:
                    with self.assertRaisesRegex(ValueError,'unknown color lineage'):
                        await execute_official_business(root,'capture_picture',base)
                    plain.assert_not_called()
                receipt.write_text('{}'); receipt.chmod(0o600)
                with patch('scripts.resolve_capture_backend.capture_official_timeline',new_callable=AsyncMock,return_value={'plain':True}) as plain:
                    self.assertEqual(await execute_official_business(root,'capture_picture',base),{'plain':True})
                    plain.assert_awaited_once()

    async def test_recovered_review_entrypoint_runs_guarded_stages_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); journal = root / 'journal'; journal.mkdir()
            path = root / 'picture.json'; path.write_text('{}'); path.chmod(0o600)
            result = {'status': 'picture_checked', 'receipt_path': str(path), 'final_film': False}
            sequence = []
            class Backend:
                client = object(); expected_context = {'project_id': 'project', 'timeline_id': 'child'}
                directory = journal; sequence = 3
                async def __aenter__(self): sequence.append('enter'); return self
                async def __aexit__(self, *args):
                    sequence.append('exit'); (journal / 'retired-authority.json').write_text('{}')
                async def _snapshot(self): sequence.append('snapshot'); return {'snapshot': True}
                def _assert_live(self, snapshot): sequence.append('assert')
                async def prepare_review(self): sequence.append('prepare')
                async def before_review_publish(self, *args): pass
                async def verify_review_publication(self, value): sequence.append('verify'); self.result = value
            backend = Backend()
            async def execute(instance, workspace, action, params, *, picture_review_guard):
                sequence.append('business'); self.assertEqual(picture_review_guard, backend.before_review_publish)
                return result
            async def identity(*args):
                return {'identity': backend.expected_context, 'database_type': 'Disk', 'resolve_version': '21.1.0'}
            def validate(*args): sequence.append('validate')
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredReviewBackend', return_value=backend), \
                 patch('scripts.resolve_official_actions.OfficialActions', return_value=identity), \
                 patch('scripts.resolve_internal_transport.execute_business_with_call', side_effect=execute), \
                 patch('scripts.resolve_recovered_timeline_backend.validate_published_recovered_review', side_effect=validate):
                output = await commit_recovered_picture(root, {'plan_path': 'plan', 'plan_sha256': 'digest'})
            self.assertEqual(output, result)
            self.assertEqual(sequence, ['enter', 'snapshot', 'assert', 'prepare', 'business', 'verify', 'exit', 'validate'])

    def test_picture_consumer_uses_common_validator_for_all_color_variants(self):
        from scripts.openmontage_preview import checked_picture
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); job = root / 'work' / 'job'; job.mkdir(parents=True)
            path = job / ('picture-check-' + 'a' * 32 + '.json')
            path.write_text(json.dumps({'official_review': {'format': 'fixture'}}))
            receipt = {'openmontage_plan_sha256': 'digest', 'picture_check_receipt': str(path),
                       'source_color_variant': {'publication_kind': 'checkpoint_recovery'}}
            with patch('scripts.resolve_recovered_timeline_backend.validate_published_recovered_review', side_effect=ValueError('recovered validator')) as recovered, \
                 patch('scripts.resolve_picture_backend.validate_published_review', side_effect=ValueError('plain validator')) as plain:
                with self.assertRaisesRegex(ValueError, 'recovered validator'): checked_picture(job, receipt)
                recovered.assert_called_once(); plain.assert_not_called()
                receipt['source_color_variant'] = {'publication_kind': 'other'}
                with self.assertRaisesRegex(ValueError, 'recovered validator'): checked_picture(job, receipt)
                plain.assert_not_called()
                receipt['source_color_variant']={'parent_job_id':'ordinary'}
                with self.assertRaisesRegex(ValueError,'recovered validator'):checked_picture(job,receipt)
                plain.assert_not_called()

    async def test_recovered_review_closed_ledger_accepts_then_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve(); job = workspace / 'job'; job.mkdir()
            journal = job / ('native-official-recovered-review-' + 'a' * 32); journal.mkdir()
            clock_dir = job / 'live-source-clock-evidence'; clock_dir.mkdir()
            context = {'project_id': 'project', 'timeline_id': 'child'}; snapshot = {'context': context}
            backend = SimpleNamespace(job=job, anchors={}, expected_context=context, work_id='child',
                receipt={'shots': [{}], 'timeline_items': [{'id': 'item'}]}, grade_inputs={},
                _assert_live=lambda value: None, _check_anchors=lambda: None,_bind_environment=lambda:None)
            digest = 'digest'; ledger = {}
            def write(path, value):
                path.write_text(json.dumps(value)); path.chmod(0o600)
            def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
            capture_path = job / 'capture.json'
            frame_rows = [{'path': str(job / f'frame-{i}.png'), 'record_frame': i, 'cut_index': 1} for i in range(3)]
            write(capture_path, {'frames': frame_rows})
            capture = {'capture_proof': {'receipt_path': str(capture_path)}, 'anchors': {str(capture_path): 'capture-sha'},
                       'picture_approved': False}
            proof = {'format': 'montage-recovered-picture-review-1', 'journal_directory': str(journal),
                     'capture_receipt_sha256': 'capture-sha'}
            observations = [{'path': row['path'], 'observation': 'visible test frame', 'orientation_correct': True,
                             'mirror_checked': True, 'framing_acceptable': True, 'color_acceptable': True} for row in frame_rows]
            checked = {'plan_sha256': digest, 'timeline_id': 'child', 'status': 'repaired_frames_verified',
                       'candidate_count': 1, 'review_method': 'explicit_frame_observations',
                       'source_color_review': 'explicit_frame_observations', 'candidates': [{'timeline_item_id': 'item',
                       'frames': [{'absolute_path': row['path'], 'record_frame': row['record_frame']} for row in frame_rows],
                       'frame_observations': observations}]}
            receipt = job / ('picture-check-' + 'b' * 32 + '.json')
            pointer = job / 'picture-check-current.json'
            binding = {'backend': OFFICIAL, 'purpose': 'prepare_recovered_picture_review',
                       'job_id': job.name, 'plan_sha256': digest}
            write(journal / 'binding.json', binding)
            write(journal / 'retired-authority.json', {'job_id': job.name, 'plan_sha256': digest,
                                                        'journal_directory': str(journal)})
            grade_proof = {'all_grade_bodies_match': True}
            for name in ('checkpoint-proof.json', 'after-review-grade-proof.json'):
                path = journal / name; write(path, grade_proof); ledger[str(path)] = sha(path)
            grade1 = journal / 'CurrentGradeReadback.drp'; grade1.write_bytes(b'grade1')
            grade2 = journal / 'AfterReviewGradeReadback.drp'; grade2.write_bytes(b'grade2')
            clock = clock_dir / 'clock.fcpxml'; clock.write_bytes(b'clock')
            for index, (tool, action, artifact_path) in enumerate((
                    ('project_manager', 'export_recovery_project', grade1), ('timeline', 'export', clock),
                    ('project_manager', 'export_recovery_project', grade2)), 1):
                prefix = f'operation-{index:04d}'; artifact = {'path': str(artifact_path), 'sha256': sha(artifact_path)}
                if index == 2: artifact['format'] = 'fcpxml'
                else: artifact['grade_proof_sha256'] = ledger[str(journal / ('checkpoint-proof.json' if index == 1 else 'after-review-grade-proof.json'))]
                ledger[str(artifact_path)] = artifact['sha256']
                intent = {**binding, 'operation_id': prefix, 'expected_context': context, 'tool': tool,
                          'action': action, 'preflight': snapshot}
                authority = {'operation_id': prefix, 'job_id': job.name, 'plan_sha256': digest,
                             'journal_directory': str(journal)}
                observed = {'value': {'success': True}, 'snapshot': snapshot}
                done = {**intent, 'status': 'verified', 'value': observed['value'], 'readback': snapshot, 'artifact': artifact}
                for suffix, value in (('prepared', intent), ('dispatched', intent), ('observed', observed),
                                      ('verified', done), ('authority', authority)):
                    path = journal / f'{prefix}.{suffix}.json'; write(path, value); ledger[str(path)] = sha(path)
            clock_receipt = journal / 'source-clock-proof.json'
            write(clock_receipt, {'format': 'montage-recovered-source-clock-1', 'job_id': job.name,
                'plan_sha256': digest, 'timeline_id': 'child', 'picture_approved': False,
                'grade_checkpoint_sha256': sha(grade1), 'ranges': [{}],
                'clock': {'xml_path': str(clock), 'xml_sha256': sha(clock)}})
            producer = object.__new__(RecoveredReviewBackend)
            producer.job = job; producer.directory = journal; producer.digest = digest; producer.work_id = 'child'
            producer.receipt = backend.receipt; producer.anchors = {}; producer.expected_context = context
            producer.review_capture_binding = capture; producer.expected_review_publication = None
            producer.verified_clock_receipt = {'path': str(clock_receipt), 'sha256': sha(clock_receipt)}
            producer.binding = binding; producer.metadata = snapshot; producer.sequence = 3; producer.clock_exports = 1
            producer.grade_proof = grade_proof; producer.final_review_grade_proof = grade_proof
            producer._check_fresh_grade = lambda: None; producer._check_review_clock = lambda: None
            producer._check_anchors = lambda: None; producer._assert_live = lambda value: None
            producer._snapshot = AsyncMock(return_value=snapshot); producer.verify_final_review_grade = AsyncMock()
            self.assertEqual(await producer.before_review_publish(receipt, checked), proof)
            published_checked = {**checked, 'official_review': proof}; write(receipt, published_checked)
            write(pointer, {'plan_sha256': digest, 'receipt_path': str(receipt)})
            result = {'status': 'picture_checked', 'receipt_path': str(receipt), 'final_film': False}
            await producer.verify_review_publication(result)
            write(journal / 'business-result.json', {'status': 'picture_checked', 'plan_sha256': digest,
                                                     'result': result, 'native_operations': 3})
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend', return_value=backend), \
                 patch('scripts.resolve_color_review_binding.check_color_capture_for_review'), \
                 patch('scripts.resolve_color_checkpoint.verify_color_checkpoint', return_value=grade_proof):
                validate_published_recovered_review(workspace, 'plan', digest, receipt, published_checked)
                extra = journal / 'operation-0004.dispatched.json'; write(extra, {})
                with self.assertRaisesRegex(ValueError, 'extra records'):
                    validate_published_recovered_review(workspace, 'plan', digest, receipt, published_checked)
                extra.unlink()
                clock.write_bytes(b'tampered')
                with self.assertRaisesRegex(ValueError, 'native artifact changed'):
                    validate_published_recovered_review(workspace, 'plan', digest, receipt, published_checked)

    def test_recovered_review_validator_rejects_plain_official_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); receipt = job / ('picture-check-' + 'a' * 32 + '.json')
            checked = {'official_review': {'format': 'montage-official-picture-review-1',
                'journal_directory': str(job), 'capture_receipt_sha256': 'hash'}}
            receipt.write_text(json.dumps(checked)); receipt.chmod(0o600)
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend') as backend:
                backend.return_value.job = job
                with self.assertRaisesRegex(ValueError, 'receipt or proof is invalid'):
                    validate_published_recovered_review(job, 'plan', 'digest', receipt, checked)

    async def test_review_closure_rejects_changed_ledger_without_writing_verified_record(self):
        backend = object.__new__(RecoveredReviewBackend)
        with tempfile.TemporaryDirectory() as directory:
            backend.job = Path(directory).resolve(); backend.directory = backend.job / 'journal'; backend.directory.mkdir()
            backend.digest = 'digest'; backend.anchors = {}; backend.review_capture_binding = {'capture': 'bound'}
            backend.verified_clock_receipt = {'path': '/clock', 'sha256': 'hash'}
            backend.expected_review_publication = {'status': 'fixture'}; backend.metadata = {'state': 'stable'}
            backend._check_fresh_grade = lambda: None; backend._check_review_clock = lambda: None
            backend._check_anchors = lambda: None; backend._assert_live = lambda snapshot: None
            backend._snapshot = AsyncMock(return_value=backend.metadata)
            receipt = backend.job / ('picture-check-' + 'a' * 32 + '.json')
            pointer = backend.job / 'picture-check-current.json'; ledger = backend.directory / 'operation.json'
            def write(path, value):
                path.write_text(json.dumps(value)); path.chmod(0o600)
            write(receipt, backend.expected_review_publication)
            write(pointer, {'plan_sha256': 'digest', 'receipt_path': str(receipt)})
            write(ledger, {'before': True}); old_hash = hashlib.sha256(ledger.read_bytes()).hexdigest()
            prepared = {'checked': backend.expected_review_publication, 'receipt_path': str(receipt),
                'plan_sha256': 'digest', 'capture_binding': backend.review_capture_binding,
                'source_clock_receipt': backend.verified_clock_receipt,
                'source_anchors_sha256': hashlib.sha256(canonical({})).hexdigest(),
                'native_ledger': {str(ledger): old_hash}, 'native_snapshot': backend.metadata}
            write(backend.directory / 'publication.prepared.json', prepared)
            write(ledger, {'tampered': True})
            result = {'status': 'picture_checked', 'receipt_path': str(receipt), 'final_film': False}
            with self.assertRaisesRegex(ValueError, 'operation evidence changed'):
                await backend.verify_review_publication(result)
            self.assertFalse((backend.directory / 'publication.verified.json').exists())

    async def test_recovered_review_guard_rejects_changed_native_state_before_final_export(self):
        backend = object.__new__(RecoveredReviewBackend)
        with tempfile.TemporaryDirectory() as directory:
            backend.job = Path(directory).resolve(); backend.digest = 'digest'; backend.work_id = 'child'
            backend.receipt = {'shots': [{}]}; backend.metadata = {'state': 'before'}
            backend.expected_review_publication = None
            capture_path = backend.job / 'capture.json'; capture_path.write_text('{}'); capture_path.chmod(0o600)
            backend.review_capture_binding = {'capture_proof': {'receipt_path': str(capture_path)}}
            backend._check_fresh_grade = lambda: None; backend._check_review_clock = lambda: None
            backend._check_anchors = lambda: None; backend._assert_live = lambda snapshot: None
            backend._snapshot = AsyncMock(return_value={'state': 'changed'})
            backend.verify_final_review_grade = AsyncMock()
            checked = {'plan_sha256': 'digest', 'timeline_id': 'child', 'status': 'repaired_frames_verified',
                       'candidate_count': 1, 'candidates': [{}]}
            target = backend.job / ('picture-check-' + 'a' * 32 + '.json')
            with patch('scripts.resolve_recovered_timeline_backend.validate_recovered_review_observations'):
                with self.assertRaisesRegex(ValueError, 'picture changed'):
                    await backend.before_review_publish(target, checked)
            backend.verify_final_review_grade.assert_not_awaited()
            self.assertFalse(target.exists())

    async def test_recovered_review_preparation_requires_fresh_grade_and_clock(self):
        backend = object.__new__(RecoveredReviewBackend)
        backend.context = backend.expected_context = {'project_id': 'project', 'timeline_id': 'child'}
        backend.metadata = {'view': 'fixture'}; backend.lease = object(); backend.unknown = False
        backend.sequence = 0; backend.review_capture_binding = {'picture_approved': False}
        backend.grade_proof = {'checkpoint_sha256': 'grade'}
        backend.verified_clock_receipt = {'path': '/clock', 'sha256': 'clock'}
        backend._assert_live = lambda snapshot: None; backend._check_anchors = lambda: None
        backend._check_fresh_grade = lambda: None; backend._check_review_clock = lambda: None
        backend.export_grade_checkpoint = AsyncMock()
        backend.verify_source_clock = AsyncMock(return_value={'status': 'recovered_source_clock_verified'})
        result = await backend.prepare_review()
        self.assertFalse(result['picture_approved'])
        backend.export_grade_checkpoint.assert_awaited_once()
        backend.verify_source_clock.assert_awaited_once()
        backend.verified_clock_receipt = None
        with self.assertRaisesRegex(ValueError, 'source clock is not verified'):
            await backend.prepare_review()
        backend.lease = None
        with self.assertRaisesRegex(ValueError, 'fresh, current native lease'):
            await backend.prepare_review()

    def test_final_review_grade_rejects_other_target_or_second_export(self):
        backend = object.__new__(RecoveredReviewBackend)
        with tempfile.TemporaryDirectory() as directory:
            backend.directory = Path(directory).resolve(); backend.metadata = {'view': 'fixture'}
            backend.receipt = {'project': {'name': 'project'}}; backend.owned_project_id = 'id'
            backend.final_review_grade_intent = {'name': 'project', 'expected_project_id': 'id',
                'path': str(backend.directory / 'AfterReviewGradeReadback.drp')}
            backend.final_review_grade_proof = None; backend.clock_exports = 2; backend.source_stamps = {}
            backend._check_fresh_grade = lambda: None; backend._check_review_clock = lambda: None
            backend._check_anchors = lambda: None; backend._assert_live = lambda snapshot: None
            backend._validate('project_manager', 'export_recovery_project', backend.final_review_grade_intent,
                              backend.metadata)
            wrong = dict(backend.final_review_grade_intent, path=str(backend.directory / 'other.drp'))
            with self.assertRaisesRegex(ValueError, 'one bound review'):
                backend._validate('project_manager', 'export_recovery_project', wrong, backend.metadata)
            backend.final_review_grade_proof = {'all_grade_bodies_match': True}
            with self.assertRaisesRegex(ValueError, 'one bound review'):
                backend._validate('project_manager', 'export_recovery_project', backend.final_review_grade_intent,
                                  backend.metadata)

    def test_recovered_review_binding_rechecks_capture_bytes_and_never_approves(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); preview = job / 'preview-test'; frames = preview / 'frames'
            frames.mkdir(parents=True); frame = frames / 'frame.png'; frame.write_bytes(b'frame')
            receipt = preview / 'operation.json'; receipt.write_text(json.dumps({'frames': [{'path': str(frame)}]}))
            pointer = job / 'preview-current.json'; pointer.write_text('{}')
            proof = {'receipt_path': str(receipt), 'frame_count': 1, 'picture_approved': False}
            with patch('scripts.resolve_recovered_timeline_backend.validate_recovered_capture_publication', return_value=proof):
                binding = bind_recovered_capture_for_review(job, 'digest')
                self.assertFalse(binding['picture_approved'])
                check_recovered_capture_for_review(job, 'digest', binding)
                frame.write_bytes(b'different frame')
                with self.assertRaisesRegex(ValueError, 'changed during picture review'):
                    check_recovered_capture_for_review(job, 'digest', binding)

    def test_failed_capture_task_cannot_be_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            def init(instance, workspace, plan_path, digest):
                instance.job = job;instance.sources={};instance.anchors={}
            with patch.object(OfficialCaptureBackend, '__init__', init):
                RecoveredCaptureBackend(job, 'plan', 'digest')
                journal = job / 'native-official-capture-test'
                journal.mkdir()
                unknown = journal / 'operation-0005.unknown.json'
                unknown.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'no replay'):
                    RecoveredCaptureBackend(job, 'plan', 'digest')
                unknown.unlink()
                (job / 'recovered-capture-failure.json').write_text('{}')
                with self.assertRaisesRegex(ValueError, 'no replay'):
                    RecoveredCaptureBackend(job, 'plan', 'digest')

    def setUp(self):
        self.workspace = Path('/workspace')
        self.job = self.workspace / 'work' / ('openmontage-app-' + 'a' * 32)
        self.plan_path = self.job / 'assembly-plan.json'
        self.plan = {'shots': [{'source_path': '/media/a', 'source_sha256': 'a' * 64}]}
        self.roles = {'source': 'source', 'parent': 'parent', 'child': 'child'}
        self.receipt = {'project': {'id': 'project'}, 'source_timeline': {'id': 'parent'},
                        'working_timeline': {'id': 'child'}}
        self.snapshot = {'context': {'project_id': 'project', 'timeline_id': 'child'},
            'project': {'id': 'project'}, 'rendering': False,
            'view': {'page': 'edit', 'timecode': '01:00:00:00'},
            'timelines': [{'id': 'source'}, {'id': 'parent'}, {'id': 'child'}],
            'structure': {'id': 'child'}, 'settings': {}, 'inspection': {},
            'grades': {'clip': {'version': 'expected'}}, 'gallery': {}, 'source_color': {},
            'inventory': {'media_pool_id': 'pool', 'clips': [
                {'file_path': '/media/a', 'id': 'media', 'fps': 24, 'frames': 240}]}}
        self.binding = {'format': 'montage-recovered-color-child-binding-1', 'job_id': self.job.name,
            'context': self.snapshot['context'], 'baseline': self.snapshot,
            'source_baseline': {'structure': {'id': 'parent'}}, 'registered_timeline_ids': self.roles,
            'anchors': {}, 'sources': {'/media/a': 'a' * 64},
            'visual_verified': False, 'write_authorized': False, 'current_live_verified': False}

    def backend(self, binding=None, receipt=None):
        def init(instance, workspace, plan_path, digest):
            instance.workspace = self.workspace; instance.job = self.job; instance.plan_path = self.plan_path
            instance.plan = copy.deepcopy(self.plan); instance.digest = digest
            instance.sources = {'/media/a': 'a' * 64}; instance.media = {}; instance.context = None
        with patch.object(OfficialProductionBackend, '__init__', init), \
             patch('scripts.resolve_recovered_timeline_backend.load_job', return_value=(self.job, self.plan, receipt or self.receipt)), \
             patch('scripts.resolve_color_lineage.bind_color_lineage', return_value=copy.deepcopy(binding or self.binding)):
            return RecoveredTimelineBackend(self.workspace, str(self.plan_path), 'b' * 64)

    def test_recovered_child_binds_three_roles_and_all_snapshot_capabilities(self):
        backend = self.backend()
        self.assertEqual(backend.work_id, 'child')
        self.assertEqual(backend.source_id, 'parent')
        self.assertEqual(backend._snapshot_params(), {'full': True, 'inspection': True,
            'view': True, 'source_color': True, 'grades': True, 'gallery': True})
        changed_view = copy.deepcopy(self.snapshot)
        changed_view['view'] = {'page': 'color', 'timecode': '01:00:05:00'}
        backend._assert_live(changed_view)

    def test_stale_child_grade_project_and_timeline_are_rejected(self):
        backend = self.backend()
        cases = []
        value = copy.deepcopy(self.snapshot); value['grades']['clip']['version'] = 'other'; cases.append(value)
        value = copy.deepcopy(self.snapshot); value['context']['timeline_id'] = 'parent'; cases.append(value)
        value = copy.deepcopy(self.snapshot); value['timelines'].append({'id': 'extra'}); cases.append(value)
        value = copy.deepcopy(self.snapshot); value['inventory']['clips'][0]['id'] = 'different'; cases.append(value)
        value = copy.deepcopy(self.snapshot); value['view'] = {'page': 'unknown', 'timecode': 'x'}; cases.append(value)
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError): backend._assert_live(value)

    def test_untrusted_or_mismatched_binding_is_rejected(self):
        for field in ('write_authorized', 'visual_verified', 'current_live_verified'):
            value = copy.deepcopy(self.binding); value[field] = True
            with self.subTest(field=field), self.assertRaises(ValueError): self.backend(value)
        value = copy.deepcopy(self.binding); value['registered_timeline_ids']['source'] = 'child'
        with self.assertRaises(ValueError): self.backend(value)
        receipt = copy.deepcopy(self.receipt); receipt['working_timeline']['id'] = 'parent'
        with self.assertRaises(ValueError): self.backend(receipt=receipt)

    async def test_all_native_writes_remain_unavailable(self):
        backend = self.backend()
        for action in [('timeline', 'export'), ('timeline_item_color', 'apply_bound_drx')]:
            with self.subTest(action=action), self.assertRaises(ProductionActionError):
                await backend._write(*action, {})

    def test_grade_inputs_come_from_bound_proof_and_exact_child_items(self):
        backend = self.backend()
        backend.receipt['timeline_items'] = [{'id': 'clip'}]
        backend.baseline['grades']['clip'] = {'item': {'versions': {'current':
            {'versionName': 'verified', 'versionType': 0}}}}
        backend.anchors = {'/work/before.drp': '1'*64, '/work/grade.drx': '2'*64}
        proof = {'project_id': 'project', 'timeline_ids': self.roles, 'all_grade_bodies_match': True,
            'input_sha256': dict(backend.anchors), 'original_backup_sha256': '1'*64,
            'grade_bindings': [{'timeline_item_id': 'clip', 'grade_export_sha256': '2'*64}]}
        inputs = RecoveredGradeCheckpointBackend._grade_inputs(backend, proof)
        self.assertEqual(inputs['expected_items'], ['clip'])
        self.assertEqual(inputs['grade_exports'][0]['path'], '/work/grade.drx')
        for change in (
            lambda p: p.update(project_id='other'),
            lambda p: p['grade_bindings'][0].update(timeline_item_id='other'),
            lambda p: p['grade_bindings'][0].update(grade_export_sha256='3'*64),
            lambda p: p.update(all_grade_bodies_match=False),
        ):
            wrong = copy.deepcopy(proof); change(wrong)
            with self.assertRaises(ValueError): RecoveredGradeCheckpointBackend._grade_inputs(backend, wrong)

    def test_grade_export_requires_one_exact_scoped_intent_and_native_ack(self):
        original = self.backend()
        backend = object.__new__(RecoveredGradeCheckpointBackend);backend.__dict__.update(original.__dict__)
        with tempfile.TemporaryDirectory() as directory:
            backend.directory = Path(directory).resolve();backend.metadata = copy.deepcopy(self.snapshot)
            backend.source_stamps = {};backend.sequence = 0
            backend.receipt['project']['name'] = 'owned project'
            backend.export_intent = {'name': 'owned project',
                'path': str(backend.directory/'CurrentGradeReadback.drp'), 'expected_project_id': 'project'}
            with patch.object(backend, '_check_anchors'):
                RecoveredGradeCheckpointBackend._validate(backend, 'project_manager', 'export_recovery_project',
                                                           backend.export_intent, backend.metadata)
                wrong = dict(backend.export_intent, path=str(backend.directory/'other.drp'))
                with self.assertRaises(ValueError):
                    RecoveredGradeCheckpointBackend._validate(backend, 'project_manager', 'export_recovery_project',
                                                               wrong, backend.metadata)
                with self.assertRaises(ProductionActionError):
                    RecoveredGradeCheckpointBackend._validate(backend, 'timeline', 'export', {}, backend.metadata)
                with self.assertRaises(ValueError):
                    RecoveredGradeCheckpointBackend._verify(backend, 'project_manager', 'export_recovery_project',
                        backend.export_intent, {'success': True}, backend.metadata, backend.metadata)

    def test_clock_requires_the_current_lease_and_exact_grade_ledger(self):
        original = self.backend()
        backend = object.__new__(RecoveredSourceClockBackend); backend.__dict__.update(original.__dict__)
        backend.directory = Path('/workspace/work/journal'); backend.context = backend.expected_context
        backend.lease = object(); backend.unknown = False; backend.sequence = 1
        backend.binding = {'client_code_sha256': 'code'}
        backend.grade_proof = {'all_grade_bodies_match': True}
        checkpoint = backend.directory/'CurrentGradeReadback.drp'
        proof_path = backend.directory/'checkpoint-proof.json'
        operation = {'status':'verified','tool':'project_manager','action':'export_recovery_project',
            'job_id':backend.job.name,'plan_sha256':backend.digest,'expected_context':backend.expected_context,
            'preflight':{'snapshot':'same'},'readback':{'snapshot':'same'},'client_code_sha256':'code',
            'artifact':{'path':str(checkpoint),'sha256':'checkpoint','grade_proof_sha256':'proof'}}
        authority = {'operation_id':'operation-0001','job_id':backend.job.name,
                     'plan_sha256':backend.digest,'journal_directory':str(backend.directory)}
        def read(path, *args):
            return {'operation-0001.verified.json':operation,'operation-0001.authority.json':authority,
                    'checkpoint-proof.json':backend.grade_proof}[Path(path).name]
        def sha(path):return {str(checkpoint):'checkpoint',str(proof_path):'proof'}[str(path)]
        with patch('scripts.resolve_recovered_timeline_backend._read', side_effect=read), \
             patch('scripts.resolve_recovered_timeline_backend._sha', side_effect=sha):
            backend._check_fresh_grade()
            backend.lease = None
            with self.assertRaises(ValueError):backend._check_fresh_grade()
            backend.lease = object();operation['artifact']['grade_proof_sha256']='changed'
            with self.assertRaises(ValueError):backend._check_fresh_grade()
            operation['artifact']['grade_proof_sha256']='proof';operation['readback']={'snapshot':'changed'}
            with self.assertRaises(ValueError):backend._check_fresh_grade()

    async def test_clock_backend_never_dispatches_other_mutations(self):
        backend = object.__new__(RecoveredSourceClockBackend)
        with self.assertRaises(ProductionActionError):
            await backend._write('timeline_item_color', 'apply_bound_drx', {})

    async def test_bound_grade_metadata_reads_do_not_allow_other_track(self):
        backend = self.backend(); backend.context = backend.expected_context; backend.unknown = False
        backend.metadata = copy.deepcopy(self.snapshot)
        backend.metadata['source_color'] = {'timeline_settings': {'useCustomSettings': '0'}}
        backend.metadata['structure']['tracks'] = {'video': {'tracks': [{'items': [{'timeline_item_id':'clip'}]}]}}
        custom = await backend('timeline', 'get_setting', {'name':'useCustomSettings'})
        self.assertEqual(custom, {'settings':'0'})
        params = {'track_type':'video','track_index':1,'item_index':0,'max_nodes':64}
        self.assertEqual(await backend('timeline_item_color','grade_boundary_report',params),
                         backend.metadata['grades']['clip'])
        with self.assertRaises(ProductionActionError):
            await backend('timeline_item_color','grade_boundary_report',dict(params,track_type='audio'))

    def test_clock_rejects_wrong_format_and_more_than_three_exports(self):
        backend = object.__new__(RecoveredSourceClockBackend)
        backend.clock_exports = 0
        with patch.object(backend, '_check_fresh_grade'):
            with self.assertRaises(ValueError):
                backend._validate('timeline', 'export', {'path':'/tmp/a','format':'xml'}, {})
            backend.clock_exports = 3
            with self.assertRaisesRegex(ValueError, 'limit'):
                backend._validate('timeline', 'export', {'path':'/tmp/a','format':'fcpxml'}, {})
            with self.assertRaises(ProductionActionError):
                backend._validate('timeline_item_color', 'apply_bound_drx', {}, {})

    def test_capture_cannot_validate_a_frame_without_fresh_grade(self):
        backend = object.__new__(RecoveredCaptureBackend);backend.final_grade_intent = None
        with patch.object(backend, '_check_fresh_grade', side_effect=ValueError('fresh grade required')):
            with self.assertRaisesRegex(ValueError, 'fresh grade'):
                backend._validate('timeline', 'capture_frame', {}, {})
            with patch.object(RecoveredGradeCheckpointBackend, '_validate', return_value='initial grade'):
                self.assertEqual(backend._validate('project_manager', 'export_recovery_project', {}, {}),
                                 'initial grade')

    def test_capture_also_requires_a_verified_clock_in_the_same_session(self):
        backend = object.__new__(RecoveredCaptureBackend);backend.verified_clock_receipt = None
        with patch.object(backend, '_check_fresh_grade'):
            with self.assertRaisesRegex(ValueError, 'source clock'):
                backend._validate('timeline', 'capture_frame', {}, {})

    def test_frame_publication_binding_detects_tampering_and_wrong_target(self):
        backend = object.__new__(RecoveredCaptureBackend)
        with tempfile.TemporaryDirectory() as directory:
            backend.job = Path(directory).resolve();backend.directory = backend.job/'journal';backend.directory.mkdir()
            backend.capture_output = backend.job/'preview'/'frames';backend.capture_output.mkdir(parents=True)
            backend.digest = 'd'*64;backend.expected_context = {'project_id':'project','timeline_id':'child'}
            backend.receipt = {'shots':[{}]};backend.sequence = 3
            frames = []
            for index in range(1,4):
                path = backend.capture_output/f'{index}.png';path.write_bytes(f'frame-{index}'.encode())
                sha = hashlib.sha256(path.read_bytes()).hexdigest();prefix=f'operation-{index:04d}'
                params = {'path':str(path),'record_frame':index,'timeline_item_id':'item'}
                record = {'status':'verified','tool':'timeline','action':'capture_frame','job_id':backend.job.name,
                    'plan_sha256':backend.digest,'expected_context':backend.expected_context,
                    'preflight':{'same':True},'readback':{'same':True},'params':params,
                    'artifact':{'output':{'path':str(path),'sha256':sha}}}
                authority = {'operation_id':prefix,'job_id':backend.job.name,'plan_sha256':backend.digest,
                             'journal_directory':str(backend.directory)}
                (backend.directory/f'{prefix}.verified.json').write_text(json.dumps(record))
                (backend.directory/f'{prefix}.authority.json').write_text(json.dumps(authority))
                frames.append({'path':str(path),'cut_index':1,'record_frame':index})
            result = {'job_id':backend.job.name,'plan_sha256':backend.digest,'status':'frames_ready_for_review',
                'final_film':False,'frames':frames,'review_candidates':[{'timeline_item_id':'item'}],
                'frame_capture_receipt':str(backend.capture_output.parent/'operation.json')}
            self.assertEqual(len(backend._bound_frames(result)),3)
            frames[0]['record_frame'] = 99
            with self.assertRaises(ValueError):backend._bound_frames(result)
            frames[0]['record_frame'] = 1
            Path(frames[1]['path']).write_bytes(b'changed')
            with self.assertRaises(ValueError):backend._bound_frames(result)

    async def test_recovered_capture_without_guard_is_rejected_before_outputs(self):
        from scripts import openmontage_preview as preview
        receipt = {'source_color_variant': {'publication_kind':'checkpoint_recovery'}}
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()
            with patch.object(preview, 'load_job', return_value=(job,{},receipt)):
                with self.assertRaisesRegex(ValueError, 'publication guard'):
                    await preview.run_preview_with_call(None, job, str(job/'assembly-plan.json'), 'a'*64)
            self.assertEqual(list(job.iterdir()), [])

    def test_partial_recovered_preview_is_hidden_and_cannot_be_reviewed(self):
        from scripts import openmontage_preview as preview
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve();digest = 'd'*64
            folder = job/('preview-'+'1'*32);folder.mkdir()
            pointer = {'job_id':job.name,'plan_sha256':digest,'status':'frames_ready_for_review',
                       'frames':[{'path':str(folder/'frame.png')}], 'frame_capture_receipt':str(folder/'operation.json')}
            receipt = {'openmontage_plan_sha256':digest,'source_color_variant':{'publication_kind':'checkpoint_recovery'}}
            (job/'resolve-receipt.json').write_text(json.dumps(receipt))
            (job/'preview-current.json').write_text(json.dumps(pointer))
            (folder/'operation.json').write_text(json.dumps(pointer))
            state = preview.preview_state(job,receipt,digest)
            self.assertEqual(state['preview_status'],'capture_requires_inspection')
            self.assertEqual(state['picture_frames'],[])
            with self.assertRaises(ValueError):preview.load_picture_capture(job,digest)

    async def test_private_capture_orders_grade_clock_guard_and_retirement(self):
        actions = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve();journal = root/'journal';journal.mkdir()
            class Backend:
                def __init__(self, *args):
                    self.client = object();self.directory = journal;self.job = root;self.sequence = 5
                    self.expected_context = {'project_id':'project','timeline_id':'child'}
                    self.grade_proof = {'checkpoint_sha256':'before'}
                    self.final_grade_proof = {'checkpoint_sha256':'after'}
                async def __aenter__(self):actions.append('enter');return self
                async def __aexit__(self, *args):
                    actions.append('retire');(journal/'retired-authority.json').write_text('{}')
                async def _snapshot(self):return {'view':{'page':'edit','timecode':'01:00:00:00'}}
                def _assert_live(self, snapshot):actions.append('live')
                async def export_grade_checkpoint(self):actions.append('grade')
                async def verify_source_clock(self):actions.append('clock')
                async def before_capture_publish(self, result):actions.append('guard')
                def verify_capture_publication(self, result):
                    actions.append('publication');(journal/'capture-publication.verified.json').write_text('{}')
            class Actions:
                def __init__(self, client):pass
                async def __call__(self, *args):
                    return {'database_type':'Disk','resolve_version':'21.1.0',
                            'identity':{'project_id':'project','timeline_id':'child'}}
            async def execute(backend, workspace, action, params, **options):
                actions.append('capture');await options['capture_publication_guard']({'frames':[]})
                return {'status':'frames_ready_for_review'}
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredCaptureBackend', Backend), \
                 patch('scripts.resolve_official_actions.OfficialActions', Actions), \
                 patch('scripts.resolve_internal_transport.execute_business_with_call', side_effect=execute), \
                 patch('scripts.resolve_recovered_timeline_backend._read', return_value={}), \
                 patch('scripts.resolve_recovered_timeline_backend.validate_recovered_capture_publication', return_value={}):
                result = await capture_recovered_timeline(root, str(root/'plan.json'), 'd'*64)
            self.assertEqual(result['status'], 'frames_ready_for_review')
            self.assertEqual(actions, ['enter','live','grade','clock','capture','guard','publication','retire'])

    async def test_post_capture_grade_failure_cannot_prepare_publication_or_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = object.__new__(RecoveredCaptureBackend)
            backend.directory = Path(directory).resolve();backend.capture_publication = None
            backend.final_grade_intent = None;backend.final_grade_proof = None
            backend.metadata = {'view':{'page':'edit','timecode':'01:00:00:00'}}
            backend.original_view = dict(backend.metadata['view'])
            backend.clock_exports = 3;backend.verified_frame_exports = 3
            backend.receipt = {'shots':[{}], 'project':{'name':'project'}};backend.owned_project_id='project'
            with patch.object(backend, '_check_fresh_grade'), patch.object(backend, '_check_anchors'), \
                 patch.object(backend, '_bound_frames', return_value={'frame':'digest'}), \
                 patch.object(OfficialProductionBackend, '_write', new=AsyncMock(side_effect=ValueError('unknown outcome'))):
                with self.assertRaisesRegex(ValueError, 'unknown outcome'):
                    await backend.before_capture_publish({'frames':[]})
                self.assertFalse((backend.directory/'capture-publication.prepared.json').exists())
                with self.assertRaisesRegex(ValueError, 'required frame/clock scope'):
                    await backend.before_capture_publish({'frames':[]})

    def test_capture_reader_requires_complete_ledger_and_unchanged_frame_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()/('openmontage-app-'+'1'*32);job.mkdir()
            journal = job/('native-official-capture-'+'2'*32);journal.mkdir()
            preview = job/('preview-'+'3'*32);frames_dir = preview/'frames';frames_dir.mkdir(parents=True)
            digest = 'd'*64;context={'project_id':'project','timeline_id':'child'}
            def write(path, value):path.write_bytes(canonical(value))
            def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
            task = {'project':{'id':'project'},'working_timeline':{'id':'child'},
                    'timeline_items':[{'id':'item'}],'shots':[{}]}
            write(job/'resolve-receipt.json',task)
            frames=[];frame_hashes={}
            for index in range(1,4):
                path=frames_dir/f'{index}.png';path.write_bytes(f'frame-{index}'.encode())
                frames.append({'path':str(path),'cut_index':1,'record_frame':index});frame_hashes[str(path)]=sha(path)
            result={'job_id':job.name,'plan_sha256':digest,'status':'frames_ready_for_review',
                'final_film':False,'operation':'frames','frames':frames,'picture_preview':None,
                'review_candidates':[{'timeline_item_id':'item'}],
                'frame_capture_receipt':str(preview/'operation.json'),'receipt_path':str(preview/'operation.json')}
            write(preview/'operation.json',result);write(job/'preview-current.json',result)
            grade_paths=[journal/'CurrentGradeReadback.drp',journal/'AfterCaptureGradeReadback.drp']
            for index,path in enumerate(grade_paths):path.write_bytes(f'grade-{index}'.encode())
            roles={'source':'source','parent':'parent','child':'child'}
            proofs=[]
            for grade,path in zip(grade_paths,[journal/'checkpoint-proof.json',journal/'after-capture-grade-proof.json']):
                proof={'all_grade_bodies_match':True,'checkpoint_sha256':sha(grade),'timeline_ids':roles,
                    'original_backup_sha256':'b'*64,'grade_bindings':[{'timeline_item_id':'item'}],
                    'timeline_grade_body_proofs':[{}, {}, {}]};write(path,proof);proofs.append(proof)
            clock_dir=job/'live-source-clock-evidence';clock_dir.mkdir();clocks=[]
            for i in range(3):
                path=clock_dir/f'clock-{i}.fcpxml';path.write_bytes(f'clock-{i}'.encode());clocks.append(path)
            clock_proof=journal/'source-clock-proof.json'
            write(clock_proof,{'format':'montage-recovered-source-clock-1','job_id':job.name,'plan_sha256':digest,
                'timeline_id':'child','grade_checkpoint_sha256':proofs[0]['checkpoint_sha256'],
                'picture_approved':False,'ranges':[{}],'clock':{'xml_path':str(clocks[0]),'xml_sha256':sha(clocks[0])}})
            prepared={'result_sha256':hashlib.sha256(canonical({k:v for k,v in result.items() if k!='receipt_path'})).hexdigest(),
                'frame_sha256':frame_hashes,'grade_before_sha256':sha(grade_paths[0]),'grade_after_sha256':sha(grade_paths[1]),
                'source_clock_receipt':{'path':str(clock_proof),'sha256':sha(clock_proof)},'picture_approved':False}
            write(journal/'capture-publication.prepared.json',prepared)
            verified={'status':'verified','receipt_path':str(preview/'operation.json'),
                'receipt_sha256':sha(preview/'operation.json'),'pointer_sha256':sha(job/'preview-current.json'),
                'prepared_sha256':sha(journal/'capture-publication.prepared.json'),
                'grade_after_proof_sha256':sha(journal/'after-capture-grade-proof.json')}
            write(journal/'capture-publication.verified.json',verified)
            binding={'job_id':job.name,'plan_sha256':digest,'backend':OFFICIAL,'purpose':'capture_picture'}
            write(journal/'binding.json',binding)
            write(journal/'retired-authority.json',{'job_id':job.name,'plan_sha256':digest,'journal_directory':str(journal)})
            entries=[('project_manager','export_recovery_project'),('timeline','export'),('timeline','export'),
                ('resolve_control','open_page'),*([('timeline','capture_frame')]*3),('resolve_control','open_page'),
                ('timeline','export'),('project_manager','export_recovery_project')]
            for index,(tool,action) in enumerate(entries,1):
                prefix=f'operation-{index:04d}';snapshot={'value':'unchanged'}
                params={};artifact={}
                if index in (1,10):artifact={'grade_proof_sha256':sha(journal/('checkpoint-proof.json' if index==1 else 'after-capture-grade-proof.json'))}
                if index in (2,3,9):
                    path=clocks[{2:0,3:1,9:2}[index]];artifact={'path':str(path),'sha256':sha(path),'format':'fcpxml'}
                if index in (5,6,7):
                    frame=frames[index-5];params={'path':frame['path'],'record_frame':frame['record_frame'],'timeline_item_id':'item'}
                    artifact={'output':{'path':frame['path'],'sha256':frame_hashes[frame['path']]}}
                intent={**binding,'operation_id':prefix,'tool':tool,'action':action,'params':params,
                        'expected_context':context,'preflight':snapshot}
                for suffix,value in [('prepared',intent),('dispatched',intent),
                    ('observed',{'value':{'success':True},'snapshot':snapshot}),
                    ('verified',{**intent,'status':'verified','value':{'success':True},'readback':snapshot,'artifact':artifact}),
                    ('authority',{'operation_id':prefix,'job_id':job.name,'plan_sha256':digest,
                                  'journal_directory':str(journal),'expected_context':context})]:
                    write(journal/f'{prefix}.{suffix}.json',value)
            outcome={'status':'frames_ready_for_review','result':result,'native_operations':10,
                'picture_verified':False,'final_film':False,'original_view':{},'restored_view':{},
                'capture_publication_verified_sha256':sha(journal/'capture-publication.verified.json')}
            write(journal/'business-result.json',outcome)
            self.assertEqual(validate_recovered_capture_publication(job,digest,result)['frame_count'],3)
            extra = journal/'operation-0011.dispatched.json'; write(extra, {})
            with self.assertRaisesRegex(ValueError, 'extra records'):
                validate_recovered_capture_publication(job,digest,result)
            extra.unlink()
            Path(frames[1]['path']).write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'frame changed'):
                validate_recovered_capture_publication(job,digest,result)
            Path(frames[1]['path']).write_bytes(b'frame-2')
            (journal/'operation-0002.authority.json').unlink()
            with self.assertRaises((ValueError,OSError)):
                validate_recovered_capture_publication(job,digest,result)

    async def test_capture_cannot_dispatch_grade_application(self):
        backend = object.__new__(RecoveredCaptureBackend)
        with self.assertRaises(ProductionActionError):
            await backend._write('timeline_item_color', 'apply_bound_drx', {})
