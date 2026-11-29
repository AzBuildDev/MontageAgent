import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.resolve_recovery_environment import inspect_recovery_environment, validate_recorded_recovery_environment, CACHE_KEY


class EnvironmentObservationTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.home=Path(temp.name).resolve();self.cache=self.home/'Movies/DaVinci/CacheClip';self.cache.mkdir(parents=True)
        self.baseline={k:{} for k in ('context','project','inventory','structure','inspection','source_color','grades','gallery')}
        self.baseline.update(rendering=False,timelines=[],settings={CACHE_KEY:'','colorSpace':'PQ'},
            view={'page':'edit','timecode':'01:00:29:59'})
        self.current=copy.deepcopy(self.baseline);self.current['settings'][CACHE_KEY]=str(self.cache)
        self.current['view']={'page':'color','timecode':'01:00:06:00'}
        self.home_patch=patch('pathlib.Path.home',return_value=self.home);self.home_patch.start();self.addCleanup(self.home_patch.stop)

    def inspect(self):
        return inspect_recovery_environment(self.baseline,[self.current,copy.deepcopy(self.current)])

    def test_explicit_cache_and_view_preserve_inputs_without_granting_authority(self):
        original=copy.deepcopy(self.baseline);result=self.inspect()
        self.assertEqual(self.baseline,original)
        self.assertFalse(result['recovery_authorized']);self.assertFalse(result['grade_body_verified'])
        self.assertFalse(result['current_live_verified']);self.assertEqual(result['native_writes'],0)
        self.assertEqual(result['cache_difference']['observed'],str(self.cache))

    def test_every_other_snapshot_boundary_and_extra_keys_remain_strict(self):
        for field in ('context','project','inventory','structure','inspection','source_color','grades','gallery'):
            with self.subTest(field=field):
                changed=copy.deepcopy(self.current);changed[field]['unexpected']='changed'
                with self.assertRaisesRegex(ValueError,'beyond'):
                    inspect_recovery_environment(self.baseline,[changed,copy.deepcopy(changed)])
        for key in ('colorSpace','perfOtherCache'):
            changed=copy.deepcopy(self.current);changed['settings'][key]='different'
            with self.assertRaisesRegex(ValueError,'beyond'):
                inspect_recovery_environment(self.baseline,[changed,copy.deepcopy(changed)])

    def test_unstable_rendering_incomplete_and_different_cache_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'identical'):
            inspect_recovery_environment(self.baseline,[self.current,self.baseline])
        for field,value in (('rendering',True),('view',{'page':'invalid','timecode':'x'})):
            changed=copy.deepcopy(self.current);changed[field]=value
            with self.assertRaises(ValueError):inspect_recovery_environment(self.baseline,[changed,changed])
        self.current['settings'][CACHE_KEY]=str(self.home/'other')
        with self.assertRaisesRegex(ValueError,'outside'):self.inspect()

    def test_redirected_cache_directory_is_rejected(self):
        self.cache.rmdir();other=self.home/'other';other.mkdir();self.cache.symlink_to(other,target_is_directory=True)
        with self.assertRaisesRegex(ValueError,'outside'):self.inspect()

    def test_recorded_cache_timestamps_are_historical_but_identity_is_required(self):
        observation={**self.inspect(),'readbacks':[self.current,copy.deepcopy(self.current)]}
        original=copy.deepcopy(observation)
        (self.cache/'new-cache-entry').write_text('cache')
        self.assertEqual(validate_recorded_recovery_environment(self.baseline,observation),
                         {k:v for k,v in original.items() if k!='readbacks'})
        self.assertEqual(observation,original)
        for index in (0,1,4,5):
            altered=copy.deepcopy(observation);altered['cache_difference']['directory_stamp'][index]+=1
            with self.subTest(index=index),self.assertRaisesRegex(ValueError,'identity differs'):
                validate_recorded_recovery_environment(self.baseline,altered)
        for stamp in (None,[],[0]*5,[True]*6,[-1]*6):
            altered=copy.deepcopy(observation);altered['cache_difference']['directory_stamp']=stamp
            with self.subTest(stamp=stamp),self.assertRaises(ValueError):
                validate_recorded_recovery_environment(self.baseline,altered)

    def test_recorded_cache_validation_does_not_relax_settings_or_snapshot(self):
        observation={**self.inspect(),'readbacks':[self.current,copy.deepcopy(self.current)]}
        observation['observed_snapshot_sha256']='0'*64
        with self.assertRaisesRegex(ValueError,'evidence differs'):
            validate_recorded_recovery_environment(self.baseline,observation)


class LockedObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_observation_keeps_pending_authority_and_rejects_context_change(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts.resolve_recovery_environment import observe_recovery_environment
        fixture=EnvironmentObservationTests('test_explicit_cache_and_view_preserve_inputs_without_granting_authority')
        fixture.setUp();self.addCleanup(fixture.doCleanups)
        root=fixture.home;job=root/'work/openmontage-app-test';job.mkdir(parents=True)
        plan=job/'assembly-plan.json';plan.write_text('{}')
        lock=root/'work/.resolve-internal-host.lock';lock.touch(mode=0o600)
        journal=job/'native-official-capture-test';journal.mkdir()
        digest='a'*64;context={'project_id':'p','timeline_id':'t'}
        baseline=copy.deepcopy(fixture.baseline);baseline['context']=context
        current=copy.deepcopy(fixture.current);current['context']=context
        active={'format':'montage-active-native-write-1','operation_id':'operation-0005',
                'job_id':job.name,'plan_sha256':digest,'journal_directory':str(journal),'expected_context':context}
        session={'format':'montage-official-native-session-1','job_id':job.name,'plan_sha256':digest,
                 'journal_directory':str(journal),'owner_pid':123456789}
        paths=[root/'work/.resolve-active-native-write.json',root/'work/.resolve-official-native-session.json']
        for p,value in zip(paths,(active,session)):p.write_text(json.dumps(value));p.chmod(0o600)
        original=[p.read_bytes() for p in paths]
        backend=SimpleNamespace(job=job,baseline=baseline,expected_context=context,sources={},
            _check_anchors=lambda:None,_check_scope=lambda value:None,_snapshot_params=lambda:{'full':True})
        client=AsyncMock();client.__aenter__.return_value=client
        client._fixed_script.return_value={'value':current,'context':context}
        with patch('scripts.resolve_recovered_timeline_backend.RecoveredTimelineBackend',return_value=backend), \
             patch('scripts.resolve_official_mcp.OfficialMCP',return_value=client), \
             patch('os.kill',side_effect=ProcessLookupError):
            result=await observe_recovery_environment(root,plan,digest)
            self.assertTrue(result['original_authority_preserved']);self.assertFalse(result['recovery_authorized'])
            self.assertEqual(client._fixed_script.await_count,2)
            client._fixed_script.return_value={'value':current,'context':{'project_id':'other','timeline_id':None}}
            with self.assertRaisesRegex(ValueError,'native context differs'):
                await observe_recovery_environment(root,plan,digest)
        self.assertEqual([p.read_bytes() for p in paths],original)
