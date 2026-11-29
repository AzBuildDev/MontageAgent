import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import resolve_music_recovery as recovery
from scripts import resolve_internal_transport as transport
from scripts.resolve_internal_queue import FileQueue


class MusicConnectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.job = self.root / 'work/openmontage-app-test'; self.job.mkdir(parents=True)
        self.plan = str(self.job / 'assembly-plan.json'); Path(self.plan).write_text('{}')
        self.sha = 'a' * 64
        self.context = {'project_id': 'project', 'timeline_id': 'working'}
        self.receipt = {'project': {'id': 'project'}, 'working_timeline': {'id': 'working'}}
        prepared = self.job / 'music-prepared'; prepared.mkdir()
        self.prepared_path = str(prepared / 'operation.json'); Path(self.prepared_path).write_text('{}')
        output = self.job / 'music-apply-failed'; output.mkdir()
        self.failed_path = output / 'operation.json'
        self.failed = {'job_id': self.job.name, 'plan_sha256': self.sha,
            'receipt_path': str(self.failed_path), 'status': 'failed_requires_inspection',
            'music_receipt_path': self.prepared_path}
        self.failed_path.write_text(json.dumps(self.failed))
        (self.job / 'music-apply-attempt.json').write_text(json.dumps(self.failed))
        folder = self.root / ('work/resolve-connection-' + '1' * 32); folder.mkdir()
        self.queue = FileQueue.create(folder / 'session', context=self.context,
            allowlist={transport.BUSINESS_TOOL: ['apply_music', 'inspect_live']}, max_ttl=1800)
        self.addCleanup(self.queue.close)
        self.origin = {'session_directory': str(self.queue.directory), 'session_sha256': self.queue.session_sha256}
        self.pins = {str(self.root / 'scripts/host.py'): 'b' * 64}
        self.manifest_path = folder / 'launch_manifest.json'
        self.manifest = {'session_directory': str(self.queue.directory), 'expected_session_sha256': self.queue.session_sha256,
            'expected_code_hashes': self.pins, 'business_binding': {'workspace': str(self.root),
                'plan_path': self.plan, 'plan_sha256': self.sha,
                'artifact_sha256': {self.plan: hashlib.sha256(b'{}').hexdigest()}}}
        self.manifest_path.write_text(json.dumps(self.manifest))
        startup = hashlib.sha256('\n'.join(k + ':' + self.pins[k] for k in sorted(self.pins)).encode()).hexdigest()
        self.detail = {'startup_manifest_sha256': startup, 'business_plan_path': self.plan,
            'business_plan_sha256': self.sha, 'failed_business_action': 'apply_music',
            'business_error_type': 'ValueError', 'last_response_status': 'unknown', 'cleanup_errors': []}
        self.queue.publish_host_record('started', self.detail)
        self.request = self.queue.submit(transport.BUSINESS_TOOL, 'apply_music',
            {'plan_path': self.plan, 'plan_sha256': self.sha, 'music_receipt_path': self.prepared_path})
        def failed(*args): raise ValueError('known test failure after append')
        self.queue.process_one(lambda: self.context, failed)
        self.queue.publish_host_record('stopped', self.detail)
        self.read = lambda path: path.read_bytes()
        self.addCleanup(patch.stopall)
        patch('scripts.openmontage_preview.load_job', return_value=(self.job, {}, self.receipt)).start()
        patch('scripts.resolve_internal_host.startup_code_hashes', return_value=self.pins).start()

    def bind(self):
        return recovery.failed_binding(self.root, self.plan, self.sha, self.origin, self.read)

    def test_exact_unknown_remains_untouched_and_binds_only_original_failed_request(self):
        before = {p.name: p.read_bytes() for p in self.queue.directory.iterdir()}
        result = self.bind()
        self.assertEqual(result['mode'], 'failed_music_readback')
        self.assertEqual(result['failed_request_id'], self.request['request_id'])
        self.assertEqual(result['context'], self.context)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.queue.directory.iterdir()})
        self.assertEqual(self.queue._response(self.request)['status'], 'unknown')

    def test_altered_code_manifest_artifact_and_request_receipt_mismatch_reject(self):
        original = json.loads(self.manifest_path.read_text())
        self.manifest['expected_code_hashes'] = {str(self.root / 'scripts/host.py'): 'c' * 64}
        self.manifest_path.write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError, 'audited'): self.bind()
        self.manifest_path.write_text(json.dumps(original))
        Path(self.plan).write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, 'artifact changed'): self.bind()
        Path(self.plan).write_text('{}')
        self.failed['music_receipt_path'] = str(self.job / 'foreign.json')
        self.failed_path.write_text(json.dumps(self.failed))
        (self.job / 'music-apply-attempt.json').write_text(json.dumps(self.failed))
        with self.assertRaisesRegex(ValueError, 'differs from native append'): self.bind()

    def test_pending_work_and_nonempty_cleanup_block_replacement(self):
        self.queue.submit(transport.BUSINESS_TOOL, 'inspect_live', {'plan_path': self.plan, 'plan_sha256': self.sha})
        with self.assertRaisesRegex(ValueError, 'pending work'): self.bind()

    def test_stop_action_or_context_change_cannot_be_reclassified_as_music(self):
        path = self.queue.directory / 'host-stopped.json'; original = json.loads(path.read_text())
        for key, value in [('failed_business_action', 'render_final'), ('cleanup_errors', ['failure']),
                           ('business_plan_path', '/foreign/plan.json'), ('business_error_type', 'RuntimeError')]:
            changed = json.loads(json.dumps(original)); changed['details'][key] = value
            path.write_text(json.dumps(changed))
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'provenance'): self.bind()
        path.write_text(json.dumps(original))

