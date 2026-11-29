import copy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import test_resolve_music_reconciliation_proof as proof_fixture
from scripts import resolve_music_reconciliation_publication as publication
from scripts.resolve_music_reconciliation_proof import prepare_music_reconciliation_proof
from scripts.resolve_music_publication import validated_music_publication
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_production_backend import _sha


class MusicPublicationTests(unittest.IsolatedAsyncioTestCase):
    proof_case=proof_fixture.MusicProofTests
    async def asyncSetUp(self):
        self.f = self.proof_case('test_complete_two_export_proof_is_independently_verified_and_repeat_is_file_only')
        self.f.setUp(); self.addCleanup(self.f.doCleanups)
        # The existing prefix fixture uses a minimal item; retain normal receipt fields.
        self.item = self.f.prefix['observed_snapshot']['structure']['tracks']['audio']['tracks'][1]['items'][0]
        self.assertIn('name', self.item)
        self.root = self.f.f.root; self.job = self.f.f.job; self.plan = self.f.f.plan; self.digest = self.f.f.digest
        self.client = self.f.client
        self.patches = [patch.object(publication, 'OfficialMCP', return_value=self.client),
            patch.object(publication, 'client_code_sha256', return_value='7'*64),
            patch.object(publication, '_sha', side_effect=self.f.sha)]
        for p in self.patches: p.start(); self.addCleanup(p.stop)
        await prepare_music_reconciliation_proof(self.root, self.plan, self.digest)
        self.original_unknown = (self.f.f.journal/'operation-0006.unknown.json').read_bytes()

    async def publish(self):
        return await publication.publish_reconciled_music(self.root, self.plan, self.digest)

    def directory(self):
        return Path(json.loads((self.job/publication.INTENT).read_text())['journal_directory'])

    def assert_original_unknown(self):
        self.assertEqual((self.f.f.journal/'operation-0006.unknown.json').read_bytes(), self.original_unknown)
        self.assertFalse((self.f.f.journal/'operation-0006.verified.json').exists())
        self.assertEqual(self.f.writes, ['grade','clock'])

    async def test_publish_preserves_unknown_and_exports_only_original_two_proofs(self):
        candidate = await self.publish()
        result = validated_music_publication(self.root, self.job, self.digest, candidate)
        self.assertEqual(result['source_time_value']['source_end_seconds'], 1.0)
        self.assertEqual(result['candidate']['official_music']['format'], publication.FORMAT)
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        self.assertFalse((self.root/'work'/OFFICIAL_NATIVE_SESSION).exists())
        for name, data in self.f.original.items():
            saved = next(v[1] for v in publication.PAIR.values() if v[0] == name)
            self.assertEqual((self.directory()/'authority'/saved).read_bytes(), data)
        self.assert_original_unknown()

    async def test_completed_reentry_never_removes_another_tasks_authority(self):
        candidate = await self.publish(); opened = self.f.client_opens
        for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION):
            self.f.f.write(self.root/'work'/name, {'foreign': True})
        self.assertEqual(await self.publish(), candidate)
        self.assertEqual(self.f.client_opens, opened)
        for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION):
            self.assertEqual(json.loads((self.root/'work'/name).read_text()), {'foreign': True})

    async def test_each_completed_record_boundary_resumes_same_transaction(self):
        # Interrupt at the pointer, then at ready, then after both unlinks before seal.
        for filename in ('music-apply-attempt.json', 'publication-ready.json', 'publication-seal.json'):
            original = publication._event
            def fail(path, value):
                if path.name == filename: raise RuntimeError('injected interruption')
                return original(path, value)
            with patch.object(publication, '_event', side_effect=fail):
                with self.assertRaisesRegex(RuntimeError, 'interruption'): await self.publish()
            directory = self.directory()
            if filename != 'music-apply-attempt.json':
                candidate = json.loads((self.job/'music-apply-attempt.json').read_text())
                with self.assertRaises(ValueError):
                    validated_music_publication(self.root,self.job,self.digest,candidate)
            self.assert_original_unknown()
        await self.publish()
        self.assertEqual(self.directory(), directory)

    async def test_interrupted_between_authority_unlinks_resumes_without_replay(self):
        original = os.unlink
        def fail(path, *args, **kwargs):
            if Path(path) == self.root/'work'/ACTIVE_NATIVE_WRITE: raise RuntimeError('interrupt active unlink')
            return original(path, *args, **kwargs)
        with patch.object(publication.os, 'unlink', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'interrupt'): await self.publish()
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        self.assertFalse((self.root/'work'/OFFICIAL_NATIVE_SESSION).exists())
        await self.publish(); self.assert_original_unknown()

    async def test_foreign_marker_during_last_runtime_hash_is_not_deleted(self):
        original = self.f.sha; changed = False
        def change(path):
            nonlocal changed
            if Path(path) == Path(publication.OFFICIAL_BINARY) and not (self.root/'work'/OFFICIAL_NATIVE_SESSION).exists() and not changed:
                self.f.f.write(self.root/'work'/ACTIVE_NATIVE_WRITE, {'foreign': True}); changed = True
            return original(path)
        with patch.object(publication, '_sha', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'foreign'): await self.publish()
        self.assertTrue(changed)
        self.assertEqual(json.loads((self.root/'work'/ACTIVE_NATIVE_WRITE).read_text()), {'foreign': True})
        self.assertFalse((self.directory()/'publication-seal.json').exists())

    async def test_same_bytes_replaced_authority_inode_is_rejected(self):
        original = publication._preserve_bytes
        def change(source, target, expected):
            original(source, target, expected)
            raw = source.read_bytes(); source.unlink(); source.write_bytes(raw); source.chmod(0o600)
        with patch.object(publication, '_preserve_bytes', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'foreign'): await self.publish()
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_missing_active_with_retained_session_is_rejected(self):
        original = publication._event
        def stop(path, value):
            original(path, value)
            if path.name == publication.INTENT: raise RuntimeError('stop')
        with patch.object(publication, '_event', side_effect=stop):
            with self.assertRaises(RuntimeError): await self.publish()
        (self.root/'work'/ACTIVE_NATIVE_WRITE).unlink()
        with self.assertRaisesRegex(ValueError, 'order'): await self.publish()

    async def test_new_native_snapshot_drift_blocks_retirement(self):
        self.f.prefix['observed_snapshot']['view']['page'] = 'deliver'
        with self.assertRaisesRegex(ValueError, 'current timeline'): await self.publish()
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        self.assertFalse((self.job/'music-apply-attempt.json').exists())

    async def test_completed_seal_and_unknown_tampering_are_rejected(self):
        candidate = await self.publish()
        self.f.f.write(self.directory()/'publication-seal.json', {'forged': True})
        with self.assertRaisesRegex(ValueError, 'seal'):
            validated_music_publication(self.root,self.job,self.digest,candidate)

    async def test_extra_archive_member_is_rejected(self):
        candidate = await self.publish()
        (self.directory()/'authority'/'extra').write_text('extra')
        with self.assertRaisesRegex(ValueError, 'extra'):
            validated_music_publication(self.root,self.job,self.digest,candidate)

    async def test_last_inventory_callback_cannot_change_pointer(self):
        candidate = await self.publish(); original = publication._inventory; called = 0
        def change(path):
            nonlocal called
            result = original(path)
            if Path(path) == self.directory()/'authority':
                called += 1
                if called == 3:
                    self.f.f.write(self.job/'music-apply-attempt.json', {'foreign': True})
            return result
        with patch.object(publication, '_inventory', side_effect=change):
            with self.assertRaises(ValueError):
                validated_music_publication(self.root,self.job,self.digest,candidate)

    async def test_unknown_publication_format_never_uses_either_loader(self):
        with self.assertRaisesRegex(ValueError, 'unknown official'):
            validated_music_publication(self.root,self.job,self.digest,{'official_music':{'format':'future'}})

    async def test_proof_insertion_during_retirement_hash_keeps_active_marker(self):
        original = self.f.sha; changed = False
        def change(path):
            nonlocal changed
            if Path(path) == Path(publication.OFFICIAL_BINARY) and not (self.root/'work'/OFFICIAL_NATIVE_SESSION).exists() and not changed:
                (self.f.directory()/'operation-0003.unknown.json').write_text('{}'); changed = True
            return original(path)
        with patch.object(publication, '_sha', side_effect=change):
            with self.assertRaisesRegex(ValueError, 'inventory'): await self.publish()
        self.assertTrue(changed)
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        self.assertFalse((self.directory()/'publication-seal.json').exists())

    async def test_advice_never_reopens_import_and_partial_proof_is_blocked(self):
        state = publication.reconciliation_advice(self.job, self.digest)
        self.assertEqual(state['music_reconciliation_state'], 'ready_to_publish')
        self.assertEqual(state['music_apply_status'], 'official_music_requires_inspection')
        (self.f.directory()/'operation-0003.unknown.json').write_text('{}')
        self.assertEqual(publication.reconciliation_advice(self.job,self.digest)['music_reconciliation_state'], 'blocked')



class NormalMusicPublicationTests(MusicPublicationTests):
    proof_case=proof_fixture.NormalMusicProofTests
