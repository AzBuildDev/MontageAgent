import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import resolve_internal_connection as connection
from scripts.resolve_internal_bootstrap import context
from scripts.resolve_internal_queue import FileQueue


class AssemblyHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.job = self.root / 'work/openmontage-app-test'; self.job.mkdir(parents=True)
        self.plan_path = self.job / 'assembly-plan.json'; self.plan_path.write_text('{}')
        self.sha = 'a' * 64
        self.metadata = {'plan_path': str(self.plan_path), 'plan_sha256': self.sha}
        self.plan = {'shots': [{}]}
        self.receipt = {'project': {'id': 'p'}, 'working_timeline': {'id': 't'}, 'source_timeline': {'id': 's'}}
        self.receipt_path = self.job / 'resolve-receipt.json'
        self.receipt_path.write_text(json.dumps(self.receipt))
        folder = self.root / 'work/connection'; folder.mkdir()
        self.queue = FileQueue.create(folder / 'session', context=context(str(self.plan_path), self.sha),
            allowlist={connection.transport.BUSINESS_TOOL: ['inspect_live', 'assemble']})
        self.addCleanup(self.queue.close)
        pins = {str(self.root / 'scripts/test.py'): 'b' * 64}
        code_sha = hashlib.sha256('\n'.join(k+':'+pins[k] for k in sorted(pins)).encode()).hexdigest()
        self.manifest_path = folder / 'launch_manifest.json'
        self.manifest = {'session_directory': str(self.queue.directory), 'session_id': self.queue.session_id,
            'expected_session_sha256': self.queue.session_sha256, 'expected_code_hashes': pins,
            'business_binding': {'mode': 'first_assembly', 'workspace': str(self.root), **self.metadata,
                'artifact_sha256': {str(self.plan_path): hashlib.sha256(self.plan_path.read_bytes()).hexdigest()}}}
        self.manifest_path.write_text(json.dumps(self.manifest))
        details = {'startup_manifest_sha256': code_sha, 'business_plan_path': str(self.plan_path),
            'business_plan_sha256': self.sha, 'started_at': time.time()-1, 'expires_at': time.time()+60}
        self.queue.publish_host_record('started', details)
        self.response = {'status': 'assembled_pending_audio_render', 'receipt_path': str(self.receipt_path),
            'project': self.receipt['project'], 'working_timeline': self.receipt['working_timeline'], 'shot_count': 1}
        self.submit('assemble', self.response)
        self.queue.publish_host_record('stopped', {**details, 'status': 'first_assembly_finished_reconnect_required',
            'cleanup_errors': [], 'last_response_status': 'ok'})
        p = patch('scripts.openmontage_preview.load_job', return_value=(self.job, self.plan, self.receipt))
        p.start(); self.addCleanup(p.stop)

    def submit(self, action, result):
        self.queue.submit(connection.transport.BUSINESS_TOOL, action, self.metadata)
        self.queue.process_one(lambda: self.queue.context, lambda *_: result)

    def run_handoff(self):
        return connection._assembly_handoff(self.root, self.queue, self.metadata)

    def change(self, path, modify):
        value = json.loads(path.read_text()); modify(value); path.write_text(json.dumps(value))

    def test_exact_success_proves_reconnect_only(self):
        result = self.run_handoff()
        self.assertEqual(result['origin_session_id'], self.queue.session_id)
        self.assertEqual(result['timeline_id'], 't')
        self.assertNotIn('execution_authorized', result)

    def test_changed_artifact_rejected(self):
        self.plan_path.write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, 'artifact changed'): self.run_handoff()

    def test_dirty_stop_rejected(self):
        self.change(self.queue.directory / 'host-stopped.json', lambda v: v['details'].update(cleanup_errors=['error']))
        with self.assertRaisesRegex(ValueError, 'provenance'): self.run_handoff()

    def test_changed_receipt_rejected(self):
        self.change(self.receipt_path, lambda v: v.update(project={'id': 'foreign'}))
        with self.assertRaisesRegex(ValueError, 'receipt mismatch'): self.run_handoff()

    def test_boolean_shot_count_rejected(self):
        f = next(self.queue.directory.glob('response-*'))
        self.change(f, lambda v: v['result'].update(shot_count=True))
        with self.assertRaisesRegex(ValueError, 'receipt mismatch'): self.run_handoff()

    def test_duplicate_assembly_rejected(self):
        self.submit('assemble', self.response)
        with self.assertRaisesRegex(ValueError, 'one successful'): self.run_handoff()

    def test_post_assembly_request_rejected(self):
        self.submit('inspect_live', {'status': 'first_assembly_ready', 'context': self.queue.context,
            'native_context': {'database': {}}, 'final_film': False})
        with self.assertRaises(ValueError): self.run_handoff()

    def test_pending_request_rejected(self):
        self.queue.submit(connection.transport.BUSINESS_TOOL, 'inspect_live', self.metadata)
        with self.assertRaisesRegex(ValueError, 'unresolved'): self.run_handoff()

    def test_wrong_manifest_mode_rejected(self):
        self.change(self.manifest_path, lambda v: v['business_binding'].update(mode='failed_first_assembly_readback'))
        with self.assertRaisesRegex(ValueError, 'startup binding'): self.run_handoff()

    def test_shared_source_working_identity_rejected(self):
        self.receipt['source_timeline']['id'] = 't'
        self.receipt_path.write_text(json.dumps(self.receipt))
        with self.assertRaisesRegex(ValueError, 'receipt mismatch'): self.run_handoff()

    def test_duplicate_receipt_keys_rejected(self):
        raw = self.receipt_path.read_text()
        self.receipt_path.write_text('{"project":{"id":"foreign"},' + raw[1:])
        with self.assertRaisesRegex(ValueError, 'duplicate'): self.run_handoff()

    def test_orphan_response_rejected(self):
        (self.queue.directory / ('response-' + 'f'*32 + '.json')).write_text('{}')
        with self.assertRaisesRegex(ValueError, 'orphan'): self.run_handoff()
