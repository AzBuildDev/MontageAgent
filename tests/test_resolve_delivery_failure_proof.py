"""Getter-only failure proof with fully synthetic native observations."""
import copy,json,unittest
from pathlib import Path
from unittest.mock import patch
from tests import test_resolve_delivery_failure as fixtures
from scripts import resolve_delivery_failure_proof as proof
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_official_actions import compile_action
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION


class DeliveryFailureProofTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f=fixtures.FailedDeliveryPrefixTests('test_complete_prefix_preserves_unknown_partial_and_has_no_terminal_or_retry_authority')
        self.f._callCleanup=unittest.TestCase._callCleanup.__get__(self.f)
        self.addCleanup(self.f.doCleanups);await self.f.asyncSetUp()
        self.root=self.f.root;self.job=self.f.job;self.plan=self.f.plan;self.digest=self.f.digest
        self.prefix=self.f.verify();self.opens=0;self.reads=0;self.bad=None;outer=self
        self.markers={n:(self.root/'work'/n).read_bytes() for n in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)}
        class Client:
            async def __aenter__(self):outer.opens+=1;self.closed=False;return self
            async def __aexit__(self,*args):
                if outer.bad=='close':raise ConnectionError('injected close failure')
                self.closed=True
            def close_evidence(self):
                return {'client_close_completed':self.closed,'parent_exit_observed':self.closed,
                    'process_group_cleanup_attempted':True,'all_children_exit_verified':False,'resolve_side_quiescence_verified':False}
            async def _fixed_script(self,script):
                for name,production,tool,action,args in [proof._requests(outer.prefix)[outer.reads]]:
                    spec,expected,_=(compile_production_action(tool,action,args,outer.prefix['context']) if production
                                     else compile_action(tool,action,args))
                    if expected!=script:continue
                    outer.reads+=1
                    if spec.writes:raise AssertionError('failure observer attempted native mutation')
                    context=outer.prefix['context']
                    if name=='connection':return {'identity':{**context,'project_name':'Project','timeline_name':'Timeline'},
                        'database_type':'Disk','resolve_version':'21.1.0.14'}
                    if name.startswith('snapshot'):
                        value=copy.deepcopy(outer.prefix['preflight']);value['view']={'page':'deliver','timecode':value['structure']['start_timecode']}
                        if outer.bad=='view':value['view']['page']='edit'
                        return {'context':context,'value':value}
                    if name.startswith('queue'):
                        old=copy.deepcopy(outer.prefix['prior_retained_jobs'][0]['row'])
                        new={**outer.prefix['created_job'],'NativeExtra':'raw failed row retained'}
                        rows=[old,new]
                        if outer.bad=='queue':rows.append({'JobId':'foreign'})
                        return {'jobs':rows}
                    old=name.startswith('old');status={'JobStatus':'Ready' if old else 'Failed','CompletionPercentage':0 if old else 1}
                    if outer.bad=='complete' and not old:status['JobStatus']='Complete'
                    if outer.bad=='typed_zero' and not old:status['CompletionPercentage']=False
                    if outer.bad=='progress' and name=='new_after':status['CompletionPercentage']=2
                    if outer.bad=='old' and old:status['JobStatus']='Failed'
                    return {'context':context,'value':{'job_id':outer.prefix['prior_retained_jobs'][0]['row']['JobId'] if old else outer.prefix['created_job']['JobId'],
                        'status':status,'rendering':outer.bad=='rendering'}}
                raise AssertionError('failure observer used a non-fixed script')
        for mock in [patch.object(proof,'OfficialMCP',return_value=Client()),
                patch.object(proof,'client_code_sha256',return_value='9'*64),
                patch.object(proof.os,'kill',side_effect=ProcessLookupError)]:
            mock.start();self.addCleanup(mock.stop)
        original=proof._sha
        mock=patch.object(proof,'_sha',side_effect=lambda p:proof.AUDITED_BINARY if Path(p)==Path(proof.OFFICIAL_BINARY) else original(p))
        mock.start();self.addCleanup(mock.stop)

    async def prepare(self):return await proof.prepare_delivery_failure_proof(self.root,self.plan,self.digest)

    def verify(self):return proof.verify_delivery_failure_proof(self.root,self.plan,self.digest)

    def preserved(self):
        for name,data in self.markers.items():self.assertEqual((self.root/'work'/name).read_bytes(),data)
        self.assertEqual(self.f.output.read_bytes(),b'partial native output, never a movie')
        self.assertFalse((self.f.attempt/'start-verified.json').exists())

    async def test_nine_getters_close_terminal_proof_without_authority_retirement_or_retry(self):
        result=await self.prepare();self.assertEqual((self.opens,self.reads),(1,9));self.preserved()
        self.assertTrue(result['terminal_failure_verified']);self.assertFalse(result['authority_retirement_authorized'])
        self.assertFalse(result['current_live_verified']);self.assertFalse(result['new_render_authorized'])
        self.assertEqual(result['failed_status'],{'JobStatus':'Failed','CompletionPercentage':1})
        again=await self.prepare();self.assertEqual(again,result);self.assertEqual((self.opens,self.reads),(1,9));self.preserved()

    async def test_complete_or_rendering_state_never_closes_a_failure_proof(self):
        self.bad='complete'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()
        with self.assertRaises(ValueError):self.verify()

    async def test_noninteger_progress_cannot_be_accepted_as_terminal_zero(self):
        self.bad='typed_zero'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()

    async def test_terminal_progress_must_stay_equal_across_both_reads(self):
        self.bad='progress'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()

    async def test_foreign_queue_rejects(self):
        self.bad='queue'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()

    async def test_incomplete_client_close_rejects(self):
        self.bad='close'
        with self.assertRaises(ConnectionError):await self.prepare()
        self.preserved()
        with self.assertRaises(ValueError):self.verify()

    async def test_partial_file_change_after_proof_never_restores_write_authority(self):
        await self.prepare();self.f.output.write_bytes(b'different partial')
        with self.assertRaises(ValueError):self.verify()
        for name,data in self.markers.items():self.assertEqual((self.root/'work'/name).read_bytes(),data)

    async def test_foreign_proof_directory_is_not_ignored(self):
        await self.prepare();(self.job/('native-official-delivery-failure-proof-'+'a'*32)).mkdir(mode=0o700)
        with self.assertRaises(ValueError):self.verify()
        self.preserved()

    async def test_old_job_must_stay_ready_at_zero(self):
        self.bad='old'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()

    async def test_rendering_cannot_be_confused_with_idle_failure(self):
        self.bad='rendering'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()

    async def test_unrelated_view_drift_cannot_be_accepted(self):
        self.bad='view'
        with self.assertRaises(ValueError):await self.prepare()
        self.preserved()

    async def test_late_start_ack_invalidates_the_historical_prefix(self):
        await self.prepare();(self.f.attempt/'start-verified.json').write_text('{"value":{"success":true}}')
        with self.assertRaises(ValueError):self.verify()

    async def test_lock_path_replaced_after_flock_never_opens_sdk_or_creates_claim(self):
        lock=self.root/'work/.resolve-internal-host.lock';original=proof.fcntl.flock
        def swapped(fd,flags):
            original(fd,flags);lock.rename(lock.with_name('old-held.lock'));lock.touch(mode=0o600)
        with patch.object(proof.fcntl,'flock',side_effect=swapped):
            with self.assertRaisesRegex(ValueError,'held descriptor'):await self.prepare()
        self.assertEqual((self.opens,self.reads),(0,0));self.assertFalse((self.job/proof.CLAIM).exists());self.preserved()

    async def test_existing_proof_read_rechecks_held_lease_before_returning(self):
        await self.prepare();original=proof.verify_delivery_failure_proof;lock=self.root/'work/.resolve-internal-host.lock'
        def swapped(*args,**kwargs):
            result=original(*args,**kwargs);lock.rename(lock.with_name('old-held.lock'));lock.touch(mode=0o600);return result
        with patch.object(proof,'verify_delivery_failure_proof',side_effect=swapped):
            with self.assertRaisesRegex(ValueError,'held descriptor'):await self.prepare()
        self.assertEqual((self.opens,self.reads),(1,9));self.preserved()
