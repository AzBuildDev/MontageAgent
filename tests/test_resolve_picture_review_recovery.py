import asyncio
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_picture_review_recovery as recovery
from scripts import resolve_internal_connection as connection
from scripts import resolve_internal_transport as transport
from scripts.resolve_internal_queue import FileQueue


class PictureRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.job = self.root / 'work/openmontage-app-test'
        self.job.mkdir(parents=True)
        self.plan = str(self.job / 'assembly-plan.json')
        self.sha = 'a' * 64
        self.context = {'project_id': 'p', 'timeline_id': 't'}
        self.receipt = {'project': {'id': 'p'}, 'working_timeline': {'id': 't'}}
        self.timeline = {'id': 't'}
        self.candidates = [{'timeline_item_id': 'item'}]
        self.geometry = [{'transform': {}, 'crop': {}}]
        self.frames = []
        self.reviews = []
        for index in range(3):
            image = self.job / ('f' + str(index) + '.png')
            image.write_bytes(b'pixels' + bytes([index]))
            self.frames.append({'path': str(image), 'cut_index': 1, 'record_frame': index})
            self.reviews.append({'path': str(image), 'observation': 'visible subject',
                                 'orientation_correct': True, 'mirror_checked': True, 'framing_acceptable': True})
        self.capture = {'frames': self.frames, 'review_timeline': self.timeline,
                        'review_candidates': self.candidates, 'review_geometry': self.geometry}
        for name in ('assembly-plan.json', 'resolve-receipt.json', 'preview-current.json', 'capture.json'):
            (self.job / name).write_text('{}')
        self.current = {'frame_capture_receipt': str(self.job / 'capture.json')}
        folder = self.root / ('work/resolve-connection-' + '1' * 32)
        folder.mkdir()
        self.queue = FileQueue.create(folder / 'session', context=self.context,
            allowlist={transport.BUSINESS_TOOL: sorted(transport._ACTION_KEYS)}, max_ttl=1800)
        self.addCleanup(self.queue.close)
        self.origin = {'session_directory': str(self.queue.directory), 'session_sha256': self.queue.session_sha256}
        pins = {str(self.root / 'scripts/old-host.py'): 'b' * 64}
        relative = {'scripts/old-host.py': 'b' * 64}
        audited = hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.addCleanup(patch.stopall)
        patch.object(recovery, 'AUDITED_CODESET', audited).start()
        patch('scripts.openmontage_preview.load_job', return_value=(self.job, {}, self.receipt)).start()
        patch('scripts.openmontage_preview.load_picture_review', side_effect=lambda *_: (copy.deepcopy(self.capture), self.current)).start()
        self.manifest = {'session_directory': str(self.queue.directory), 'session_id': self.queue.session_id,
            'expected_session_sha256': self.queue.session_sha256, 'expected_code_hashes': pins,
            'business_binding': {'workspace': str(self.root), 'plan_path': self.plan, 'plan_sha256': self.sha,
                'artifact_sha256': {str(self.job / n): hashlib.sha256((self.job / n).read_bytes()).hexdigest()
                                    for n in ('assembly-plan.json', 'resolve-receipt.json')}}}
        self.manifest_path = folder / 'launch_manifest.json'
        self.manifest_path.write_text(json.dumps(self.manifest))
        startup = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
        self.detail = {'startup_manifest_sha256': startup, 'business_plan_path': self.plan,
            'business_plan_sha256': self.sha, 'session_id': self.queue.session_id,
            'session_sha256': self.queue.session_sha256}
        self.queue.publish_host_record('started', self.detail)
        self.queue.submit(transport.BUSINESS_TOOL, 'inspect_live', {'plan_path': self.plan, 'plan_sha256': self.sha})
        self.queue.process_one(lambda: self.context, lambda *_: {'status': 'live_inspected',
            'current': self.timeline, 'candidates': self.candidates, 'geometry': self.geometry, 'final_film': False})
        self.request = self.queue.submit(transport.BUSINESS_TOOL, 'commit_picture_review',
            {'plan_path': self.plan, 'plan_sha256': self.sha, 'reviews': self.reviews, 'ai_report_path': None})
        def fail(*_):
            raise ValueError('capture changed')
        self.queue.process_one(lambda: self.context, fail)
        self.queue.publish_host_record('stopped', {**self.detail, 'cleanup_errors': [],
            'failed_business_action': 'commit_picture_review', 'business_error_type': 'ValueError',
            'last_response_status': 'unknown', 'status': 'request_unknown'})
        self.read = lambda path: path.read_bytes()

    def bind(self):
        return recovery.failed_binding(self.root, self.plan, self.sha, self.origin, self.read)

    async def inspect(self, checked=None):
        with patch('scripts.openmontage_preview.inspect_live', new=AsyncMock(return_value=(self.timeline, self.candidates, self.geometry))) as inspect, \
             patch('scripts.openmontage_preview.checked_picture', return_value=checked):
            result = await recovery.inspect_failed(AsyncMock(), self.bind(), self.read)
            self.assertTrue(inspect.call_args.kwargs['evidence_root'].name.startswith('picture-review-readback-'))
            return result

    async def test_repeated_readback_preserves_unknown_and_never_approves(self):
        before = {p.name: p.read_bytes() for p in self.queue.directory.iterdir()}
        first = await self.inspect()
        second = await self.inspect()
        self.assertEqual(first, second)
        self.assertEqual(first['picture_review_state'], 'human_review_required')
        self.assertFalse(first['execution_authorized'])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.queue.directory.iterdir()})
        self.assertEqual(self.queue._response(self.request)['status'], 'unknown')
        recovery.validate_retirement(self.bind(), first, self.read)
        self.assertFalse((self.job / 'picture-check-current.json').exists())

    async def test_orphan_and_partial_receipt_are_not_accepted(self):
        (self.job / 'picture-check-partial.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'partial'):
            await self.inspect()
        self.assertFalse(list(self.job.glob('picture-review-retired-*')))

    def test_foreign_origin_rejected(self):
        self.origin['session_directory'] = str(self.root / 'elsewhere')
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.bind()

    def test_code_provenance_tampering_rejected(self):
        self.manifest['expected_code_hashes'][str(self.root / 'scripts/old-host.py')] = 'c' * 64
        self.manifest_path.write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError, 'audited'):
            self.bind()

    def test_host_stop_provenance_tampering_rejected(self):
        path = self.queue.directory / 'host-stopped.json'
        value = json.loads(path.read_bytes())
        value['details']['business_error_type'] = 'RuntimeError'
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'provenance'):
            self.bind()

    def test_source_plan_pin_change_rejected(self):
        Path(self.plan).write_text('{"changed": true}')
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            self.bind()

    def test_pending_or_other_write_rejected(self):
        for action in ('inspect_live', 'render_final'):
            with self.subTest(action=action):
                request = self.queue.submit(transport.BUSINESS_TOOL, action,
                    {'plan_path': self.plan, 'plan_sha256': self.sha})
                try:
                    with self.assertRaises(ValueError):
                        self.bind()
                finally:
                    (self.queue.directory / ('request-' + request['request_id'] + '.json')).unlink()

    def test_orphan_envelope_rejected(self):
        (self.queue.directory / ('response-' + 'f' * 32 + '.json')).write_text('{}')
        with self.assertRaisesRegex(ValueError, 'complete'):
            self.bind()

    def test_unsupported_variant_rejected(self):
        self.receipt['style_variant'] = {'not': 'audited'}
        with self.assertRaisesRegex(ValueError, 'plain'):
            self.bind()

    async def test_edited_original_pixels_during_readback_fail_closed(self):
        original = self.bind()
        with patch('scripts.openmontage_preview.inspect_live', new=AsyncMock(return_value=(self.timeline, self.candidates, self.geometry))), \
             patch('scripts.openmontage_preview.checked_picture', return_value=None):
            Path(self.frames[0]['path']).write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'binding changed'):
                await recovery.inspect_failed(AsyncMock(), original, self.read)

    async def test_receipt_observation_mismatch_not_retroactively_approved(self):
        checked = {'candidates': []}
        with self.assertRaisesRegex(ValueError, 'exactly match'):
            await self.inspect(checked)

    async def test_retirement_tamper_blocks_status(self):
        result = await self.inspect()
        target = self.job / ('picture-review-retired-' + self.request['request_id'] + '.json')
        target.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'durable'):
            recovery.validate_retirement(self.bind(), result, self.read)

    async def test_existing_complete_receipt_requires_exact_capture_and_reviews(self):
        checked = {'success': True, 'status': 'repaired_frames_verified', 'review_method': 'explicit_frame_observations',
            'plan_sha256': self.sha, 'timeline_id': 't', 'candidate_count': 1,
            'candidates': [{'timeline_item_id': 'item',
                'frames': [{'absolute_path': f['path'], 'record_frame': f['record_frame']} for f in self.frames],
                'frame_observations': self.reviews,
                'picture_repair': {'verification_status': 'verified', 'status': 'checked_no_change',
                    'timeline_item_id': 'item', 'duplicate_timeline_id': 't', 'transform_after': {}, 'crop_after': {}}}]}
        result = await self.inspect(checked)
        self.assertEqual(result['picture_review_state'], 'original_review_receipt_verified')

    def test_completed_business_write_mixed_into_origin_rejected(self):
        # Forge historical mixed work in a scratch fixture; the real queue
        # correctly forbids executing anything after unknown.
        response = self.queue.directory / ('response-' + self.request['request_id'] + '.json')
        raw = response.read_bytes()
        value = json.loads(raw)
        value.update(status='ok', result={}, error=None)
        response.write_text(json.dumps(value))
        self.queue.submit(transport.BUSINESS_TOOL, 'render_final', {'plan_path': self.plan, 'plan_sha256': self.sha})
        self.queue.process_one(lambda: self.context, lambda *_: {'status': 'ok'})
        response.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, 'other write'):
            self.bind()

    async def test_status_unlocks_same_task_only_after_durable_readback_and_pins(self):
        import time
        result = await self.inspect()
        folder = self.root / ('work/resolve-connection-' + '2' * 32)
        folder.mkdir()
        with FileQueue.create(folder / 'session', context=self.context,
                allowlist={transport.BUSINESS_TOOL: ['inspect_live']}, max_ttl=1800) as queue:
            connection._new(folder / 'recovery-origin.json', self.origin)
            connection._new(folder / 'console_launcher.py', b'# test fixture')
            connection._new(folder / 'connection.json', {'format': connection.FORMAT,
                'session_id': queue.session_id, 'session_sha256': queue.session_sha256,
                'plan_path': self.plan, 'plan_sha256': self.sha,
                'launcher_sha256': hashlib.sha256(b'# test fixture').hexdigest()})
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
                self.assertEqual(status['picture_review_state'], 'human_review_required')
                Path(self.frames[0]['path']).write_bytes(b'edited after readback')
                rejected = connection.inspect(self.root)
                self.assertFalse(rejected['can_prepare'])
                self.assertEqual(rejected['state'], 'invalid')

    def test_host_refuses_recovery_with_mutation_allowlist(self):
        from scripts import resolve_internal_host as host
        from types import SimpleNamespace
        queue = SimpleNamespace(context=self.context, allowlist={transport.BUSINESS_TOOL: ['inspect_live', 'commit_picture_review']})
        with patch.object(host, 'verify_business_binding'):
            with self.assertRaisesRegex(host.HostError, 'picture recovery is inspect-only'):
                host.InternalHost(None, None, queue, None, session_sha256='b' * 64,
                    code_guard=lambda: None, business_binding={'mode': recovery.MODE})
