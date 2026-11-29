import copy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts.resolve_backend import canonical
from scripts.resolve_production_backend import _sha
from scripts.resolve_pending_quarantine import (PUBLICATION, parse_kernel_boot,
    quarantine_pending_capture, validate_environment_publication)
from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
from scripts.resolve_recovered_delivery_backend import RecoveredMusicDeliveryBackend
import tests.test_resolve_pending_recovery_verify as fixture


class QuarantineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f=fixture.PendingVerificationTests('test_complete_records_verify_without_granting_retirement')
        await self.f.asyncSetUp();self.addCleanup(self.f.doCleanups)
        f=self.f;f.backend._check_scope=lambda value:None
        (f.root/'work/.resolve-internal-host.lock').touch(mode=0o600)
        self.boot={'source':'local_kernel_kern.boottime','raw':'{ sec = 100, usec = 0 } Test boot\n','epoch':100.0}
        self.client=AsyncMock();self.client.__aenter__.return_value=self.client
        self.client._fixed_script.return_value={'context':f.context,'value':copy.deepcopy(f.snapshot)}
        patches=[patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=f.backend),
            patch('scripts.resolve_recovered_timeline_backend.RecoveredTimelineBackend',return_value=f.backend),
            patch('scripts.resolve_pending_recovery_verify._drp_artifact',side_effect=f.artifact),
            patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value=f.proof),
            patch('scripts.openmontage_source_clock.verify_source_clock',return_value=[]),
            patch('scripts.resolve_pending_quarantine.kernel_boot_observation',return_value=self.boot),
            patch('scripts.resolve_official_mcp.OfficialMCP',return_value=self.client),
            patch('scripts.resolve_official_mcp.OFFICIAL_BINARY',f.plan),
            patch('scripts.resolve_internal_transport.client_code_sha256',return_value='a'*64),
            patch('os.kill',side_effect=ProcessLookupError)]
        for p in patches:p.start();self.addCleanup(p.stop)

    async def run_quarantine(self):
        f=self.f
        return await quarantine_pending_capture(f.root,f.plan,f.digest,f.directory)

    def validate(self,**kwargs):
        f=self.f
        return validate_environment_publication(f.root,f.plan,f.digest,**kwargs)

    def pair(self):
        return [self.f.root/'work'/n for n in ('.resolve-active-native-write.json','.resolve-official-native-session.json')]

    async def test_complete_quarantine_publishes_before_removal_and_never_retries(self):
        result=await self.run_quarantine()
        self.assertEqual(result['original_capture_status'],'unknown')
        self.assertFalse(result['original_attempt_retry_allowed'])
        self.assertEqual(result['native_mutations'],0)
        self.assertFalse(any(p.exists() for p in self.pair()))
        checked=self.validate();self.assertEqual(checked['baseline'],self.f.snapshot)
        self.assertFalse(checked['picture_approved'])
        self.assertEqual(self.client._fixed_script.await_count,2)
        self.assertTrue(all('snapshot' in call.args[0] for call in self.client._fixed_script.await_args_list))
        for path in self.pair():
            name='original-active-authority.json' if 'active-native' in path.name else 'original-session-authority.json'
            self.assertEqual((Path(result['quarantine_directory'])/name).read_bytes(),self.f.original[str(path)])
        with self.assertRaisesRegex(ValueError,'no replay'):await self.run_quarantine()
        self.assertEqual(self.client._fixed_script.await_count,2)

    async def test_live_owner_and_no_reboot_stop_before_native_reads(self):
        with patch('os.kill',return_value=None):
            with self.assertRaisesRegex(ValueError,'still alive'):await self.run_quarantine()
        self.boot.update(raw='{ sec = 1, usec = 0 } Earlier boot\n',epoch=1.0)
        with self.assertRaisesRegex(ValueError,'does not precede'):await self.run_quarantine()
        self.assertEqual(self.client._fixed_script.await_count,0)
        self.assertTrue(all(p.exists() for p in self.pair()))

    async def test_changed_or_unstable_native_snapshot_preserves_pair(self):
        other=copy.deepcopy(self.f.snapshot);other['settings']['unexpected']='x'
        self.client._fixed_script.return_value={'context':self.f.context,'value':other}
        with self.assertRaises(ValueError):await self.run_quarantine()
        self.assertTrue(all(p.exists() for p in self.pair()))
        self.assertFalse((self.f.job/PUBLICATION).exists())

    async def test_ack_loss_preserves_pair_without_replay(self):
        self.client._fixed_script.side_effect=TimeoutError('lost read response')
        with self.assertRaises(TimeoutError):await self.run_quarantine()
        self.assertEqual(self.client._fixed_script.await_count,1)
        self.assertTrue(all(p.exists() for p in self.pair()))

    async def test_authority_tamper_during_await_prevents_publication(self):
        async def changed(script):
            self.pair()[0].write_text('{}')
            return {'context':self.f.context,'value':copy.deepcopy(self.f.snapshot)}
        self.client._fixed_script.side_effect=changed
        with self.assertRaisesRegex(ValueError,'evidence changed'):await self.run_quarantine()
        self.assertTrue(all(p.exists() for p in self.pair()))
        self.assertFalse((self.f.job/PUBLICATION).exists())

    async def test_failure_publishing_keeps_both_original_markers(self):
        from scripts.resolve_production_backend import _event
        def fail(path,value):
            if Path(path).name==PUBLICATION:raise OSError('disk full')
            return _event(path,value)
        with patch('scripts.resolve_pending_quarantine._event',side_effect=fail):
            with self.assertRaises(OSError):await self.run_quarantine()
        self.assertTrue(all(p.exists() for p in self.pair()))
        self.assertFalse((self.f.job/PUBLICATION).exists())

    async def test_publication_write_ack_loss_keeps_both_markers(self):
        from scripts.resolve_production_backend import _event
        def failed_ack(path,value):
            _event(path,value)
            if Path(path).name==PUBLICATION:raise OSError('publication fsync acknowledgement lost')
        with patch('scripts.resolve_pending_quarantine._event',side_effect=failed_ack):
            with self.assertRaises(OSError):await self.run_quarantine()
        self.assertTrue(all(p.exists() for p in self.pair()))
        self.validate(retained_authority=True)

    async def test_sync_failure_after_pair_removal_retains_a_valid_durable_publication(self):
        from scripts.resolve_pending_quarantine import _sync
        def fail(directory):
            if Path(directory)==self.f.root/'work':raise OSError('final directory fsync failed')
            return _sync(directory)
        with patch('scripts.resolve_pending_quarantine._sync',side_effect=fail):
            with self.assertRaises(OSError):await self.run_quarantine()
        self.assertFalse(any(p.exists() for p in self.pair()))
        self.assertEqual(self.validate()['baseline'],self.f.snapshot)

    async def test_pending_host_gate_precedes_environment_bind_and_native_client(self):
        backend=object.__new__(RecoveredTimelineBackend);backend.workspace=self.f.root
        backend._check_anchors=Mock();backend._bind_environment=Mock();backend.client=None
        (self.f.job/PUBLICATION).write_text('{}')
        with self.assertRaisesRegex(ValueError,'已有原生写入'):await backend.__aenter__()
        backend._bind_environment.assert_not_called();backend._check_anchors.assert_not_called()
        self.client.__aenter__.assert_not_awaited()

    async def test_historical_environment_load_preserves_a_new_session_and_cannot_admit_writes(self):
        await self.run_quarantine()
        marker=self.pair()[1];marker.write_text('{"new_session":"in_progress"}')
        before=marker.read_bytes();checked=self.validate()
        self.assertEqual(marker.read_bytes(),before);self.assertFalse(checked['picture_approved'])
        from scripts.resolve_internal_instance import host_instance
        with self.assertRaisesRegex(ValueError,'已有原生写入'):
            with host_instance(self.f.root):pass

    async def test_session_unlink_failure_keeps_pair_and_valid_retained_publication(self):
        original=os.unlink
        def fail(path,*args,**kwargs):
            if Path(path)==self.pair()[1]:raise OSError('unlink refused')
            return original(path,*args,**kwargs)
        with patch('os.unlink',side_effect=fail):
            with self.assertRaises(OSError):await self.run_quarantine()
        self.assertTrue(all(p.exists() for p in self.pair()))
        self.validate(retained_authority=True)
        # File-only historical validation never opens the native admission gate.
        self.assertFalse(self.validate()['picture_approved'])
        from scripts.resolve_internal_instance import host_instance
        with self.assertRaisesRegex(ValueError,'已有原生写入'):
            with host_instance(self.f.root):pass

    async def test_active_unlink_failure_keeps_blocker_and_durable_publication(self):
        original=os.unlink
        def fail(path,*args,**kwargs):
            if Path(path)==self.pair()[0]:raise OSError('active unlink refused')
            return original(path,*args,**kwargs)
        with patch('os.unlink',side_effect=fail):
            with self.assertRaises(OSError):await self.run_quarantine()
        self.assertTrue(self.pair()[0].exists());self.assertFalse(self.pair()[1].exists())
        self.assertTrue((self.f.job/PUBLICATION).exists())

    async def test_published_anchor_tamper_after_validation_prevents_retirement(self):
        from scripts.resolve_navigation_binding import _check_sources
        def changed(backend):
            _check_sources(backend)
            pointer=self.f.job/PUBLICATION
            if pointer.exists():pointer.write_text('{}')
        with patch('scripts.resolve_navigation_binding._check_sources',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'publication .*changed'):await self.run_quarantine()
        self.assertTrue(all(p.exists() for p in self.pair()))

    async def test_foreign_marker_written_during_final_anchor_hashes_is_preserved(self):
        from scripts.resolve_pending_quarantine import validate_environment_publication as validate
        phase={'validated':False,'changed':False}
        def validated(*args,**kwargs):
            result=validate(*args,**kwargs);phase['validated']=True;return result
        def changing_hash(path):
            if phase['validated'] and not phase['changed']:
                self.pair()[0].write_bytes(canonical({'foreign_authority':'new-write'}));phase['changed']=True
            return _sha(path)
        with patch('scripts.resolve_pending_quarantine.validate_environment_publication',side_effect=validated), \
             patch('scripts.resolve_production_backend._sha',side_effect=changing_hash):
            with self.assertRaisesRegex(ValueError,'original authority changed'):await self.run_quarantine()
        self.assertTrue(phase['changed']);self.assertTrue(all(p.exists() for p in self.pair()))
        self.assertEqual(json.loads(self.pair()[0].read_text()),{'foreign_authority':'new-write'})

    async def test_same_bytes_replacement_during_final_hashes_is_preserved(self):
        from scripts.resolve_pending_quarantine import validate_environment_publication as validate
        phase={'validated':False,'changed':False}
        def validated(*args,**kwargs):
            result=validate(*args,**kwargs);phase['validated']=True;return result
        def changing_hash(path):
            if phase['validated'] and not phase['changed']:
                marker=self.pair()[0];raw=marker.read_bytes();marker.rename(marker.with_suffix('.preserved'))
                marker.write_bytes(raw);marker.chmod(0o600);phase['changed']=True
            return _sha(path)
        with patch('scripts.resolve_pending_quarantine.validate_environment_publication',side_effect=validated), \
             patch('scripts.resolve_production_backend._sha',side_effect=changing_hash):
            with self.assertRaisesRegex(ValueError,'original authority changed'):await self.run_quarantine()
        self.assertTrue(phase['changed']);self.assertTrue(all(p.exists() for p in self.pair()))

    async def test_active_replacement_between_pair_removals_is_preserved(self):
        unlink=os.unlink
        def changing_unlink(path,*args,**kwargs):
            result=unlink(path,*args,**kwargs)
            if Path(path)==self.pair()[1]:self.pair()[0].write_text('{"foreign":"active"}')
            return result
        with patch('os.unlink',side_effect=changing_unlink):
            with self.assertRaisesRegex(ValueError,'original authority changed'):await self.run_quarantine()
        self.assertTrue(self.pair()[0].exists());self.assertFalse(self.pair()[1].exists())

    async def test_outer_loader_rejects_archive_replacement_after_inner_verification(self):
        result=await self.run_quarantine();archive=Path(result['quarantine_directory'])
        from scripts.resolve_pending_quarantine import verify_pending_recovery_proof as verify
        phase={'verified':False}
        def checked(*args,**kwargs):
            value=verify(*args,**kwargs);phase['verified']=True;return value
        def changed():
            if phase['verified']:
                moved=archive.with_name('preserved-archive');archive.rename(moved)
                archive.symlink_to(moved,target_is_directory=True)
        self.f.backend._check_anchors=changed
        with patch('scripts.resolve_pending_quarantine.verify_pending_recovery_proof',side_effect=checked):
            with self.assertRaisesRegex(ValueError,'canonical'):self.validate()

    async def test_publication_tamper_during_last_boot_read_preserves_both_markers(self):
        calls=0
        def changed():
            nonlocal calls
            calls+=1
            if calls==3:(self.f.job/PUBLICATION).write_text('{}')
            return self.boot
        with patch('scripts.resolve_pending_quarantine.kernel_boot_observation',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'publication or source changed'):await self.run_quarantine()
        self.assertEqual(calls,3);self.assertTrue(all(p.exists() for p in self.pair()))

    async def test_recovered_bind_hook_uses_publication_only_after_explicit_call(self):
        result=await self.run_quarantine()
        backend=self.f.backend;backend.anchors={};backend._assert_live=lambda snapshot:None
        backend.color_binding={'format':'montage-recovered-color-child-binding-1'}
        backend.plan_path=self.f.plan
        RecoveredTimelineBackend._bind_environment(backend)
        self.assertIn(str(self.f.job/PUBLICATION),backend.anchors)
        self.assertIn(str(Path(result['quarantine_directory'])/'original-active-authority.json'),backend.anchors)
        value=json.loads((self.f.job/PUBLICATION).read_text());value['picture_approved']=True
        (self.f.job/PUBLICATION).write_bytes(canonical(value))
        with self.assertRaises(ValueError):RecoveredTimelineBackend._bind_environment(backend)

    async def test_post_music_delivery_adopts_base_environment_without_rejecting_published_audio(self):
        await self.run_quarantine()
        delivery=object.__new__(RecoveredMusicDeliveryBackend)
        delivery.__dict__.update(self.f.backend.__dict__)
        delivery.plan_path=self.f.plan;delivery.anchors={}
        delivery.color_binding={'format':'montage-recovered-color-child-binding-1'}
        post_music=copy.deepcopy(self.f.snapshot)
        post_music['structure']['tracks']['audio']={'tracks':[{'items':[{'id':'published-music-item'}]}]}
        delivery.delivery_snapshot=post_music
        delivery._assert_live(post_music)
        delivery._bind_environment()
        self.assertEqual(delivery.baseline,self.f.snapshot)
        self.assertIn(str(self.f.job/PUBLICATION),delivery.anchors)
        delivery._assert_live(post_music)
        changed=copy.deepcopy(post_music)
        changed['structure']['tracks']['audio']['tracks'][0]['items'][0]['id']='foreign-music'
        with self.assertRaises(ValueError):delivery._assert_live(changed)


class BootParsingTests(unittest.TestCase):
    def test_invalid_kernel_records_are_rejected(self):
        self.assertEqual(parse_kernel_boot('{ sec = 100, usec = 123456 } Test\n'),100.123456)
        for raw in ('','{ sec = 0, usec = 0 } Test','{ sec = 10, usec = 1000000 } Test',None,'x'*257):
            with self.subTest(raw=raw),self.assertRaises(ValueError):parse_kernel_boot(raw)
