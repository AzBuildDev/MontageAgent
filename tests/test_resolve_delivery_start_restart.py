"""Synthetic closed records only; fixtures never grant a native capability."""
import copy,json,unittest
from pathlib import Path
from unittest.mock import patch
from tests import test_resolve_delivery_restart as fixtures
from scripts import resolve_delivery_start_restart as restart
from scripts.resolve_backend import canonical
from scripts.resolve_production_backend import _event,_sha
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION


class NoStartPrefixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f=fixtures.DeliveryRestartTransactionTests('test_archive_and_seal_grant_only_a_distinct_uncreated_attempt')
        # This nested fixture owns synchronous cleanups but has no async runner.
        self.f._callCleanup=unittest.TestCase._callCleanup.__get__(self.f)
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.root=self.f.root;self.job=self.f.job;self.plan=self.f.plan;self.digest=self.f.digest

    async def asyncSetUp(self):
        first=await self.f.recover();self.first=first
        self.attempt=Path(first['attempt_path']);self.attempt.mkdir(mode=0o700)
        self.output=Path(first['output_path']);self.context=self.f.f.context;before=self.f.f.before
        self.receipt={**self.f.f.receipt,'shots':[{'fixture':True}],'timeline_items':[{'id':'video-item'}]}
        _event(self.job/'resolve-receipt.json',self.receipt)
        self.journal=self.job/('native-official-recovered-delivery-'+'8'*32);self.journal.mkdir(mode=0o700)
        binding={**self.f.f.binding,'client_code_sha256':restart.AUDITED_CODE};self.binding=binding
        _event(self.journal/'binding.json',binding)
        _event(self.journal/'initial-native-context.json',{'database_type':'Disk','identity':{**self.context,
            'project_name':'Project','timeline_name':'Timeline'},'resolve_version':'21.1.0.14'})
        self.grade=self.journal/'CurrentGradeReadback.drp';self.grade.write_bytes(b'fake historical DRP, never current grade approval')
        _event(self.journal/'checkpoint-proof.json',{'fixture':'not a current grade proof'})
        target=self.job/'live-source-clock-evidence'/('native-source-clock-'+'7'*32+'.fcpxml');target.mkdir(mode=0o700)
        xml=target/'Info.fcpxml';xml.write_bytes(b'<fixture/>')
        clock=self.journal/('source-clock-proof-'+'6'*32+'.json')
        _event(clock,{'format':'montage-recovered-source-clock-1','job_id':self.job.name,'plan_sha256':self.digest,
            'timeline_id':'timeline','picture_approved':False,'grade_checkpoint_sha256':_sha(self.grade),
            'clock':{'xml_path':str(xml),'xml_sha256':_sha(xml)},'ranges':[{'timeline_item_id':'video-item'}]})
        identity=first['selection_binding']['output_directory_identity']
        self.row={'JobId':'created-job','TargetDir':str(self.output.parent),'OutputFilename':'Film.mp4','TimelineName':'Timeline',
            'RenderMode':'Single clip','MarkIn':86400,'MarkOut':86423,'IsExportVideo':True,'IsExportAudio':True,
            'FormatWidth':1920,'FormatHeight':1080,'FrameRate':'24','VideoCodec':'H.264','VideoFormat':'MP4'}
        self.created={'success':True,'job_id':'created-job','before_job_ids':[],'after_job_ids':['created-job'],
            'format_binding':{'format':'mp4','codec':'H264','format_label':'MP4','codec_label':'H.264'},'job':self.row}
        create_params={'output_directory':str(self.output.parent),'fps':24.0,'with_audio':True}
        self.start_params={'job_id':'created-job','bound_job':self.row,'directory_identity':identity}
        _event(self.attempt/'binding.json',{'format':'montage-official-delivery-attempt-1','plan_sha256':self.digest,
            'job_path':str(self.job),'output_path':str(self.output),'directory_identity':identity,'timeline_id':'timeline',
            'timeline_name':'Timeline','start_frame':86400,'end_frame':86424,'fps':24.0,'with_audio':True,
            'attempt_selection':first['selection_binding']})
        _event(self.attempt/'create-dispatched.json',{'intent':create_params,'automatic_retry_allowed':False})
        _event(self.attempt/'create-verified.json',{'value':self.created})
        _event(self.attempt/'start-dispatched.json',{'intent':self.start_params,'automatic_retry_allowed':False})
        self.active={'format':'montage-active-native-write-1','backend':binding['backend'],'job_id':self.job.name,
            'plan_sha256':self.digest,'operation_id':'operation-0004','journal_directory':str(self.journal),'expected_context':self.context}
        session={'format':'montage-official-native-session-1','job_id':self.job.name,'plan_sha256':self.digest,
            'journal_directory':str(self.journal),'owner_pid':99999999}
        _event(self.root/'work'/ACTIVE_NATIVE_WRITE,self.active);_event(self.root/'work'/OFFICIAL_NATIVE_SESSION,session)
        steps=[('project_manager','export_recovery_project',{'name':'Project','path':str(self.grade),'expected_project_id':'project'},
            {'success':True,'project_id':'project','with_stills_and_luts':True},
            {'path':str(self.grade),'sha256':_sha(self.grade),'grade_proof_sha256':_sha(self.journal/'checkpoint-proof.json')}),
            ('timeline','export',{'path':str(target),'format':'fcpxml'},
            {'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'},
            {'path':str(xml),'sha256':_sha(xml),'format':'fcpxml'}),
            ('render','delivery_create_job',create_params,self.created,None),
            ('render','delivery_start_job',self.start_params,None,None)]
        trace=restart.historical_start_proof(self.start_params,self.context,before);self.trace=trace
        for i,(tool,action,params,value,artifact) in enumerate(steps,1):
            stem=f'operation-{i:04d}'
            template=trace['template_sha256'] if i==4 else compile_production_action(tool,action,params,self.context,preflight=before)[2]
            p={**binding,'operation_id':stem,'tool':tool,'action':action,'params':params,'expected_context':self.context,
                'template_sha256':template,'preflight':before,'source_clock_gate':self.f.f.plan['source_clock_validation']}
            _event(self.journal/(stem+'.prepared.json'),p);_event(self.journal/(stem+'.dispatched.json'),{**p,'dispatched_at':100+i})
            if i<4:
                _event(self.journal/(stem+'.observed.json'),{'value':value,'snapshot':before})
                _event(self.journal/(stem+'.verified.json'),{**p,'status':'verified','value':value,'readback':before,
                    'verified_at':110+i,'artifact':artifact})
                _event(self.journal/(stem+'.authority.json'),{**self.active,'operation_id':stem})
        _event(self.journal/'operation-0004.unknown.json',{'status':'unknown','automatic_retry_allowed':False,
            'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error','exception_type':'PermissionError',
                'error_sha256':trace['error_sha256'],'reported_fixed_assertion':None}}})
        _event(self.journal/'delivery-track-readback.json',{'job_id':self.job.name,'plan_sha256':self.digest,
            'context':self.context,'snapshot_sha256':restart._digest(before)})
        self.authority={ACTIVE_NATIVE_WRITE:_sha(self.root/'work'/ACTIVE_NATIVE_WRITE),OFFICIAL_NATIVE_SESSION:_sha(self.root/'work'/OFFICIAL_NATIVE_SESSION)}
        _event(self.journal/'unknown-client-close.json',{'format':'montage-official-unknown-client-close-1','job_id':self.job.name,
            'plan_sha256':self.digest,'journal_directory':str(self.journal),'operation_outcome':'unknown','automatic_retry_allowed':False,
            'active_authority_sha256':self.authority[ACTIVE_NATIVE_WRITE],'session_authority_sha256':self.authority[OFFICIAL_NATIVE_SESSION],
            'client':self.f.f.close})
        self.diagnostic=self.job/('native-official-delivery-start-import-diagnostic-'+'1'*19);self.diagnostic.mkdir(mode=0o700)
        _event(self.job/'delivery-start-import-diagnostic-claim.json',{'format':'montage-delivery-start-getter-diagnostic-1',
            'directory':str(self.diagnostic),'original_journal':str(self.journal),'script_sha256':trace['diagnostic_sha256'],
            'new_job_creates':0,'new_starts':0})
        _event(self.diagnostic/'binding.json',{'format':'montage-delivery-start-getter-diagnostic-1','client_code_sha256':restart.AUDITED_CODE,
            'original_journal':str(self.journal),'original_template_sha256':trace['template_sha256'],'script_sha256':trace['diagnostic_sha256'],
            'authority_sha256':self.authority,'new_job_creates':0,'new_starts':0})
        result={'error_sha256':trace['error_sha256'],'original_error_digest_matches':True,'known_os_import_denied':True,
            'safe_frames':[['<script>',str(trace['import_line']),'<module>'],['<string>','49','_sandbox_hook']],
            'no_start_call_in_probe':True,'old_start_not_reached':True,'new_job_creates':0,'new_starts':0}
        _event(self.diagnostic/'import-result.json',result)
        template=compile_production_action('render','delivery_job_status',{'job_id':'created-job','bound_job':self.row},self.context)[2]
        response={'value':{'job_id':'created-job','status':{'JobStatus':'Ready','CompletionPercentage':0},'rendering':False},'context':self.context}
        for name in ('status-before.json','status-after.json'):_event(self.diagnostic/name,{'template_sha256':template,'response':response})
        _event(self.diagnostic/'client-close.json',self.f.f.close)
        _event(self.diagnostic/'business-result.json',{'status':'getter_only_start_diagnostic_completed','result':result,
            'status_unchanged':True,'new_job_creates':0,'new_starts':0,'final_film':False})

    def verify(self,**kwargs):return restart.verify_failed_delivery_start(self.root,self.plan,self.digest,**kwargs)

    def change(self,path,callback):
        value=json.loads(path.read_text());callback(value);path.write_bytes(canonical(value))

    def test_complete_prefix_requires_exact_import_not_a_ready_status_and_keeps_bytes(self):
        before={p:p.read_bytes() for p in (self.root/'work'/ACTIVE_NATIVE_WRITE,self.root/'work'/OFFICIAL_NATIVE_SESSION,
            self.journal/'operation-0004.unknown.json',self.attempt/'start-dispatched.json')}
        with patch('scripts.resolve_official_mcp.OfficialMCP',side_effect=AssertionError('pure verifier opened SDK')):
            result=self.verify()
        self.assertTrue(result['old_start_not_reached']);self.assertFalse(result['new_render_authorized'])
        self.assertFalse(result['current_grade_verified']);self.assertEqual(result['created_job'],self.row)
        self.assertTrue(all(p.read_bytes()==value for p,value in before.items()))

    def test_different_template_or_post_start_error_cannot_reuse_the_import_digest(self):
        with patch.object(restart,'OLD_START_BODY',restart.OLD_START_BODY.replace('import os','p.StartRendering(data["job_id"])\nimport os')):
            with self.assertRaises(ValueError):self.verify()
        self.change(self.journal/'operation-0004.prepared.json',lambda v:v.update(template_sha256='0'*64))
        with self.assertRaises(ValueError):self.verify()

    def test_timeout_or_unrelated_error_never_counts_as_no_start(self):
        self.change(self.journal/'operation-0004.unknown.json',lambda v:v['failure']['diagnostic'].update(reason='sandbox_timeout'))
        with self.assertRaisesRegex(ValueError,'exact synchronous'):self.verify()

    def test_any_observed_start_or_later_work_remains_blocked(self):
        for path in (self.journal/'operation-0004.observed.json',self.attempt/'start-verified.json'):
            path.write_text('{}')
            with self.assertRaises(ValueError):self.verify()
            path.unlink()

    def test_created_job_id_range_format_audio_and_selection_are_bound(self):
        self.change(self.attempt/'create-verified.json',lambda v:v['value']['job'].update(MarkOut=86422))
        with self.assertRaises(ValueError):self.verify()

    def test_changed_historical_snapshot_or_foreign_authority_is_rejected(self):
        self.change(self.journal/'operation-0001.prepared.json',lambda v:v['preflight']['structure'].update(end_frame=99999))
        with self.assertRaises(ValueError):self.verify()

    def test_existing_output_and_replaced_output_identity_are_rejected(self):
        self.output.write_bytes(b'preserve this output')
        with self.assertRaises(ValueError):self.verify()
        self.assertEqual(self.output.read_bytes(),b'preserve this output');self.output.unlink()
        self.output.parent.rename(self.output.parent.with_name(self.output.parent.name+'-original'));self.output.parent.mkdir(mode=0o700)
        with self.assertRaises(ValueError):self.verify()

    def test_missing_diagnostic_and_changed_reproduction_are_rejected(self):
        self.change(self.diagnostic/'import-result.json',lambda v:v.update(original_error_digest_matches=False))
        with self.assertRaisesRegex(ValueError,'exact blocked import'):self.verify()

    def test_ready_with_nonzero_progress_or_wrong_id_does_not_prove_no_start(self):
        self.change(self.diagnostic/'status-after.json',lambda v:v['response']['value']['status'].update(CompletionPercentage=1))
        with self.assertRaisesRegex(ValueError,'Ready/0'):self.verify()

    def test_lost_client_closure_and_foreign_first_proof_are_rejected(self):
        with self.assertRaises(ValueError):self.verify(_first={})
        self.change(self.diagnostic/'client-close.json',lambda v:v.update(parent_exit_observed=False))
        with self.assertRaises(ValueError):self.verify()

    def test_marker_pair_cannot_be_replaced_or_spliced(self):
        self.change(self.root/'work'/ACTIVE_NATIVE_WRITE,lambda v:v.update(job_id='foreign'))
        with self.assertRaisesRegex(ValueError,'authority pair'):self.verify()

    def test_late_file_change_after_an_inventory_read_is_rejected(self):
        from scripts import resolve_music_reconciliation as common
        original=common._inventory;calls=0
        def scan(path):
            nonlocal calls
            result=original(path)
            if path==self.output.parent:
                calls+=1
                if calls==2:self.change(self.journal/'operation-0004.unknown.json',lambda v:v.update(automatic_retry_allowed=True))
            return result
        with patch.object(common,'_inventory',side_effect=scan):
            with self.assertRaises(ValueError):self.verify()
        self.assertEqual(calls,2)

    def test_file_added_after_last_inventory_return_cannot_escape_final_stamp_check(self):
        from scripts import resolve_music_reconciliation as common
        original=common._inventory;calls=0
        def scan(path):
            nonlocal calls
            result=original(path)
            if path==self.diagnostic:
                calls+=1
                if calls==2:(self.attempt/'start-verified.json').write_text('{}')
            return result
        with patch.object(common,'_inventory',side_effect=scan):
            with self.assertRaises(ValueError):self.verify()
        self.assertEqual(calls,2)


class NoStartRecoveryTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f=NoStartPrefixTests('test_complete_prefix_requires_exact_import_not_a_ready_status_and_keeps_bytes')
        self.f._callCleanup=unittest.TestCase._callCleanup.__get__(self.f)
        self.f.setUp();self.addCleanup(self.f.doCleanups);await self.f.asyncSetUp()
        self.root=self.f.root;self.job=self.f.job;self.plan=self.f.plan;self.digest=self.f.digest
        self.original={name:(self.root/'work'/name).read_bytes() for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)}
        self.original_first=(self.job/'delivery-preenqueue-recovery.json').read_bytes()
        self.opens=0;self.reads=0;self.bad_queue=False;self.bad_status=False;self.close_error=False
        self.queue_row={**self.f.row,'NativeExtra':'keep exact raw field'};outer=self
        class Client:
            async def __aenter__(self):outer.opens+=1;self.closed=False;return self
            async def __aexit__(self,*args):
                if outer.close_error:raise ConnectionError('close failed')
                self.closed=True
            async def _fixed_script(self,script):
                from scripts.resolve_official_actions import compile_action
                prefix={'context':outer.f.context,'created_job':outer.f.row}
                for name,kind,tool,action,params in restart._read_requests(prefix):
                    if kind=='production':spec,expected,_=compile_production_action(tool,action,params,outer.f.context)
                    else:spec,expected,_=compile_action(tool,action,params)
                    if expected!=script:continue
                    outer.reads+=1
                    if spec.writes:raise AssertionError('no-start observer attempted a mutation')
                    if name.startswith('status'):
                        return {'value':{'job_id':'created-job','status':{'JobStatus':'Ready','CompletionPercentage':1 if outer.bad_status else 0},
                            'rendering':False},'context':outer.f.context}
                    if name.startswith('queue'):
                        return {'jobs':[copy.deepcopy(outer.queue_row)]+([{'JobId':'foreign'}] if outer.bad_queue else [])}
                    if kind=='production':return {'value':copy.deepcopy(outer.f.f.f.before),'context':outer.f.context}
                    return {'identity':{**outer.f.context,'project_name':'Project','timeline_name':'Timeline'},'database_type':'Disk','resolve_version':'21.1.0.14'}
                raise AssertionError('observer used a non-fixed script')
            def close_evidence(self):return {**outer.f.f.f.close,'client_close_completed':self.closed,'parent_exit_observed':self.closed}
        self.client=Client();mock=patch('scripts.resolve_official_mcp.OfficialMCP',return_value=self.client);mock.start();self.addCleanup(mock.stop)

    async def recover(self):return await restart.recover_delivery_start(self.root,self.plan,self.digest)

    def directory(self):return Path(json.loads((self.job/restart.INTENT).read_text())['journal_directory'])

    def assert_preserved(self):
        for name,value in self.original.items():self.assertEqual((self.root/'work'/name).read_bytes(),value)
        self.assertEqual((self.job/'delivery-preenqueue-recovery.json').read_bytes(),self.original_first)
        self.assertFalse(self.f.output.exists())

    async def test_archive_seals_second_selection_and_retains_old_job_without_starting(self):
        result=await self.recover();self.assertEqual(result['mode'],'restart_after_no_start')
        self.assertEqual(result['retained_jobs'],[{'row':self.queue_row,'status':{'JobStatus':'Ready','CompletionPercentage':0}}])
        self.assertEqual(result['retained_attempt_path'],str(self.f.attempt))
        self.assertFalse(Path(result['attempt_path']).exists());self.assertFalse(Path(result['output_path']).exists())
        self.assertNotEqual(result['output_path'],str(self.f.output));self.assertFalse(result['new_render_authorized'])
        self.assertEqual(self.opens,1);self.assertEqual(self.reads,7)
        self.assertEqual((self.job/'delivery-preenqueue-recovery.json').read_bytes(),self.original_first)
        for name in self.original:self.assertFalse((self.root/'work'/name).exists())
        self.assertTrue((self.directory()/'publication-seal.json').is_file())

    async def test_sealed_reentry_does_not_touch_foreign_markers_or_open_sdk_again(self):
        first=await self.recover()
        for name in self.original:_event(self.root/'work'/name,{'foreign':True})
        result=await self.recover();self.assertEqual(result,first);self.assertEqual(self.opens,1)
        for name in self.original:self.assertEqual(json.loads((self.root/'work'/name).read_text()),{'foreign':True})

    async def test_queue_addition_or_nonzero_progress_never_retires_authority(self):
        self.bad_queue=True
        with self.assertRaisesRegex(ValueError,'exactly its one'):await self.recover()
        self.assert_preserved();self.assertFalse((self.directory()/'publication-seal.json').exists())
        self.bad_queue=False;self.bad_status=True
        with self.assertRaisesRegex(ValueError,'Ready/0'):await self.recover()
        self.assert_preserved()

    async def test_close_failure_reuses_same_intent_and_never_creates_a_job(self):
        self.close_error=True
        with self.assertRaises(ConnectionError):await self.recover()
        directory=self.directory();self.assert_preserved();self.close_error=False
        result=await self.recover();self.assertEqual(self.directory(),directory);self.assertFalse(Path(result['attempt_path']).exists())

    async def test_seal_interruption_keeps_blocker_and_resumes_only_same_second_attempt(self):
        from scripts import resolve_production_backend as production
        from scripts.resolve_internal_instance import native_write_pending
        original=production._event
        def interrupt(path,value):
            if path.name=='publication-seal.json':raise RuntimeError('seal interruption')
            return original(path,value)
        with patch('scripts.resolve_production_backend._event',side_effect=interrupt):
            with self.assertRaises(RuntimeError):await self.recover()
        self.assertTrue(native_write_pending(self.root));directory=self.directory()
        intent=json.loads((self.job/restart.INTENT).read_text())
        result=await self.recover();self.assertEqual(result['attempt_path'],intent['new_attempt_directory'])
        self.assertEqual(self.directory(),directory);self.assertFalse(native_write_pending(self.root))

    async def test_orphan_second_attempt_or_replaced_output_never_selects_another(self):
        result=await self.recover();other=self.job/('native-official-delivery-start-restart-'+'3'*32);other.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError,'duplicate or foreign'):
            restart.validate_delivery_start_restart_publication(self.root,self.plan,self.digest)
        self.assertFalse(Path(result['attempt_path']).exists())

    async def test_retired_authority_or_first_seal_tampering_rejects_independent_selection(self):
        await self.recover();path=self.directory()/'retired-authority/active.json'
        self.f.change(path,lambda v:v.update(job_id='foreign'))
        with self.assertRaisesRegex(ValueError,'retired authority'):
            restart.validate_delivery_start_restart_publication(self.root,self.plan,self.digest)

    async def test_marker_swapped_at_atomic_move_is_preserved_without_deletion(self):
        from scripts import resolve_delivery_restart as common
        original=common._rename_exclusive;swapped=False
        def swap(source,target):
            nonlocal swapped
            if source.name==OFFICIAL_NATIVE_SESSION and not swapped:
                source.unlink();source.write_bytes(canonical({'foreign':True}));source.chmod(0o600);swapped=True
            return original(source,target)
        with patch.object(restart,'_rename_exclusive',side_effect=swap):
            with self.assertRaisesRegex(ValueError,'foreign global authority moved'):await self.recover()
        self.assertTrue(swapped);self.assertEqual(json.loads((self.root/'work'/OFFICIAL_NATIVE_SESSION).read_text()),{'foreign':True})
        self.assertEqual((self.root/'work'/ACTIVE_NATIVE_WRITE).read_bytes(),self.original[ACTIVE_NATIVE_WRITE])

    async def test_closed_selector_routes_only_second_attempt_and_keeps_retained_data_bound(self):
        from scripts.resolve_delivery_restart import select_delivery_attempt,_delivery_selection_scope
        from scripts.resolve_delivery_backend import DeliveryJobState,DeliveryAttemptJournal
        result=await self.recover();selected=select_delivery_attempt(self.job,self.digest)
        self.assertEqual(selected,result)
        settings=dict(timeline_id='timeline',timeline_name='Timeline',start_frame=86400,end_frame=86424,fps=24.0,with_audio=True)
        with self.assertRaisesRegex(ValueError,'independently selected restart'):
            DeliveryJobState(self.job,self.digest,self.f.output,**settings)
        with _delivery_selection_scope(self.job,self.digest):
            state=DeliveryJobState(self.job,self.digest,result['output_path'],**settings)
            journal=DeliveryAttemptJournal(state);params=journal.dispatch_create()
            self.assertEqual(params['retained_jobs'],result['retained_jobs'])
            value=copy.deepcopy(self.f.created);value['job_id']='second-job';value['job']['JobId']='second-job'
            value['job']['TargetDir']=str(Path(result['output_path']).parent)
            value['before_job_ids']=['created-job'];value['after_job_ids']=['created-job','second-job']
            journal.accept_created(value);start=journal.dispatch_start()
            self.assertEqual(start['job_id'],'second-job');self.assertEqual(start['retained_jobs'],result['retained_jobs'])
            journal.accept_started({'success':True,'job_id':'second-job'})
        self.assertEqual(state.phase,'poll');self.assertFalse(self.f.output.exists())
        with self.assertRaises(FileExistsError):DeliveryAttemptJournal(DeliveryJobState(self.job,self.digest,result['output_path'],**settings))

    async def test_scope_tracks_retired_second_authority_and_never_reselects_an_old_attempt(self):
        from scripts.resolve_delivery_restart import select_delivery_attempt,_delivery_selection_scope
        await self.recover();path=self.directory()/'retired-authority/active.json'
        with self.assertRaises(ValueError):
            with _delivery_selection_scope(self.job,self.digest):
                self.f.change(path,lambda v:v.update(job_id='foreign'))
                select_delivery_attempt(self.job,self.digest)

    async def test_partial_second_recovery_blocks_first_selector_without_any_native_writes(self):
        from scripts.resolve_delivery_restart import select_delivery_attempt
        self.bad_status=True
        with self.assertRaises(ValueError):await self.recover()
        with self.assertRaises(ValueError):select_delivery_attempt(self.job,self.digest)
        self.assert_preserved()

    async def test_canonical_projection_requires_the_new_recovery_and_then_advances_generation(self):
        from scripts.openmontage_preview import final_state
        with patch('scripts.resolve_task_backend._has_backend_marker',return_value=True):
            before=final_state(self.job,self.digest)
            self.assertEqual(before['final_status'],'delivery_start_recovery_required')
            self.assertEqual(before['final_attempt_generation'],1)
            await self.recover()
            after=final_state(self.job,self.digest)
            self.assertIsNone(after['final_status']);self.assertEqual(after['final_attempt_generation'],2)

    async def test_one_final_state_read_rebuilds_closed_second_proof_only_at_entry_and_exit(self):
        from scripts.openmontage_preview import final_state
        await self.recover();original=restart.validate_delivery_start_restart_publication
        with patch('scripts.resolve_task_backend._has_backend_marker',return_value=True), \
                patch.object(restart,'validate_delivery_start_restart_publication',wraps=original) as verify:
            state=final_state(self.job,self.digest)
            self.assertEqual(state['final_attempt_generation'],2);self.assertIsNone(state['final_status'])
            self.assertEqual(verify.call_count,2)

    async def test_final_read_never_returns_ready_after_history_changes_during_receipt_loading(self):
        from scripts.openmontage_preview import final_state
        await self.recover()
        def changed(*args):
            self.f.change(self.f.journal/'operation-0004.unknown.json',lambda value:value.update(automatic_retry_allowed=True))
            return None
        sink=['earlier verified receipt']
        with patch('scripts.resolve_task_backend._has_backend_marker',return_value=True), \
                patch('scripts.openmontage_preview.load_final_receipt',side_effect=changed):
            with self.assertRaises(ValueError):final_state(self.job,self.digest,_verified_receipt_sink=sink)
        self.assertEqual(sink,['earlier verified receipt'])

    async def test_final_read_is_lazy_private_and_cannot_escape_its_bound_lifetime(self):
        from scripts.resolve_delivery_restart import _FinalSelectionRead,delivery_restart_recovery_state
        await self.recover()
        with patch.object(restart,'validate_delivery_start_restart_publication',side_effect=AssertionError('unused read performed proof')):
            with _FinalSelectionRead(self.job,self.digest):pass
        with _FinalSelectionRead(self.job,self.digest) as read:
            with self.assertRaises(ValueError):read.select(self.job,'0'*64)
            self.assertEqual(read.select(self.job,self.digest)['mode'],'restart_after_no_start')
        with self.assertRaises(ValueError):read.select(self.job,self.digest)
        self.assertEqual(restart.delivery_start_recovery_state(self.job,self.digest,_read_scope={}), 'publication_recovery_blocked')
        self.assertEqual(delivery_restart_recovery_state(self.job,self.digest,_read_scope={}), 'publication_recovery_blocked')

    async def test_crash_before_intent_reuses_only_the_same_empty_metadata_directory(self):
        from scripts import resolve_production_backend as production
        original=production._event
        def interrupt(path,value):
            if path.name==restart.INTENT:raise RuntimeError('pre-intent interruption')
            return original(path,value)
        with patch('scripts.resolve_production_backend._event',side_effect=interrupt):
            with self.assertRaises(RuntimeError):await self.recover()
        roots=list(self.job.glob('native-official-delivery-start-preflight-recovery-*'))
        self.assertEqual(len(roots),1);self.assertEqual(list(roots[0].iterdir()),[])
        self.assert_preserved();self.assertEqual(restart.delivery_start_recovery_state(self.job,self.digest),'delivery_start_recovery_required')
        result=await self.recover();self.assertEqual(self.directory(),roots[0]);self.assertFalse(Path(result['attempt_path']).exists())

    async def test_second_attempt_write_ledger_requires_retained_guards_in_both_templates(self):
        from scripts.resolve_delivery_backend import DeliveryJobState,DeliveryAttemptJournal,validate_delivery_write_ledger
        result=await self.recover();state=DeliveryJobState(self.job,self.digest,result['output_path'],timeline_id='timeline',
            timeline_name='Timeline',start_frame=86400,end_frame=86424,fps=24.0,with_audio=True)
        attempt=DeliveryAttemptJournal(state);create=attempt.dispatch_create()
        value=copy.deepcopy(self.f.created);value['job_id']='second-job';value['job']['JobId']='second-job'
        value['job']['TargetDir']=str(Path(result['output_path']).parent)
        value['before_job_ids']=['created-job'];value['after_job_ids']=['created-job','second-job']
        attempt.accept_created(value);start=attempt.dispatch_start();ack={'success':True,'job_id':'second-job'};attempt.accept_started(ack)
        native=self.job/('native-official-recovered-delivery-'+'2'*32);native.mkdir(mode=0o700)
        binding={**self.f.binding,'client_code_sha256':'9'*64};_event(native/'binding.json',binding)
        before=copy.deepcopy(self.f.f.f.before)
        for i,(action,params,reply) in enumerate((('delivery_create_job',create,value),('delivery_start_job',start,ack)),1):
            stem=f'operation-{i:04d}';after={**before,'rendering':i==2}
            template=compile_production_action('render',action,params,self.f.context,preflight=before)[2]
            p={**binding,'operation_id':stem,'tool':'render','action':action,'params':params,
                'expected_context':self.f.context,'template_sha256':template,'preflight':before}
            _event(native/(stem+'.prepared.json'),p);_event(native/(stem+'.dispatched.json'),{**p,'dispatched_at':200+i})
            _event(native/(stem+'.observed.json'),{'value':reply,'snapshot':after})
            _event(native/(stem+'.verified.json'),{**p,'status':'verified','value':reply,'readback':after})
            _event(native/(stem+'.authority.json'),{**self.f.active,'operation_id':stem,'journal_directory':str(native)})
        state.phase='unknown'
        checked=validate_delivery_write_ledger(state,native,self.f.context)
        self.assertEqual(checked['job_id'],'second-job');self.assertFalse(checked['final_film'])
        from scripts.resolve_delivery_backend import validate_delivery_completion_ledger
        import hashlib
        intent=state.status_intent()
        template=compile_production_action('render','delivery_job_status',intent,self.f.context)[2]
        status={'intent':intent,'value':{'job_id':'second-job','rendering':False,
            'status':{'JobStatus':'Complete','CompletionPercentage':100}},
            'result':{'status':'complete_requires_reconciliation','job_id':'second-job','final_film':False},
            'template_sha256':template,'actual_context':self.f.context,'completion_snapshot':before,
            'completion_snapshot_sha256':hashlib.sha256(canonical(before)).hexdigest()}
        status_path=attempt.directory/'status-00001.json';_event(status_path,status)
        state.output.write_bytes(b'exact synthetic completed file')
        _event(attempt.directory/'technical-inspection.json',{'status':'technical_streams_verified_pending_visual_audio_review',
            'job_id':'second-job','path':str(state.output),'size_bytes':state.output.stat().st_size,
            'sha256':_sha(state.output),'decode_status':'passed','final_film':False,
            'streams':{'video_frames':24,'video_fps':24,'audio_codec':'aac','audio_sample_rate':48000,'audio_channels':2}})
        self.assertFalse(validate_delivery_completion_ledger(state,native,self.f.context)['final_film'])
        for wrong_zero in (False,0.0):
            changed=copy.deepcopy(status);changed['intent']['retained_jobs'][0]['status']['CompletionPercentage']=wrong_zero
            status_path.write_bytes(canonical(changed))
            with self.assertRaisesRegex(ValueError,'same native job'):
                validate_delivery_completion_ledger(state,native,self.f.context)
        status_path.write_bytes(canonical(status))
        self.f.change(attempt.directory/'start-dispatched.json',lambda v:v['intent'].pop('retained_jobs'))
        with self.assertRaisesRegex(ValueError,'does not bind'):
            validate_delivery_write_ledger(state,native,self.f.context)
