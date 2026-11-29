import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_internal_connection as connection
from scripts.resolve_internal_queue import FileQueue


class CompletedConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve(); (self.root / 'work').mkdir()
        self.folder = self.root / 'work/old-connection'; self.folder.mkdir()
        self.queue = FileQueue.create(self.folder / 'session', context={'project_id': 'old', 'timeline_id': 'old'},
            allowlist={'openmontage_business': ['inspect_live', 'finish_connection']})
        self.addCleanup(self.queue.close)
        self.plan = str(self.root / 'work/new/assembly-plan.json'); self.sha = 'a' * 64
        self.old = str(self.root / 'work/old/assembly-plan.json')
        self.config = {'session_directory': str(self.queue.directory), 'session_sha256': self.queue.session_sha256}
        (self.folder / 'launch_manifest.json').write_text(json.dumps({'business_binding': {
            'plan_path': self.old, 'plan_sha256': 'b' * 64}}))
        self.initial = {'state': 'verified', 'can_verify': True, 'can_prepare': False, 'unresolved_count': 0,
            'plan_path': self.old, 'session_id': self.queue.session_id}
        self.stopped = {**self.initial, 'state': 'stopped', 'can_verify': False, 'can_prepare': True}

    async def finish(self, *, initial=None, final_status='completed', states=None):
        reply = {'status': 'completed_task_connection_finished', 'plan_path': self.old,
            'plan_sha256': 'b' * 64, 'native_edits_performed': False}
        with (patch('scripts.resolve_internal_bootstrap.load_fresh_plan') as fresh,
              patch('scripts.openmontage_preview.load_job', return_value=(self.root / 'work/old', {}, {})),
              patch('scripts.openmontage_preview.final_state', return_value={'final_status': final_status}),
              patch.object(connection, 'inspect', side_effect=states or [initial or self.initial, self.stopped]),
              patch.object(connection.transport, '_config', return_value=self.config),
              patch.object(connection.transport, 'maybe_execute_internal_business', new=AsyncMock(return_value=reply)) as dispatch):
            result = await connection.finish_completed_connection(self.root, self.plan, self.sha)
            self.assertEqual(fresh.call_args.args, (self.root, self.plan, self.sha))
            return result, dispatch.call_args_list

    async def test_exact_fresh_task_only_stops_accepted_old_connection_once_without_native_edits(self):
        result, calls = await self.finish()
        self.assertEqual(result, self.stopped)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args, (self.root, 'finish_connection',
            {'plan_path': self.old, 'plan_sha256': 'b' * 64}))

    async def test_unknown_busy_same_task_or_unverified_connection_is_not_stopped(self):
        for changed in [{'state': 'busy'}, {'unresolved_count': 1}, {'plan_path': self.plan},
                        {'state': 'code_changed'}, {'can_verify': False}]:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                await self.finish(initial={**self.initial, **changed})

    async def test_unaccepted_old_task_and_recovery_session_are_not_stopped(self):
        with self.assertRaisesRegex(ValueError, 'playback acceptance'):
            await self.finish(final_status='rendered_pending_review')
        path = self.folder / 'launch_manifest.json'; value=json.loads(path.read_text())
        value['business_binding']['mode'] = 'failed_music_readback'; path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'recovery'): await self.finish()

    async def test_pending_request_is_preserved_and_blocks_stop(self):
        request = self.queue.submit('openmontage_business', 'inspect_live', {})
        before = {p.name: p.read_bytes() for p in self.queue.directory.iterdir()}
        with self.assertRaisesRegex(ValueError, 'unfinished'): await self.finish()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.queue.directory.iterdir()})
        self.assertIsNone(self.queue._response(request))

    async def test_connection_changed_after_stop_does_not_prepare_or_stop_again(self):
        with self.assertRaisesRegex(ValueError, 'changed during release'):
            await self.finish(states=[self.initial, {**self.stopped, 'session_id': 'other'}])

