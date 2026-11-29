import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import resolve_source_color_postclaim as recovery
from scripts.resolve_internal_queue import FileQueue


class PostclaimOriginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.folder = self.root / 'work' / ('resolve-connection-' + 'a' * 32)
        self.folder.mkdir(parents=True)
        self.plan = str(self.root / 'work/openmontage-app-parent/assembly-plan.json')
        self.sha = 'b' * 64
        self.context = {'project_id': 'project', 'timeline_id': 'parent'}
        self.queue = FileQueue.create(self.folder / 'session', context=self.context,
            allowlist={'openmontage_business': ['inspect_live', 'apply_source_color', 'apply_music']}, max_ttl=1800)
        self.addCleanup(self.queue.close)
        pins = {str(self.root / 'scripts/reviewed.py'): 'c' * 64}
        relative = {'scripts/reviewed.py': 'c' * 64}
        codeset = hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        p = patch.object(recovery, 'AUDITED_CODESET', codeset)
        p.start(); self.addCleanup(p.stop)
        startup = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
        self.manifest = {'session_directory': str(self.queue.directory),
                         'expected_session_sha256': self.queue.session_sha256,
                         'business_binding': {'plan_path': self.plan, 'plan_sha256': self.sha},
                         'expected_code_hashes': pins}
        self.write_manifest()
        self.queue.publish_host_record('started', {'startup_manifest_sha256': startup})
        self.add_request('inspect_live', status='ok')
        self.failed = self.add_request('apply_source_color', status='unknown')
        self.queue.publish_host_record('stopped', {'startup_manifest_sha256': startup,
            'cleanup_errors': [], 'failed_business_action': 'apply_source_color',
            'business_plan_path': self.plan, 'business_plan_sha256': self.sha, 'last_response_status': 'unknown'})
        self.bundle = {'parent_context': self.context, 'artifact_sha256': {}, 'native_isolation_verified': False}
        p = patch.object(recovery, 'bind_artifacts', return_value=self.bundle)
        p.start(); self.addCleanup(p.stop)

    def write_manifest(self):
        (self.folder / 'launch_manifest.json').write_text(json.dumps(self.manifest))

    def add_request(self, action, status=None, plan=None):
        params = {'plan_path': plan or self.plan, 'plan_sha256': self.sha}
        if action == 'apply_source_color':
            params['prepared_receipt_path'] = str(Path(self.plan).parent / 'prepared.json')
        request = self.queue.submit('openmontage_business', action, params)
        if status:
            self.queue._publish('started-' + request['request_id'] + '.json',
                                {**self.queue._binding(request), 'started_at': time.time()})
            self.queue._finish(request, status, time.time(), result={} if status == 'ok' else None,
                               error='handler_raised_after_start' if status == 'unknown' else None)
        return request

    def bind(self):
        return recovery.bind_failed_origin(self.root, self.plan, self.sha,
            {'session_directory': str(self.queue.directory), 'session_sha256': self.queue.session_sha256})

    def dci_origin(self, actions=None, capture_status='ok', extra_capture_field=False):
        from scripts.resolve_internal_transport import _ACTION_KEYS
        self.folder = self.root / 'work' / ('resolve-connection-' + 'e' * 32)
        self.folder.mkdir()
        self.queue = FileQueue.create(self.folder / 'session', context=self.context,
            allowlist={'openmontage_business': sorted(_ACTION_KEYS)}, max_ttl=1800)
        self.addCleanup(self.queue.close)
        pins = self.manifest['expected_code_hashes']
        codeset = hashlib.sha256(json.dumps({'scripts/reviewed.py': 'c' * 64},
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        for name, value in [('AUDITED_CODESET', '0' * 64), ('DCI_CODESET', codeset), ('DCI_PIN_COUNT', 1)]:
            p = patch.object(recovery, name, value)
            p.start(); self.addCleanup(p.stop)
        self.manifest.update(session_directory=str(self.queue.directory),
                             expected_session_sha256=self.queue.session_sha256)
        self.write_manifest()
        startup = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
        self.queue.publish_host_record('started', {'startup_manifest_sha256': startup})
        for action in actions or recovery.DCI_ACTIONS:
            params = {'plan_path': self.plan, 'plan_sha256': self.sha}
            if action == 'apply_source_color':
                params['prepared_receipt_path'] = str(Path(self.plan).parent / 'prepared.json')
            if action == 'prepare_source_color':
                params.update(inspection_receipt_path='/inspection.json', look='natural_sdr')
            if action == 'commit_picture_review':
                params.update(reviews=[], ai_report_path=None)
            if action == 'capture_picture' and extra_capture_field:
                params['execute'] = True
            request = self.queue.submit('openmontage_business', action, params)
            self.queue._publish('started-' + request['request_id'] + '.json',
                                {**self.queue._binding(request), 'started_at': time.time()})
            status = 'unknown' if action == 'apply_source_color' else capture_status if action == 'capture_picture' else 'ok'
            self.queue._finish(request, status, time.time(), result={} if status == 'ok' else None,
                               error='handler_raised_after_start' if status == 'unknown' else None)
            if action == 'apply_source_color':
                self.failed = request
        self.queue.publish_host_record('stopped', {'startup_manifest_sha256': startup,
            'cleanup_errors': [], 'failed_business_action': 'apply_source_color',
            'business_plan_path': self.plan, 'business_plan_sha256': self.sha, 'last_response_status': 'unknown'})

    def test_dci_closed_origin_preserves_unknown_without_native_acceptance(self):
        self.dci_origin()
        before = {str(p): p.read_bytes() for p in self.folder.rglob('*') if p.is_file()}
        result = self.bind()
        self.assertEqual(result['failed_request_id'], self.failed['request_id'])
        self.assertFalse(result['native_isolation_verified'])
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.folder.rglob('*') if p.is_file()})

    def test_dci_pin_count_must_match_audited_implementation(self):
        self.dci_origin()
        with patch.object(recovery, 'DCI_PIN_COUNT', 2):
            with self.assertRaisesRegex(ValueError, 'not been audited'):
                self.bind()

    def test_dci_cannot_adopt_a_different_successful_action_sequence(self):
        actions = list(recovery.DCI_ACTIONS)
        actions[2] = 'inspect_live'
        self.dci_origin(actions=actions)
        with self.assertRaisesRegex(ValueError, 'sequence changed'):
            self.bind()

    def test_dci_unknown_capture_cannot_be_hidden_by_last_failed_color(self):
        self.dci_origin(capture_status='unknown')
        with self.assertRaisesRegex(ValueError, 'other mutation or unresolved'):
            self.bind()

    def test_dci_extra_capture_parameters_rejected(self):
        self.dci_origin(extra_capture_field=True)
        with self.assertRaisesRegex(ValueError, 'operation or fields'):
            self.bind()

    def test_valid_origin_keeps_unknown_and_does_not_write(self):
        before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = self.bind()
        self.assertEqual(result['original_outcome'], 'unknown')
        self.assertFalse(result['native_isolation_verified'])
        self.assertEqual(result['failed_request_id'], self.failed['request_id'])
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_live_host_without_stop_rejected(self):
        (self.queue.directory / 'host-stopped.json').unlink()
        with self.assertRaisesRegex(ValueError, 'started and stopped'):
            self.bind()

    def test_second_unknown_rejected(self):
        self.add_request('apply_source_color', status='unknown')
        with self.assertRaisesRegex(ValueError, 'one final'):
            self.bind()

    def test_pending_request_rejected(self):
        self.add_request('inspect_live')
        with self.assertRaisesRegex(ValueError, 'pending'):
            self.bind()

    def test_foreign_plan_rejected(self):
        self.add_request('inspect_live', status='ok', plan='/foreign/plan.json')
        with self.assertRaisesRegex(ValueError, 'foreign'):
            self.bind()

    def test_other_mutation_rejected(self):
        self.add_request('apply_music', status='ok')
        with self.assertRaisesRegex(ValueError, 'other mutation'):
            self.bind()

    def test_unaudited_code_manifest_rejected(self):
        self.manifest['expected_code_hashes'][str(self.root / 'scripts/reviewed.py')] = 'd' * 64
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, 'not been audited'):
            self.bind()

    def test_orphan_record_rejected(self):
        (self.queue.directory / 'untracked.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'orphan'):
            self.bind()

    def test_parent_context_mismatch_rejected(self):
        self.bundle['parent_context'] = {'project_id': 'other', 'timeline_id': 'parent'}
        with self.assertRaisesRegex(ValueError, 'context differs'):
            self.bind()


    def test_precreated_readback_completed_after_failed_mutation_rejected(self):
        failed_started = self.queue._started(self.failed)['started_at']
        for path in self.queue.directory.glob('request-*.json'):
            request = json.loads(path.read_text())
            if request['payload']['action'] == 'inspect_live':
                response_path = self.queue.directory / ('response-' + request['request_id'] + '.json')
                response = json.loads(response_path.read_text())
                response['completed_at'] = failed_started + 1
                response_path.write_text(json.dumps(response))
        with self.assertRaisesRegex(ValueError, 'final processed'):
            self.bind()

    def test_record_changed_during_artifact_binding_rejected(self):
        def change(*args):
            path = self.queue.directory / 'host-stopped.json'
            data = json.loads(path.read_text()); data['details']['extra'] = 'changed'
            path.write_text(json.dumps(data))
            return self.bundle
        with patch.object(recovery, 'bind_artifacts', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'evidence changed'):
                self.bind()


if __name__ == '__main__':
    unittest.main()
