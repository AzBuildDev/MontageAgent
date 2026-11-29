"""Evidence checks cannot convert an unknown native frame into success."""
import copy
import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts.resolve_capture_recovery import (inspect_unknown_recovered_frame, observe_recovered_frame_under_lock,
                                               preserve_and_retire_authority_pair)
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_production_backend import OfficialProductionBackend
from scripts.resolve_task_backend import OFFICIAL


class UnknownFrameEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.binding = {'backend': OFFICIAL, 'purpose': 'capture_picture', 'job_id': 'job', 'plan_sha256': 'plan'}
        context = {'project_id': 'project', 'timeline_id': 'timeline'}
        self.active = {'operation_id': 'operation-0005', 'job_id': 'job', 'plan_sha256': 'plan',
                       'journal_directory': '/journal', 'expected_context': context}
        self.session = {'job_id': 'job', 'plan_sha256': 'plan', 'journal_directory': '/journal'}
        before = {'view': {'page': 'edit', 'timecode': '00:00:01:01'},
                  'structure': {'end_frame': 25, 'start_timecode': '00:00:00:00'},
                  'inspection': {'timeline_frame_rate': 24}, 'grades': {'clip': 'grade'}}
        entered = copy.deepcopy(before); entered['view']['page'] = 'color'
        current = copy.deepcopy(entered); current['view']['timecode'] = '00:00:01:00'
        self.snapshots = [current, copy.deepcopy(current)]
        actions = [('project_manager', 'export_recovery_project'), ('timeline', 'export'),
                   ('timeline', 'export'), ('resolve_control', 'open_page'), ('timeline', 'capture_frame')]
        self.operations = []
        for index, (tool, action) in enumerate(actions, 1):
            preflight = copy.deepcopy(before if index < 5 else entered)
            p = {**self.binding, 'operation_id': f'operation-{index:04d}', 'tool': tool, 'action': action,
                 'params': {'page': 'color'} if index == 4 else {}, 'expected_context': context,
                 'preflight': preflight, 'template_sha256': 'fixed'}
            verified = {**p, 'status': 'verified', 'readback': copy.deepcopy(entered if index == 4 else before)} if index < 5 else None
            self.operations.append((p, dict(p, dispatched_at='time'), verified))
        self.unknown = {'status': 'unknown', 'automatic_retry_allowed': False}
        self.diagnostic = {'status': 'pending_capture_grade_readback_verified_original_authority_preserved',
                           'original_pending_preserved': True, 'original_retry_allowed': False, 'grade_mutations': 0}

    def inspect(self):
        with patch('scripts.resolve_capture_recovery.compile_production_action', return_value=(None, None, 'fixed')):
            return inspect_unknown_recovered_frame(self.binding, self.active, self.session, self.operations,
                                                   self.unknown, self.snapshots, self.diagnostic)

    def test_consistent_evidence_never_authorizes_recovery_or_retry(self):
        result = self.inspect()
        self.assertFalse(result['recovery_authorized'])
        self.assertFalse(result['original_attempt_retry_allowed'])
        self.assertEqual(result['status'], 'records_consistent_frame_outcome_unknown')

    def test_changed_dispatch_or_native_grade_is_rejected(self):
        self.operations[4][1]['params'] = {'changed': True}
        with self.assertRaises(ValueError): self.inspect()
        self.operations[4][1]['params'] = {}
        self.snapshots[1]['grades']['clip'] = 'changed'
        with self.assertRaises(ValueError): self.inspect()

    def test_unknown_is_not_convertible_to_verified_or_retriable(self):
        self.operations[4] = (*self.operations[4][:2], {'status': 'verified'})
        with self.assertRaises(ValueError): self.inspect()
        self.operations[4] = (*self.operations[4][:2], None)
        self.unknown['automatic_retry_allowed'] = True
        with self.assertRaises(ValueError): self.inspect()

    def test_changed_template_and_discontinuous_preflight_are_rejected(self):
        self.operations[4][0]['template_sha256'] = 'other'
        self.operations[4][1]['template_sha256'] = 'other'
        with self.assertRaisesRegex(ValueError, 'template'): self.inspect()
        self.operations[4][0]['template_sha256'] = 'fixed'
        self.operations[4][1]['template_sha256'] = 'fixed'
        self.operations[2][2]['readback']['grades']['clip'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'discontinuous'): self.inspect()


class LockedObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_close_records_bounded_facts_and_preserves_authorities(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); work = root / 'work'; work.mkdir()
            journal = work / 'journal'; journal.mkdir()
            for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION):
                path = work / name; path.write_bytes(b'original'); path.chmod(0o600)
            backend = object.__new__(OfficialProductionBackend)
            backend.workspace = root; backend.directory = journal; backend.job = work / 'job'
            backend.digest = 'digest'; backend.unknown = True; backend.lease = None
            facts = {'client_close_completed': True, 'parent_exit_observed': True,
                     'process_group_cleanup_attempted': True, 'all_children_exit_verified': False,
                     'resolve_side_quiescence_verified': False}
            backend.client = SimpleNamespace(close=AsyncMock(), close_evidence=lambda: facts)
            await backend.__aexit__(None, None, None)
            import json
            evidence = json.loads((journal / 'unknown-client-close.json').read_text())
            self.assertEqual(evidence['client'], facts)
            self.assertEqual(evidence['operation_outcome'], 'unknown')
            self.assertFalse(evidence['automatic_retry_allowed'])
            self.assertEqual((work / ACTIVE_NATIVE_WRITE).read_bytes(), b'original')
            self.assertEqual((work / OFFICIAL_NATIVE_SESSION).read_bytes(), b'original')

    async def test_live_original_owner_prevents_any_mcp_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve(); (workspace / 'work').mkdir()
            backend = SimpleNamespace(workspace=workspace)
            with patch('scripts.resolve_capture_recovery._read', return_value={'owner_pid': os.getpid()}), \
                 patch('scripts.resolve_capture_recovery.OfficialMCP') as mcp:
                with self.assertRaisesRegex(ValueError, 'still alive'):
                    await observe_recovered_frame_under_lock(backend, workspace)
                mcp.assert_not_called()


class AuthorityRetirementTests(unittest.TestCase):
    def test_closed_pair_is_preserved_before_retirement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); saved = root / 'saved'; saved.mkdir()
            active = root / ACTIVE_NATIVE_WRITE; session = root / OFFICIAL_NATIVE_SESSION
            for path, payload in ((active, b'active'), (session, b'session')):
                path.write_bytes(payload); path.chmod(0o600)
            hashes = {name: hashlib.sha256(payload).hexdigest()
                      for name, payload in (('active', b'active'), ('session', b'session'))}
            preserve_and_retire_authority_pair(active, session, saved, hashes)
            self.assertFalse(active.exists() or session.exists())
            self.assertEqual((saved / 'original-active-authority.json').read_bytes(), b'active')
            self.assertEqual((saved / 'original-session-authority.json').read_bytes(), b'session')

    def test_interrupted_retirement_preserves_original_and_keeps_host_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); saved = root / 'saved'; saved.mkdir()
            active = root / ACTIVE_NATIVE_WRITE; session = root / OFFICIAL_NATIVE_SESSION
            for path, payload in ((active, b'active'), (session, b'session')):
                path.write_bytes(payload); path.chmod(0o600)
            hashes = {name: hashlib.sha256(payload).hexdigest()
                      for name, payload in (('active', b'active'), ('session', b'session'))}
            unlink = os.unlink
            def fail_active(path):
                if path == active: raise OSError('simulated interruption')
                unlink(path)
            with patch('scripts.resolve_capture_recovery.os.unlink', side_effect=fail_active):
                with self.assertRaisesRegex(OSError, 'interruption'):
                    preserve_and_retire_authority_pair(active, session, saved, hashes)
            self.assertEqual(active.read_bytes(), b'active')
            self.assertFalse(session.exists())
            self.assertEqual((saved / 'original-active-authority.json').read_bytes(), b'active')
            self.assertEqual((saved / 'original-session-authority.json').read_bytes(), b'session')

    def test_changed_authority_is_never_retired(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); saved = root / 'saved'; saved.mkdir()
            active = root / ACTIVE_NATIVE_WRITE; session = root / OFFICIAL_NATIVE_SESSION
            for path in (active, session): path.write_bytes(b'bytes'); path.chmod(0o600)
            with self.assertRaises(ValueError):
                preserve_and_retire_authority_pair(active, session, saved, {'active': 'wrong', 'session': 'wrong'})
            self.assertTrue(active.exists() and session.exists())
            self.assertFalse(list(saved.iterdir()))


if __name__ == '__main__':
    unittest.main()
