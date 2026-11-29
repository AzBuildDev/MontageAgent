import copy
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scripts import openmontage_audio as audio
from scripts import openmontage_preview as preview
from scripts import openmontage_source_clock as clock
from scripts import openmontage_audio_recovery as recovery
from tests import test_openmontage_music_apply as apply_tests


class AudioRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        apply_tests.OpenMontageMusicApplyTests.setUp(self)
        self.tracks.append({'index': 2, 'items': [self.item]})
        before = {'timeline': {'id': 'working'}, 'tracks': {'video': {'ids': ['picture']},
            'audio': {'tracks': [{'track_index': 1, 'item_count': 0, 'item_ids': []},
                                  {'track_index': 2, 'item_count': 0, 'item_ids': []}]}}}
        after = copy.deepcopy(before)
        after['tracks']['audio']['tracks'][1].update(item_count=1, item_ids=['audio-item'])
        output = self.job / 'music-apply-failed'; output.mkdir()
        self.failed_path = output / 'operation.json'
        self.failed = {'job_id': self.job.name, 'plan_sha256': 'sha',
            'status': 'failed_requires_inspection', 'receipt_path': str(self.failed_path),
            'working_timeline_id': 'working', 'music_receipt_path': str(self.music_path),
            'error': 'native source clock audio attachment range is unverified',
            'import_response': {'clips': [{'id': 'audio-media', 'file_path': str(self.wav)}]},
            'append_response': {'count': 1, 'items': [{'timeline_item_id': 'audio-item'}],
                'verified_operation': {'verified': True, 'verification_status': 'readback_verified',
                    'readback': {'before': before, 'after': after, 'item_count_delta': 1}}}}
        self.persist_failed()
        self.samples = {'sample_rate': 48000, 'sample_frames': 720720, 'channels': 2,
            'sample_width': 3, 'duration': '3003/200', 'file_sha256': 'a' * 64, 'size_bytes': 7}
        self.music['soundtrack_sha256'] = audio.soundtrack_digest(self.wav)
        self.samples['file_sha256'] = self.music['soundtrack_sha256']
        self.music_path.write_text(json.dumps(self.music))
        (self.job / 'music-current.json').write_text(json.dumps(self.music))

    def persist_failed(self):
        self.failed_path.write_text(json.dumps(self.failed))
        (self.job / 'music-apply-attempt.json').write_text(json.dumps(self.failed))

    async def call(self, tool, action, params=None):
        return await apply_tests.OpenMontageMusicApplyTests.call(self, tool, action, params)

    async def inspect(self, *, snapshots=None):
        with (patch.object(preview, 'checked_picture', return_value=self.checked),
              patch.object(preview, 'inspect_live', new=AsyncMock(side_effect=snapshots or
                  [(self.current, ['candidate'], self.geometry)] * 2)),
              patch.object(clock, 'pcm_sample_clock', return_value=self.samples)):
            return await recovery.reinspect_applied_music(self.call, self.job, self.receipt,
                                                          'sha', str(self.failed_path))

    async def test_existing_append_recovered_without_any_native_write_or_old_receipt_rewrite(self):
        old = {p: p.read_bytes() for p in [self.failed_path, self.job / 'music-apply-attempt.json']}
        value = await self.inspect()
        self.assertEqual(value['status'], 'soundtrack_applied_pending_listening_render')
        self.assertFalse(value['native_edits_performed'])
        self.assertNotIn('original_unchanged', value)
        self.assertEqual(value['audio_review'], 'audio_not_reviewed')
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.assertEqual(audio.applied_music_state(self.job, 'sha')['music_apply_receipt_path'], value['receipt_path'])
        self.assertFalse({'append_to_timeline', 'safe_import_media', 'add_track', 'save', 'set_current',
                          'export_project', 'safe_execute_delivery'} & {row[1] for row in self.calls})
        with self.assertRaisesRegex(ValueError, 'already has a recovery'):
            await self.inspect()

    async def test_lost_append_response_or_unverified_delta_cannot_be_recovered(self):
        for field, change in [('count', 2), ('items', []), ('verified_operation', {})]:
            original = copy.deepcopy(self.failed)
            self.failed['append_response'][field] = change; self.persist_failed()
            with self.subTest(field=field), self.assertRaises(ValueError): await self.inspect()
            self.failed = original; self.persist_failed()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.job / 'music-apply-recovery-current.json').exists())

    async def test_duplicate_audio_mute_relink_and_changed_geometry_cannot_be_adopted(self):
        self.tracks[0]['items'] = [{'id': 'extra'}]
        with self.assertRaisesRegex(ValueError, 'differs'): await self.inspect()
        self.tracks[0]['items'] = []
        self.overrides['get_track_enabled'] = {'enabled': False}
        with self.assertRaisesRegex(ValueError, 'muted'): await self.inspect()
        self.overrides.clear(); self.properties['File Path'] = '/other.wav'
        with self.assertRaisesRegex(ValueError, 'relinked'): await self.inspect()
        self.properties['File Path'] = str(self.wav)
        with self.assertRaisesRegex(ValueError, 'picture changed'):
            await self.inspect(snapshots=[(self.current, ['candidate'], [{'transform': {}, 'crop': {}}])])
        self.assertFalse((self.job / 'music-apply-recovery-current.json').exists())

    async def test_wrong_native_sample_endpoint_and_late_picture_change_are_not_success(self):
        self.overrides['get_source_end_time'] = {'time': 15.015 + 1 / 48000}
        with self.assertRaisesRegex(ValueError, 'actual source'): await self.inspect()
        self.overrides.clear()
        with self.assertRaisesRegex(ValueError, 'changed during'):
            await self.inspect(snapshots=[(self.current, ['candidate'], self.geometry),
                                         (self.current, ['different'], self.geometry)])
        self.assertFalse((self.job / 'music-apply-recovery-current.json').exists())

    async def test_changed_failed_receipt_invalidates_published_recovery(self):
        await self.inspect()
        self.failed['error'] = 'different failure'; self.persist_failed()
        with self.assertRaisesRegex(ValueError, 'no longer binds'):
            audio.applied_music_state(self.job, 'sha')

    async def test_cross_job_path_or_existing_export_rejected_without_native_calls(self):
        with self.assertRaises(ValueError):
            recovery.failed_attempt(self.job, 'other-sha', str(self.failed_path))
        (self.job / 'final-current.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'export attempt'): await self.inspect()
        self.assertEqual(self.calls, [])

    async def test_same_size_pcm_content_change_and_half_sample_tie_do_not_recover(self):
        self.samples['file_sha256'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'content is not bound'): await self.inspect()
        self.samples['file_sha256'] = self.music['soundtrack_sha256']
        # Rounded-probe gate can admit this half-sample tie; exact PCM gate cannot.
        self.overrides['get_source_end_time'] = {'time': 15.015 + 0.5 / 48000}
        with self.assertRaises(ValueError): await self.inspect()
        self.assertFalse((self.job / 'music-apply-recovery-current.json').exists())

    async def test_recovery_json_uses_explicit_utf8_under_native_ascii_locale(self):
        self.failed['error'] = '配乐原生核对失败'
        text = json.dumps(self.failed, ensure_ascii=False)
        self.failed_path.write_text(text, encoding='utf-8')
        (self.job / 'music-apply-attempt.json').write_text(text, encoding='utf-8')
        original = Path.read_text
        def ascii_default(path, encoding=None, errors=None):
            return original(path, encoding=encoding or 'ascii', errors=errors)
        with patch.object(Path, 'read_text', ascii_default):
            result = await self.inspect()
            self.assertEqual(result['status'], 'soundtrack_applied_pending_listening_render')
