"""Synthetic failed delivery prefix; no fixture can grant native authority."""
import copy,json,unittest
from pathlib import Path
from unittest.mock import patch
from tests import test_resolve_delivery_start_restart as fixtures
from scripts import resolve_delivery_failure as failure
from scripts.resolve_backend import canonical
from scripts.resolve_delivery_backend import DeliveryJobState,DeliveryAttemptJournal
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event,_sha


class FailedDeliveryPrefixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f=fixtures.NoStartRecoveryTransactionTests('test_archive_seals_second_selection_and_retains_old_job_without_starting')
        self.f._callCleanup=unittest.TestCase._callCleanup.__get__(self.f)
        self.addCleanup(self.f.doCleanups);await self.f.asyncSetUp()
        self.root=self.f.root;self.job=self.f.job;self.plan=self.f.plan;self.digest=self.f.digest
        selected=await self.f.recover();prior=self.f.f
        state=DeliveryJobState(self.job,self.digest,selected['output_path'],timeline_id='timeline',timeline_name='Timeline',
            start_frame=86400,end_frame=86424,fps=24.0,with_audio=True)
        attempt=DeliveryAttemptJournal(state);create=attempt.dispatch_create()
        value=copy.deepcopy(prior.created);value.update(job_id='failed-job',before_job_ids=['created-job'],after_job_ids=['created-job','failed-job'])
        value['job'].update(JobId='failed-job',TargetDir=str(state.output.parent));attempt.accept_created(value)
        start=attempt.dispatch_start();state.mark_unknown()
        self.attempt=attempt.directory;self.output=state.output;self.output.write_bytes(b'partial native output, never a movie')
        self.journal=self.job/('native-official-recovered-delivery-'+'2'*32);self.journal.mkdir(mode=0o700)
        self.binding={**prior.binding,'client_code_sha256':failure.AUDITED_CODE}
        self.active={'format':'montage-active-native-write-1','backend':self.binding['backend'],'job_id':self.job.name,
            'plan_sha256':self.digest,'operation_id':'operation-0004','journal_directory':str(self.journal),'expected_context':prior.context}
        self.session={'format':'montage-official-native-session-1','job_id':self.job.name,'plan_sha256':self.digest,
            'journal_directory':str(self.journal),'owner_pid':99999999}
        _event(self.root/'work'/ACTIVE_NATIVE_WRITE,self.active);_event(self.root/'work'/OFFICIAL_NATIVE_SESSION,self.session)
        _event(self.journal/'binding.json',self.binding)
        _event(self.journal/'initial-native-context.json',json.loads((prior.journal/'initial-native-context.json').read_text()))
        # A new export's opaque fixture bytes are independently bound by its ACK.
        grade=self.journal/'CurrentGradeReadback.drp';grade.write_bytes(b'new opaque fixture DRP')
        _event(self.journal/'checkpoint-proof.json',{'fixture':'historical only'})
        oldclock=next(prior.journal.glob('source-clock-proof-*.json'));clock=json.loads(oldclock.read_text())
        xml=self.job/'live-source-clock-evidence'/('native-source-clock-'+'3'*32+'.fcpxml')/'Info.fcpxml'
        xml.parent.mkdir(mode=0o700);xml.write_bytes(b'<new-fixture-clock/>')
        clock['clock'].update(xml_path=str(xml),xml_sha256=_sha(xml));clock['grade_checkpoint_sha256']=_sha(grade)
        _event(self.journal/oldclock.name,clock)
        for number in range(1,5):
            stem=f'operation-{number:04d}';old=json.loads((prior.journal/(stem+'.prepared.json')).read_text())
            params=copy.deepcopy(old['params'])
            if number==1:params['path']=str(grade)
            if number==2:params['path']=str(xml.parent)
            if number==3:params=create
            if number==4:params=start
            template=compile_production_action(old['tool'],old['action'],params,prior.context,preflight=old['preflight'])[2]
            record={**old,**self.binding,'params':params,'template_sha256':template}
            _event(self.journal/(stem+'.prepared.json'),record)
            _event(self.journal/(stem+'.dispatched.json'),{**record,'dispatched_at':200+number})
            if number==4:continue
            observed=json.loads((prior.journal/(stem+'.observed.json')).read_text())
            verified=json.loads((prior.journal/(stem+'.verified.json')).read_text())
            artifact=copy.deepcopy(verified.get('artifact'))
            if number==1:artifact.update(path=str(grade),sha256=_sha(grade),grade_proof_sha256=_sha(self.journal/'checkpoint-proof.json'))
            if number==2:artifact.update(path=str(xml),sha256=_sha(xml))
            if number==3:observed['value']=value
            _event(self.journal/(stem+'.observed.json'),observed)
            _event(self.journal/(stem+'.verified.json'),{**verified,**record,'value':observed['value'],'artifact':artifact,'verified_at':210+number})
            _event(self.journal/(stem+'.authority.json'),{**self.active,'operation_id':stem})
        _event(self.journal/'operation-0004.unknown.json',{'status':'unknown','automatic_retry_allowed':False,
            'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error','exception_type':'ValueError',
                'error_sha256':failure.AUDITED_ERROR,'reported_fixed_assertion':None}}})
        _event(self.journal/'delivery-track-readback.json',json.loads((prior.journal/'delivery-track-readback.json').read_text()))
        _event(self.journal/'unknown-client-close.json',{'format':'montage-official-unknown-client-close-1','job_id':self.job.name,
            'plan_sha256':self.digest,'journal_directory':str(self.journal),'operation_outcome':'unknown','automatic_retry_allowed':False,
            'active_authority_sha256':_sha(self.root/'work'/ACTIVE_NATIVE_WRITE),
            'session_authority_sha256':_sha(self.root/'work'/OFFICIAL_NATIVE_SESSION),'client':prior.f.f.close})

    def verify(self):
        with patch('scripts.resolve_official_mcp.OfficialMCP',side_effect=AssertionError('historical prefix opened SDK')):
            return failure.verify_failed_delivery_render(self.root,self.plan,self.digest)

    def change(self,path,fn):
        value=json.loads(path.read_text());fn(value);path.write_bytes(canonical(value))

    async def test_complete_prefix_preserves_unknown_partial_and_has_no_terminal_or_retry_authority(self):
        watched=[self.output,self.root/'work'/ACTIVE_NATIVE_WRITE,self.root/'work'/OFFICIAL_NATIVE_SESSION,
            self.journal/'operation-0004.unknown.json',self.attempt/'start-dispatched.json']
        before={str(p):p.read_bytes() for p in watched};value=self.verify()
        self.assertFalse(value['old_start_not_reached']);self.assertFalse(value['terminal_failure_verified'])
        self.assertFalse(value['new_render_authorized']);self.assertFalse(value['original_retry_allowed'])
        self.assertEqual(value['partial_output']['sha256'],_sha(self.output))
        self.assertEqual(before,{str(p):p.read_bytes() for p in watched})

    async def test_missing_partial_and_extra_attempt_work_are_rejected(self):
        data=self.output.read_bytes();self.output.unlink()
        with self.assertRaises(ValueError):self.verify()
        self.output.write_bytes(data);_event(self.attempt/'start-verified.json',{'value':{'success':True}})
        with self.assertRaises(ValueError):self.verify()

    async def test_timeout_or_different_unknown_is_not_the_audited_incident(self):
        self.change(self.journal/'operation-0004.unknown.json',lambda v:v['failure']['diagnostic'].update(reason='sandbox_timeout'))
        with self.assertRaises(ValueError):self.verify()

    async def test_changed_old_retained_job_or_start_identity_rejects(self):
        self.change(self.attempt/'start-dispatched.json',lambda v:v['intent']['retained_jobs'][0]['row'].update(JobId='foreign'))
        with self.assertRaises(ValueError):self.verify()

    async def test_source_or_grade_export_hash_splice_rejects(self):
        (self.journal/'CurrentGradeReadback.drp').write_bytes(b'changed export')
        with self.assertRaises(ValueError):self.verify()

    async def test_missing_client_close_or_foreign_pair_rejects(self):
        self.change(self.journal/'unknown-client-close.json',lambda v:v['client'].update(client_close_completed=False))
        with self.assertRaises(ValueError):self.verify()

    async def test_unlisted_candidate_code_is_not_admitted(self):
        self.change(self.journal/'binding.json',lambda v:v.update(client_code_sha256='0'*64))
        with self.assertRaises(ValueError):self.verify()
