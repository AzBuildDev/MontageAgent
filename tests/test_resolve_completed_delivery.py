"""Synthetic file-ledger and adversarial observer checks; no live Resolve."""
import asyncio,copy,hashlib,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch,AsyncMock
from scripts import resolve_completed_delivery as recovery
from scripts.resolve_backend import canonical
from scripts.resolve_task_backend import OFFICIAL,PIN
from scripts.resolve_production_backend import _event,_sha
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_official_actions import compile_action
from scripts.resolve_delivery_backend import DeliveryJobState,DeliveryAttemptJournal

class CompletedDeliveryPrefixTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.job=self.root/'work'/('openmontage-app-'+'1'*32);self.job.mkdir(parents=True)
        self.plan=self.job/'assembly-plan.json';self.sha='b'*64;self.put(self.plan,{'plan_sha256':self.sha});self.put(self.job/PIN,{'fixture':True})
        self.context={'project_id':'project','timeline_id':'child'}
        self.receipt={'project':{'id':'project','name':'project'},'working_timeline':{'id':'child','name':'timeline'}};self.put(self.job/'resolve-receipt.json',self.receipt)
        self.directory=self.job/('native-official-recovered-delivery-'+'2'*32);self.directory.mkdir(mode=0o700)
        self.snapshot={'context':self.context,'rendering':False,'inventory':None,'inspection':{'timeline_frame_rate':24},'structure':{'start_frame':100,'end_frame':124,'start_timecode':'00:00:04:04'},'view':{'page':'edit','timecode':'00:00:05:04'}}
        self.binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'purpose':'deliver_recovered_music','job_id':self.job.name,'plan_path':str(self.plan),'plan_sha256':self.sha,'client_code_sha256':recovery.AUDITED_CODE,'official_binary_sha256':recovery.AUDITED_BINARY,'assembly_evidence_sha256':'a'*64,'source_bindings_sha256':'c'*64,'resolve_version':'21.1'};self.put(self.directory/'binding.json',self.binding)
        initial={'database_type':'Disk','identity':{**self.context,'project_name':'project','timeline_name':'timeline'},'resolve_version':'21.1.0.14'};self.put(self.directory/'initial-native-context.json',initial)
        _,_,template=compile_action('connection','context',{})
        self.put(self.directory/'readonly-retry-0001.failed.json',{'tool':'connection','action':'context','template_sha256':template,'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error','exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}},'maximum_read_attempts':2,'automatic_write_retry_allowed':False})
        self.put(self.directory/'readonly-retry-0001.result.json',{'status':'read_response_returned_requires_caller_validation','response_sha256':recovery.digest(initial),'automatic_write_retry_allowed':False})
        self.folder=self.job/('final-'+'3'*32);self.folder.mkdir(mode=0o700);self.output=self.folder/'Film.mp4'
        state=DeliveryJobState(self.job,self.sha,self.output,timeline_id='child',timeline_name='timeline',start_frame=100,end_frame=124,fps=24,with_audio=True)
        attempt=DeliveryAttemptJournal(state);create=attempt.dispatch_create()
        created={'success':True,'job_id':'new','before_job_ids':[],'after_job_ids':['new'],'format_binding':{'format':'mp4','codec':'H264','format_label':'MP4','codec_label':'H.264'},'job':{'JobId':'new','TargetDir':str(self.folder),'OutputFilename':'Film.mp4','TimelineName':'timeline','RenderMode':'Single clip','MarkIn':100,'MarkOut':123,'FormatWidth':1920,'FormatHeight':1080,'FrameRate':'24','IsExportVideo':True,'IsExportAudio':True,'VideoCodec':'H.264','VideoFormat':'MP4'}}
        attempt.accept_created(created);start=attempt.dispatch_start();state.mark_unknown();self.output.write_bytes(b'not a real movie; prefix fixture only')
        drp=self.directory/'CurrentGradeReadback.drp';drp.write_bytes(b'native DRP fixture')
        clocks=self.job/'live-source-clock-evidence';clocks.mkdir();package=clocks/('native-source-clock-'+'4'*32+'.fcpxml');package.mkdir();xml=package/'Info.fcpxml';xml.write_bytes(b'native XML fixture')
        operations=[('project_manager','export_recovery_project',{'name':'project','path':str(drp),'expected_project_id':'project'},{'success':True,'project_id':'project','with_stills_and_luts':True},{'path':str(drp),'sha256':_sha(drp)}),('timeline','export',{'format':'fcpxml','path':str(package)},{'success':True},{'path':str(xml),'sha256':_sha(xml),'format':'fcpxml'}),('render','delivery_create_job',create,created,None),('render','delivery_start_job',start,None,None)]
        for index,(tool,action,params,ack,artifact) in enumerate(operations,1):
            stem=f'operation-{index:04d}';_,_,sha=compile_production_action(tool,action,params,self.context,preflight=self.snapshot)
            prepared={**self.binding,'tool':tool,'action':action,'params':params,'operation_id':stem,'expected_context':self.context,'template_sha256':sha,'preflight':self.snapshot}
            self.put(self.directory/(stem+'.prepared.json'),prepared);self.put(self.directory/(stem+'.dispatched.json'),{**prepared,'dispatched_at':100.0+index})
            if index==4:self.put(self.directory/(stem+'.unknown.json'),copy.deepcopy(recovery.AUDITED_FAILURE))
            else:
                self.put(self.directory/(stem+'.observed.json'),{'value':ack,'snapshot':self.snapshot})
                verified={**prepared,'status':'verified','value':ack,'readback':self.snapshot}
                if artifact:verified['artifact']=artifact
                self.put(self.directory/(stem+'.verified.json'),verified)
                self.put(self.directory/(stem+'.authority.json'),{'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':self.sha,'operation_id':stem,'journal_directory':str(self.directory),'expected_context':self.context})
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        active=self.root/'work'/ACTIVE_NATIVE_WRITE;session=self.root/'work'/OFFICIAL_NATIVE_SESSION
        self.put(active,{'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':self.sha,'operation_id':'operation-0004','journal_directory':str(self.directory),'expected_context':self.context})
        self.put(session,{'format':'montage-official-native-session-1','job_id':self.job.name,'plan_sha256':self.sha,'journal_directory':str(self.directory),'owner_pid':999999})
        self.put(self.directory/'unknown-client-close.json',{'format':'montage-official-unknown-client-close-1','job_id':self.job.name,'plan_sha256':self.sha,'journal_directory':str(self.directory),'operation_outcome':'unknown','automatic_retry_allowed':False,'active_authority_sha256':_sha(active),'session_authority_sha256':_sha(session),'client':{'client_close_completed':True,'parent_exit_observed':True,'process_group_cleanup_attempted':True,'all_children_exit_verified':False,'resolve_side_quiescence_verified':False}})
        for name in ['checkpoint-proof.json','delivery-track-readback.json','source-clock-proof-'+'5'*32+'.json']:self.put(self.directory/name,{'fixture':True})
        for target,value in [('scripts.resolve_task_backend._plan',None),('scripts.resolve_task_backend.task_backend',{'backend':OFFICIAL})]:
            p=patch(target,return_value=value);p.start();self.addCleanup(p.stop)
    def put(self,path,value):path.write_bytes(canonical(value)+b'\n')
    def read(self,path):return json.loads(path.read_text())
    def prefix(self):return recovery.prefix(self.root,self.plan,self.sha)

    def test_public_advice_is_file_only_and_never_retries_an_intent(self):
        value=self.prefix()
        with patch.object(recovery,'prefix',return_value=value), patch.object(recovery.os,'kill',side_effect=ProcessLookupError), patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',new_callable=AsyncMock) as sdk:
            advice=recovery.recovery_advice(self.root,self.plan,self.sha)
            self.assertEqual(advice['final_status'],'completed_delivery_recovery_required')
            sdk.assert_not_awaited()
            self.put(self.job/recovery.INTENT,{'partial':'even incomplete intent must block'})
            self.assertEqual(recovery.recovery_advice(self.root,self.plan,self.sha)['final_status'],'completed_delivery_recovery_blocked')

    def test_pending_bridge_prioritizes_delivery_over_old_music_claim(self):
        from scripts.macos_app_bridge import _pending_official_job_readback
        self.put(self.job/'music-native-attempt.json',{'old':'claim'})
        advice={'final_status':'completed_delivery_recovery_required','final_can_reinspect':False}
        with patch('scripts.resolve_internal_instance.native_write_pending',return_value=True), patch.object(recovery,'recovery_advice',return_value=advice), patch('scripts.resolve_music_reconciliation_publication.reconciliation_advice') as music:
            job={}
            self.assertTrue(_pending_official_job_readback(self.root,self.job,{'plan_sha256':self.sha},job))
            self.assertEqual(job['final_status'],advice['final_status'])
            self.assertIsNone(job['music_reconciliation_state'])
            music.assert_not_called()

    def test_public_advice_hides_foreign_prefix_or_live_owner(self):
        value=self.prefix()
        with patch.object(recovery,'prefix',return_value=value), patch.object(recovery.os,'kill',return_value=None):
            self.assertIsNone(recovery.recovery_advice(self.root,self.plan,self.sha))
        with patch.object(recovery,'prefix',side_effect=ValueError('foreign')):
            self.assertIsNone(recovery.recovery_advice(self.root,self.plan,self.sha))

    def test_exact_unknown_prefix_rebuild_is_file_only_and_cannot_start(self):
        with patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',new_callable=AsyncMock) as sdk:
            v=self.prefix();sdk.assert_not_awaited()
        self.assertEqual(v['state'].phase,'unknown')
        with self.assertRaises(ValueError):v['state'].start_intent()
        self.assertFalse((self.directory/'operation-0004.verified.json').exists())

    def test_missing_or_extra_native_record_never_closes_start(self):
        path=self.directory/'operation-0004.verified.json';self.put(path,{'status':'verified'})
        with self.assertRaisesRegex(ValueError,'extra or later'):self.prefix()
        path.unlink();p=self.directory/'operation-0002.authority.json';p.unlink()
        with self.assertRaisesRegex(ValueError,'missing, extra'):self.prefix()

    def test_flash_candidate_requires_exact_prefix_without_context_retry(self):
        for path in [self.directory/'binding.json', *self.directory.glob('operation-*.json')]:
            record=self.read(path)
            if 'client_code_sha256' in record:
                record['client_code_sha256']=recovery.AUDITED_FLASH45_CODE
                self.put(path,record)
        retry=self.directory/'readonly-retry-0001.failed.json'
        result=self.directory/'readonly-retry-0001.result.json'
        with self.assertRaisesRegex(ValueError,'extra or later'):
            self.prefix()
        retry.unlink()
        result.unlink()
        self.assertEqual(self.prefix()['state'].phase,'unknown')
        self.put(result,{'automatic_write_retry_allowed':False})
        with self.assertRaisesRegex(ValueError,'extra or later'):
            self.prefix()

    def test_unknown_fingerprint_or_original_runtime_change_rejects(self):
        p=self.directory/'operation-0004.unknown.json';d=self.read(p);d['failure']['diagnostic']['error_sha256']='e'*64;self.put(p,d)
        with self.assertRaisesRegex(ValueError,'unaudited unknown'):self.prefix()
        self.put(p,recovery.AUDITED_FAILURE);p=self.directory/'binding.json';d=self.read(p);d['client_code_sha256']='e'*64;self.put(p,d)
        with self.assertRaisesRegex(ValueError,'runtime'):self.prefix()

    def test_current_creative_runtime_accepts_an_exact_optional_readonly_context_retry(self):
        self.receipt['source_color_variant']={'publication_kind':'creative_finishing'}
        self.put(self.job/'resolve-receipt.json',self.receipt)
        runtime='f'*64
        for path in [self.directory/'binding.json', *self.directory.glob('operation-*.json')]:
            row=self.read(path)
            if 'client_code_sha256' in row:
                row['client_code_sha256']=runtime
                self.put(path,row)
        with patch('scripts.resolve_internal_transport.client_code_sha256',return_value=runtime):
            self.assertEqual(self.prefix()['state'].phase,'unknown')
            (self.directory/'readonly-retry-0001.result.json').unlink()
            with self.assertRaisesRegex(ValueError,'missing, extra or later'):
                self.prefix()

    def test_completed_prefix_accepts_only_the_exact_endpoint_clamp_during_create(self):
        create='operation-0003'
        start='operation-0004'
        after=copy.deepcopy(self.snapshot)
        after['view']['timecode']='00:00:05:03'
        for stem in (create,start):
            prepared=self.read(self.directory/(stem+'.prepared.json'))
            if stem==create:
                prepared['params']['restore_timecode']=after['view']['timecode']
            else:
                prepared['preflight']=after
            prepared['template_sha256']=compile_production_action(prepared['tool'],prepared['action'],prepared['params'],
                self.context,preflight=prepared['preflight'])[2]
            for suffix in ('prepared','dispatched','verified') if stem==create else ('prepared','dispatched'):
                path=self.directory/f'{stem}.{suffix}.json'
                row={**self.read(path),**prepared}
                if suffix=='verified':row['readback']=after
                self.put(path,row)
        observed=self.directory/(create+'.observed.json')
        self.put(observed,{**self.read(observed),'snapshot':after})
        self.assertEqual(self.prefix()['snapshot'],after)
        forbidden={**after,'view':{**after['view'],'page':'color'}}
        self.put(observed,{**self.read(observed),'snapshot':forbidden})
        verified=self.directory/(create+'.verified.json')
        self.put(verified,{**self.read(verified),'readback':forbidden})
        with self.assertRaisesRegex(ValueError,'changed unrelated native state'):
            self.prefix()

    def test_previous_creative_runtime_only_reads_the_exact_retired_plan(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        from scripts.resolve_internal_transport import client_code_sha256

        self.receipt['source_color_variant'] = {'publication_kind': 'creative_finishing'}
        self.put(self.job/'resolve-receipt.json', self.receipt)
        for path in [self.directory/'binding.json', *self.directory.glob('operation-*.json')]:
            record = self.read(path)
            if 'client_code_sha256' in record:
                record['client_code_sha256'] = recovery.SICHUAN_RETIRED_CREATIVE_CODE
                self.put(path, record)
        (self.directory/'readonly-retry-0001.failed.json').unlink()
        (self.directory/'readonly-retry-0001.result.json').unlink()
        archive = self.job/('native-official-completed-delivery-'+'6'*32)/'authority'
        archive.mkdir(parents=True)
        for live, archived in [(ACTIVE_NATIVE_WRITE, 'original-active-authority.json'),
                               (OFFICIAL_NATIVE_SESSION, 'original-session-authority.json')]:
            (archive/archived).write_bytes((self.root/'work'/live).read_bytes())

        seal = archive.parent/'publication-seal.json'
        self.put(seal, {'fixture': True})

        self.assertNotEqual(client_code_sha256(), recovery.SICHUAN_RETIRED_CREATIVE_CODE)
        with self.assertRaisesRegex(ValueError, 'unaudited original runtime'):
            recovery.prefix(self.root, self.plan, self.sha, archive=archive)
        with (patch.object(recovery, 'SICHUAN_RETIRED_PLAN', self.sha),
              patch.object(recovery, 'SICHUAN_RETIRED_SEAL', _sha(seal))):
            with self.assertRaisesRegex(ValueError, 'unaudited original runtime'):
                self.prefix()
            state = recovery.prefix(self.root, self.plan, self.sha, archive=archive)['state']
            self.put(seal, {'fixture': False})
            with self.assertRaisesRegex(ValueError, 'unaudited original runtime'):
                recovery.prefix(self.root, self.plan, self.sha, archive=archive)
        self.assertEqual(state.phase, 'unknown')
        with self.assertRaises(ValueError):
            state.start_intent()

    def test_wrong_start_job_output_identity_or_range_rejects(self):
        p=self.job/'native-official-delivery/start-dispatched.json';d=self.read(p);d['intent']['bound_job']['MarkOut']=122;self.put(p,d)
        with self.assertRaises(ValueError):self.prefix()

    def test_missing_getter_retry_validation_or_false_close_rejects(self):
        p=self.directory/'readonly-retry-0001.result.json';d=self.read(p);d['response_sha256']='e'*64;self.put(p,d)
        with self.assertRaisesRegex(ValueError,'retry changed'):self.prefix()
        initial=self.read(self.directory/'initial-native-context.json');d['response_sha256']=recovery.digest(initial);self.put(p,d)
        p=self.directory/'unknown-client-close.json';d=self.read(p);d['client']['parent_exit_observed']=False;self.put(p,d)
        with self.assertRaises(ValueError):self.prefix()

    def test_file_capability_is_exact_nonserializable_and_rejects_identical_replacement(self):
        import pickle
        from scripts.resolve_color_file_read import retained_delivery_read,validate_file_read
        from scripts.resolve_internal_instance import _validate_native_lease
        with retained_delivery_read(self.root,self.job,self.sha) as token:
            self.assertEqual(validate_file_read(token,self.root,self.job.name,self.sha).purpose,'inspect_retained_delivery')
            with self.assertRaises(TypeError):pickle.dumps(token)
            with self.assertRaises(ValueError):_validate_native_lease(token,self.root,self.job.name,self.sha)
            with self.assertRaises(ValueError):validate_file_read(token,self.root,'another',self.sha)
        with self.assertRaises(ValueError):validate_file_read(token,self.root,self.job.name,self.sha)
        with self.assertRaises(ValueError):
            with retained_delivery_read(self.root,self.job,self.sha) as token:
                p=self.directory/'operation-0004.unknown.json';q=p.with_suffix('.replacement');q.write_bytes(p.read_bytes());q.replace(p)
                validate_file_read(token,self.root,self.job.name,self.sha)

    def observation(self,value):
        out={label:{'template_sha256':sha} for label,script,sha in recovery._compile_reads(value)}
        out['context']['result']={'database_type':'Disk','identity':{**self.context,'project_name':'project','timeline_name':'timeline'},'resolve_version':'21.1.0.14'}
        snap=copy.deepcopy(self.snapshot);snap['view']={'page':'deliver','timecode':snap['structure']['start_timecode']}
        for label,result in [('snapshot',snap),('queue',{'job_ids':['new'],'rendering':False}),('status',{'job_id':'new','status':{'JobStatus':'Complete','CompletionPercentage':100},'rendering':False})]:out[label]['result']={'context':self.context,'value':result}
        return out

    def test_only_exact_idle_complete_observation_and_explicit_view_change_pass(self):
        value=self.prefix();obs=self.observation(value);recovery.check_observation(value,obs)
        for mutate in [lambda o:o['queue']['result']['value']['job_ids'].append('foreign'),lambda o:o['status']['result']['value']['status'].update(CompletionPercentage=99),lambda o:o['status']['result']['value'].update(rendering=0),lambda o:o['status']['result']['value'].update(rendering=True),lambda o:o['snapshot']['result']['value']['structure'].update(end_frame=125),lambda o:o['snapshot']['result']['value']['view'].update(page='color'),lambda o:o['context']['result'].update(database_type='Cloud'),lambda o:o['snapshot'].update(template_sha256='e'*64)]:
            altered=copy.deepcopy(obs);mutate(altered)
            with self.assertRaises(ValueError):recovery.check_observation(value,altered)

    def test_observer_templates_never_contain_a_mutation_action(self):
        v=self.prefix()
        for name,script,sha in recovery._compile_reads(v):
            self.assertNotIn('StartRendering(',script);self.assertNotIn('AddRenderJob(',script);self.assertNotIn('DeleteRenderJob(',script)
        self.assertEqual(len(recovery._compile_reads(v)),4)

    def test_recovery_claim_is_one_use_and_cannot_reopen_native_client(self):
        from scripts.resolve_completed_delivery import reconcile_completed_delivery,INTENT
        lock=self.root/'work/.resolve-internal-host.lock';lock.touch(mode=0o600)
        self.put(self.job/INTENT,{'incomplete':'retained'})
        with patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',new_callable=AsyncMock) as sdk:
            with self.assertRaisesRegex(ValueError,'already claimed'):asyncio.run(reconcile_completed_delivery(self.root,self.plan,self.sha))
            sdk.assert_not_awaited()
        self.assertTrue((self.directory/'operation-0004.unknown.json').exists())

    def test_noncomplete_native_result_never_dispatches_grade_export_or_render(self):
        from types import SimpleNamespace
        lock=self.root/'work/.resolve-internal-host.lock';lock.touch(mode=0o600)
        value=self.prefix();obs=self.observation(value);obs['status']['result']['value']['status']['CompletionPercentage']=99
        labels={script:name for name,script,sha in recovery._compile_reads(value)};calls=[]
        class Client:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def _fixed_script(self,script):calls.append(script);return obs[labels[script]]['result']
        original_sha=recovery._sha
        backend=SimpleNamespace(receipt=self.receipt)
        with patch('scripts.resolve_official_mcp.OfficialMCP',Client),patch.object(recovery,'verified_basis',return_value=(backend,{},{})),patch.object(recovery,'_sha',side_effect=lambda p:recovery.AUDITED_BINARY if Path(p).name=='ResolveMCP' else original_sha(p)),patch.object(recovery.os,'kill',side_effect=ProcessLookupError):
            with self.assertRaisesRegex(ValueError,'not Complete100'):asyncio.run(recovery.reconcile_completed_delivery(self.root,self.plan,self.sha))
        self.assertEqual(len(calls),4)
        proof_dir=next(self.job.glob('native-official-completed-delivery-*'))
        self.assertFalse((proof_dir/'grade-export.dispatched.json').exists())
        self.assertTrue((self.directory/'operation-0004.unknown.json').exists())
        self.assertFalse((self.job/'final-current.json').exists())

    def test_runtime_change_during_read_only_observation_blocks_before_export(self):
        from types import SimpleNamespace
        lock=self.root/'work/.resolve-internal-host.lock';lock.touch(mode=0o600)
        v=self.prefix();obs=self.observation(v);labels={script:name for name,script,sha in recovery._compile_reads(v)}
        class Client:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def _fixed_script(self,script):return obs[labels[script]]['result']
        original_sha=recovery._sha
        with patch('scripts.resolve_official_mcp.OfficialMCP',Client),patch.object(recovery,'verified_basis',return_value=(SimpleNamespace(receipt=self.receipt),{},{})),patch.object(recovery,'_sha',side_effect=lambda p:recovery.AUDITED_BINARY if Path(p).name=='ResolveMCP' else original_sha(p)),patch.object(recovery.os,'kill',side_effect=ProcessLookupError),patch('scripts.resolve_internal_transport.client_code_sha256',side_effect=['a'*64,'a'*64,'b'*64]):
            with self.assertRaisesRegex(ValueError,'runtime changed'):asyncio.run(recovery.reconcile_completed_delivery(self.root,self.plan,self.sha))
        proof_dir=next(self.job.glob('native-official-completed-delivery-*'));self.assertFalse((proof_dir/'grade-export.dispatched.json').exists())

    def test_audio_measurement_cannot_replace_movie_even_with_identical_bytes(self):
        from types import SimpleNamespace
        value=self.prefix();raw={'streams':[{'codec_type':'video','codec_name':'h264','width':1920,'height':1080,'nb_frames':'24','avg_frame_rate':'24/1','duration':'1','start_time':'0'},{'codec_type':'audio','codec_name':'aac','sample_rate':'48000','channels':2,'duration':'1','start_time':'0'}]}
        def swap(*args):
            p=self.output.with_name('replacement.mp4');p.write_bytes(self.output.read_bytes());p.replace(self.output)
            return {'integrated_lufs':-18,'true_peak_dbfs':-4,'loudness_range_lu':3}
        with patch('scripts.openmontage_audio.run_command',return_value=SimpleNamespace(stdout=json.dumps(raw))),patch('scripts.openmontage_preview.validate_delivery_streams',return_value={'fixture':'streams'}),patch.object(recovery,'_delivery_loudness',side_effect=swap):
            with self.assertRaisesRegex(ValueError,'identity changed'):recovery._technical(value,{})

    def test_render_loudness_checks_the_exact_prepared_soundtrack(self):
        soundtrack=self.folder/'Soundtrack.wav'
        soundtrack.write_bytes(b'audio fixture')
        music={'input_binding':{'soundtrack_path':str(soundtrack)},'anchors':{str(soundtrack):_sha(soundtrack)}}
        wav={'integrated_lufs':-16.09,'true_peak_dbfs':-2.5,'loudness_range_lu':3.9}
        render={'integrated_lufs':-16.10,'true_peak_dbfs':-2.48,'loudness_range_lu':4}
        with patch('scripts.openmontage_audio.measure_loudness',side_effect=[wav,render]) as measure:
            self.assertEqual(recovery._delivery_loudness(self.output,music),render)
            self.assertEqual([c.args[0] for c in measure.call_args_list],[soundtrack,self.output])
        for invalid in ({**render,'integrated_lufs':-18.0},{**render,'true_peak_dbfs':0}):
            with patch('scripts.openmontage_audio.measure_loudness',side_effect=[wav,invalid]):
                with self.assertRaisesRegex(ValueError,'output loudness'):
                    recovery._delivery_loudness(self.output,music)
        soundtrack.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'soundtrack changed'):
            recovery._delivery_loudness(self.output,music)

    def test_new_closed_consumer_never_accepts_or_relabels_old_ack(self):
        from scripts.resolve_delivery_backend import validate_delivery_write_ledger
        value=self.prefix()
        with self.assertRaisesRegex(ValueError,'unknown'):validate_delivery_write_ledger(value['state'],self.directory,self.context)
        self.assertFalse((self.directory/'operation-0004.verified.json').exists())

    def core_fixture(self):
        """Real retained files/capabilities; upstream grades/codec are mocked below."""
        import contextlib
        from types import SimpleNamespace
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        from scripts.resolve_pending_quarantine import _file_stamp,_preserve_bytes
        v=self.prefix();directory=self.job/('native-official-completed-delivery-'+'6'*32);directory.mkdir(mode=0o700)
        archive=directory/'authority';archive.mkdir(mode=0o700);(directory/'retired-authority').mkdir(mode=0o700)
        intent={'format':'montage-completed-delivery-intent-1','job_id':self.job.name,'plan_path':str(self.plan),'plan_sha256':self.sha,'journal_directory':str(directory),'prefix_sha256':recovery.digest(recovery._normalized(v)),
            'authority_sha256':{k:_sha(p) for k,p in v['authority'].items()},'authority_stamps':{k:list(_file_stamp(p)) for k,p in v['authority'].items()},'client_code_sha256':'c'*64,'official_binary_sha256':recovery.AUDITED_BINARY,'old_start_outcome':'unknown','new_render_starts':0,'new_render_creates':0}
        self.put(self.job/recovery.INTENT,intent)
        for key,path in v['authority'].items():_preserve_bytes(path,archive/('original-'+key+'-authority.json'),intent['authority_sha256'][key])
        av=recovery.prefix(self.root,self.plan,self.sha,archive=archive);obs=self.observation(v);snap=obs['snapshot']['result']['value']
        artifact=directory/'AfterCompletionGradeReadback.drp';artifact.write_bytes(b'synthetic current grade; mocked grade parser')
        params={'name':'project','path':str(artifact),'expected_project_id':'project'};_,_,template=compile_production_action('project_manager','export_recovery_project',params,self.context,preflight=snap)
        prepared={'params':params,'expected_context':self.context,'preflight':snap,'template_sha256':template,'operation':'completion_grade_export','render_retry_allowed':False}
        self.put(directory/'grade-export.prepared.json',prepared);self.put(directory/'grade-export.dispatched.json',{**prepared,'dispatched_at':123.0})
        self.put(directory/'grade-export.observed.json',{'value':{'success':True,'project_id':'project','with_stills_and_luts':True},'context':self.context,'before':snap,'after':snap})
        self.put(directory/'grade-export.authority.json',{'intent_sha256':_sha(self.job/recovery.INTENT),'original_authority_sha256':intent['authority_sha256'],'template_sha256':template,'client_code_sha256':'c'*64,'official_binary_sha256':recovery.AUDITED_BINARY})
        loudness={'integrated_lufs':-18,'true_peak_dbfs':-4,'loudness_range_lu':3};grade={'all_grade_bodies_match':True}
        soundtrack=self.job/'Soundtrack.wav';soundtrack.write_bytes(b'verified soundtrack fixture')
        music={'input_binding':{'soundtrack_path':str(soundtrack)},'anchors':{str(soundtrack):_sha(soundtrack)}}
        technical={'size_bytes':self.output.stat().st_size,'mtime_ns':self.output.stat().st_mtime_ns,'identity':list(recovery._file_identity(self.output)),'sha256':_sha(self.output),'output_path':str(self.output),'decode_status':'passed','final_film':False,'streams':{},'loudness':loudness}
        close={'client_close_completed':True,'parent_exit_observed':True,'process_group_cleanup_attempted':True,'all_children_exit_verified':False,'resolve_side_quiescence_verified':False}
        proof={'format':'montage-completed-delivery-proof-1','basis':{},'before':obs,'after':obs,'grade':grade,'technical':technical,'input_anchors':{**music['anchors'],**av['evidence'].anchors},'original_start_outcome':'unknown','start_retry_allowed':False,'observer_close':close}
        self.put(directory/'proof.json',proof)
        backend=SimpleNamespace(receipt=self.receipt,grade_inputs={},anchors={},_check_anchors=lambda:None)
        stack=contextlib.ExitStack();self.addCleanup(stack.close)
        original_sha=recovery._sha
        stack.enter_context(patch.object(recovery,'_sha',side_effect=lambda p:recovery.AUDITED_BINARY if Path(p).name=='ResolveMCP' else original_sha(p)))
        stack.enter_context(patch('scripts.resolve_internal_transport.client_code_sha256',return_value='c'*64))
        stack.enter_context(patch.object(recovery,'verified_basis',return_value=(backend,music,{})))
        stack.enter_context(patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value=grade))
        stack.enter_context(patch('scripts.openmontage_audio.run_command',return_value=SimpleNamespace(stdout='{}')))
        stack.enter_context(patch('scripts.openmontage_preview.validate_delivery_streams',return_value={}))
        stack.enter_context(patch('scripts.openmontage_audio.measure_loudness',return_value=loudness))
        return directory,proof,loudness

    def test_consumer_rechecks_retained_files_and_does_not_create_an_ack(self):
        directory,proof,loudness=self.core_fixture()
        result=recovery._check_core(self.root,self.plan,self.sha)
        self.assertEqual(result[3],proof)
        self.assertFalse((self.directory/'operation-0004.verified.json').exists())
        self.assertFalse((self.job/'final-current.json').exists())

    def test_resume_is_offered_only_for_the_exact_observed_checkpoint(self):
        directory,_,_=self.core_fixture()
        (directory/'proof.json').unlink()
        intent_path=self.job/recovery.INTENT
        intent=self.read(intent_path)
        intent['client_code_sha256']=recovery.OBSERVED_FLASH45_RECOVERY_CODE
        self.put(intent_path,intent)
        state=recovery.recovery_advice(self.root,self.plan,self.sha)
        self.assertEqual(state['final_status'],'completed_delivery_recovery_required')
        self.assertEqual(state['final_receipt_path'],str(directory/'grade-export.observed.json'))
        self.put(directory/'grade-export.unknown.json',{'status':'unknown'})
        self.assertEqual(recovery.recovery_advice(self.root,self.plan,self.sha)['final_status'],
                         'completed_delivery_recovery_blocked')

    def test_consumer_rejects_missing_or_unclosed_observer(self):
        directory,proof,loudness=self.core_fixture();proof['observer_close']['parent_exit_observed']=False;self.put(directory/'proof.json',proof)
        with self.assertRaises(ValueError):recovery._check_core(self.root,self.plan,self.sha)

    def test_consumer_catches_same_bytes_output_replaced_during_loudness(self):
        directory,proof,loudness=self.core_fixture()
        def race(path,*args):
            if path!=self.output:return loudness
            p=self.output.with_name('replacement.mp4');p.write_bytes(self.output.read_bytes());p.replace(self.output);return loudness
        with patch('scripts.openmontage_audio.measure_loudness',side_effect=race):
            with self.assertRaises(ValueError):recovery._check_core(self.root,self.plan,self.sha,repeat_decode=False)

    def test_consumer_catches_proof_inode_replaced_during_expensive_check(self):
        directory,proof,loudness=self.core_fixture()
        def race(*args):
            p=directory/'proof.json';replacement=directory/'stage';replacement.write_bytes(p.read_bytes());replacement.replace(p);return loudness
        with patch('scripts.openmontage_audio.measure_loudness',side_effect=race):
            with self.assertRaises(ValueError):recovery._check_core(self.root,self.plan,self.sha,repeat_decode=False)

    def test_consumer_rejects_extra_evidence_and_runtime_change(self):
        directory,proof,loudness=self.core_fixture();self.put(directory/'foreign.json',{})
        with self.assertRaisesRegex(ValueError,'inventory changed'):recovery._check_core(self.root,self.plan,self.sha)
        (directory/'foreign.json').unlink()
        with patch('scripts.resolve_internal_transport.client_code_sha256',side_effect=['c'*64,'c'*64,'d'*64]):
            with self.assertRaisesRegex(ValueError,'reader runtime changed'):recovery._check_core(self.root,self.plan,self.sha)

    def test_exact_bridge_dispatch_and_smuggled_bypass_options(self):
        import scripts.macos_app_bridge as bridge
        params={'workspace_root':str(self.root),'plan_path':str(self.plan),'plan_sha256':self.sha}
        with patch.object(recovery,'reconcile_completed_delivery',new_callable=AsyncMock,return_value={'status':'rendered_pending_review'}) as execute:
            result=bridge._command({'command':'reconcile_openmontage_completed_delivery','params':params})
            self.assertEqual(result,{'status':'rendered_pending_review'})
            execute.assert_awaited_once_with(self.root,str(self.plan),self.sha)
        for key in ['skip_validation','confirm','authority_directory','backend','output_path']:
            with patch.object(recovery,'reconcile_completed_delivery',new_callable=AsyncMock) as execute:
                with self.assertRaises(ValueError):bridge._command({'command':'reconcile_openmontage_completed_delivery','params':{**params,key:True}})
                execute.assert_not_awaited()

    def test_only_exact_empty_context_error_gets_one_durable_getter_retry(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        value=self.prefix();obs=self.observation(value);compiled=recovery._compile_reads(value);labels={script:name for name,script,sha in compiled};calls=[]
        empty={'reason':'official_script_error','exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}
        class Client:
            async def _fixed_script(self,script):
                calls.append(script)
                if len(calls)==1:raise OfficialProtocolError('fixture blank',diagnostic=empty)
                return obs[labels[script]]['result']
        audit=self.job/'observer-1-context';result=asyncio.run(recovery._observe(Client(),value,lambda:None,audit=audit))
        self.assertEqual(result,obs);self.assertEqual(len(calls),5);self.assertEqual(calls[0],calls[1])
        self.assertTrue(Path(str(audit)+'.failed.json').is_file());self.assertEqual(self.read(Path(str(audit)+'.result.json'))['response_sha256'],recovery.digest(obs['context']['result']))

    def test_other_getter_failure_never_retries_and_persistent_empty_stops_at_two(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        value=self.prefix();calls=[]
        class TimeoutClient:
            async def _fixed_script(self,script):calls.append(script);raise TimeoutError('fixture')
        with self.assertRaises(TimeoutError):asyncio.run(recovery._observe(TimeoutClient(),value,lambda:None,audit=self.job/'timeout-context'))
        self.assertEqual(len(calls),1)
        calls.clear();empty={'reason':'official_script_error','exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}
        class EmptyClient:
            async def _fixed_script(self,script):calls.append(script);raise OfficialProtocolError('fixture',diagnostic=empty)
        with self.assertRaises(OfficialProtocolError):asyncio.run(recovery._observe(EmptyClient(),value,lambda:None,audit=self.job/'empty-context'))
        self.assertEqual(len(calls),2);self.assertEqual(self.read(self.job/'empty-context.result.json')['status'],'read_retry_failed')

    def test_consumer_rejects_late_unknown_during_expensive_output_validation(self):
        directory,proof,loudness=self.core_fixture()
        def race(*args):self.put(directory/'grade-export.unknown.json',{'status':'unknown'});return loudness
        with patch('scripts.openmontage_audio.measure_loudness',side_effect=race):
            with self.assertRaisesRegex(ValueError,'inventory changed'):recovery._check_core(self.root,self.plan,self.sha,repeat_decode=False)

    def relocated_output(self):
        proof={'technical':{'identity':list(recovery._file_identity(self.output)),'sha256':_sha(self.output)}}
        proof['technical']['identity'][0]+=100
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):(self.root/'work'/name).unlink()
        return proof,recovery._RetiredDeviceRead(self.job,proof,self.output)

    def test_retired_device_read_rejects_every_other_identity_field_and_wrong_sha(self):
        proof,read=self.relocated_output()
        for index in range(1,8):
            bad=copy.deepcopy(proof);bad['technical']['identity'][index]+=1
            with self.subTest(index=index),self.assertRaises(ValueError):recovery._RetiredDeviceRead(self.job,bad,self.output)
        bad=copy.deepcopy(proof);bad['technical']['sha256']='0'*64
        with self.assertRaises(ValueError):recovery._RetiredDeviceRead(self.job,bad,self.output)
        self.assertTrue(read.matches(proof['technical']['identity'],recovery._file_identity(self.output)))
        self.assertFalse(read.matches([read.old_device+1,self.output.stat().st_ino],[read.new_device,self.output.stat().st_ino]))

    def test_retired_device_read_refuses_native_authority_and_late_replacement(self):
        proof,read=self.relocated_output()
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER):
            marker=self.root/'work'/name;self.put(marker,{})
            with self.assertRaisesRegex(ValueError,'active native authority'):read.check()
            marker.unlink()
        new=self.output.with_name('new');new.write_bytes(self.output.read_bytes());new.replace(self.output)
        with self.assertRaisesRegex(ValueError,'changed'):read.check()

    def test_device_projection_restores_no_create_or_start_and_generic_recovery_stays_strict(self):
        from scripts.resolve_delivery_backend import recover_delivery_for_read_only
        proof,read=self.relocated_output();attempt=self.job/'native-official-delivery'
        binding=self.read(attempt/'binding.json');binding['directory_identity']['device']=read.old_device;self.put(attempt/'binding.json',binding)
        sent=self.read(attempt/'start-dispatched.json');sent['intent']['directory_identity']['device']=read.old_device;self.put(attempt/'start-dispatched.json',sent)
        kwargs=dict(timeline_id='child',timeline_name='timeline',start_frame=100,end_frame=124,fps=24,with_audio=True)
        before={p:p.read_bytes() for p in attempt.iterdir()}
        with self.assertRaisesRegex(ValueError,'binding does not match'):recover_delivery_for_read_only(self.job,self.sha,self.output,**kwargs)
        state=read.state(self.job,self.sha,self.output,**kwargs)
        self.assertEqual(state.phase,'unknown');self.assertIsNone(state.pending)
        with self.assertRaises(ValueError):state.create_intent()
        with self.assertRaises(ValueError):state.start_intent()
        self.assertEqual(before,{p:p.read_bytes() for p in attempt.iterdir()})
        self.assertFalse((attempt/'start-verified.json').exists())

    def test_checkpoint_projection_only_changes_verified_input_device_stamps(self):
        from scripts.resolve_color_checkpoint import _Inputs
        proof,read=self.relocated_output();path=self.directory/'CurrentGradeReadback.drp'
        current={'input_stamps':{str(path):list(_Inputs.stamp(path.stat()))},'input_sha256':{str(path):_sha(path)},'grade_body_proofs':[{'matches':True}]}
        saved=copy.deepcopy(current);saved['input_stamps'][str(path)][0]=read.old_device
        self.assertEqual(read.grade(current,saved),saved);self.assertEqual(current['input_stamps'][str(path)][0],read.new_device)
        for change in ('inode','hash','grade','set','other_device'):
            bad=copy.deepcopy(saved)
            if change=='inode':bad['input_stamps'][str(path)][1]+=1
            elif change=='hash':bad['input_sha256'][str(path)]='0'*64
            elif change=='grade':bad['grade_body_proofs'][0]['matches']=False
            elif change=='set':bad['input_stamps']['/foreign']=bad['input_stamps'].pop(str(path))
            else:bad['input_stamps'][str(path)][0]+=1
            with self.subTest(change=change),self.assertRaises(ValueError):read.grade(current,bad)

    def test_checkpoint_mount_projection_allows_only_exact_bound_sibling_inputs(self):
        from scripts.resolve_color_checkpoint import _Inputs
        _,read=self.relocated_output()
        sibling=self.job.parent/('openmontage-app-'+'a'*32)
        sibling.mkdir()
        path=sibling/'BeforeTechnicalColor.drp'
        path.write_bytes(b'grade fixture')
        sha=_sha(path)
        current={'input_stamps':{str(path):list(_Inputs.stamp(path.stat()))},'input_sha256':{str(path):sha}}
        saved=copy.deepcopy(current);saved['input_stamps'][str(path)][0]=read.old_device
        self.assertEqual(read.grade(current,saved,lineage={'original_backup':{'path':str(path),'sha256':sha}}),saved)
        for lineage in (None, {'original_backup':{'path':str(path),'sha256':'0'*64}}):
            with self.assertRaisesRegex(ValueError,'input changed'):
                read.grade(current,saved,lineage=lineage)

    def test_sealed_selector_requires_exact_receipts_and_does_not_select_pending(self):
        directory,proof,loudness=self.core_fixture()
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):(self.root/'work'/name).unlink()
        self.assertIsNone(recovery._sealed_archive_device_read(self.root,self.job,self.sha,directory))
        proof['technical']['identity'][0]+=100;self.put(directory/'proof.json',proof)
        value={'state':type('State',(),{'output':self.output,'digest':self.sha})(),'job':self.job}
        candidate=recovery.candidate_for(value,proof,directory);receipt=self.folder/'completion-reconciled.json'
        self.put(receipt,candidate);self.put(self.job/'final-current.json',candidate)
        seal={'format':'montage-completed-delivery-seal-1','intent_sha256':_sha(self.job/recovery.INTENT),'proof_sha256':_sha(directory/'proof.json'),'receipt_sha256':_sha(receipt),'pointer_sha256':_sha(self.job/'final-current.json'),'candidate':candidate};self.put(directory/'publication-seal.json',seal)
        self.assertIsInstance(recovery._sealed_archive_device_read(self.root,self.job,self.sha,directory),recovery._RetiredDeviceRead)
        for key in ('intent_sha256','proof_sha256','receipt_sha256','pointer_sha256','format'):
            bad=copy.deepcopy(seal);bad[key]='wrong';self.put(directory/'publication-seal.json',bad)
            with self.subTest(key=key),self.assertRaises(ValueError):recovery._sealed_archive_device_read(self.root,self.job,self.sha,directory)
        self.put(directory/'publication-seal.json',seal);self.put(receipt,{**candidate,'final_film':True})
        with self.assertRaises(ValueError):recovery._sealed_archive_device_read(self.root,self.job,self.sha,directory)
        marker=self.root/'work'/ACTIVE_NATIVE_WRITE;self.put(marker,{})
        self.assertIsNone(recovery._sealed_archive_device_read(self.root,self.job,self.sha,directory))

    def sealed_fixture(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        from scripts.resolve_delivery_restart import _blocker_value
        directory,proof,loudness=self.core_fixture()
        value=recovery.prefix(self.root,self.plan,self.sha,archive=directory/'authority')
        for key,name in [('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION)]:
            (self.root/'work'/name).rename(directory/'retired-authority'/(key+'.json'))
        intent=self.read(self.job/recovery.INTENT);self.put(directory/'retired-blocker.json',_blocker_value(intent))
        candidate=recovery.candidate_for(value,proof,directory);receipt=self.folder/'completion-reconciled.json'
        self.put(receipt,candidate);self.put(self.job/'final-current.json',candidate)
        self.put(directory/'publication-seal.json',{'format':'montage-completed-delivery-seal-1','intent_sha256':_sha(self.job/recovery.INTENT),'proof_sha256':_sha(directory/'proof.json'),'receipt_sha256':_sha(receipt),'pointer_sha256':_sha(self.job/'final-current.json'),'candidate':candidate})
        return directory,proof,candidate

    def test_sealed_publication_requires_retired_markers_and_blocker(self):
        directory,proof,candidate=self.sealed_fixture()
        self.assertEqual(recovery.validate_publication(self.root,self.job,self.sha,candidate),proof)
        for path in (directory/'retired-authority/active.json',directory/'retired-authority/session.json',directory/'retired-blocker.json'):
            saved=path.with_name('temporary');path.rename(saved)
            with self.subTest(path=path.name),self.assertRaises((ValueError,FileNotFoundError)):
                recovery.validate_publication(self.root,self.job,self.sha,candidate)
            saved.rename(path)
        from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
        self.put(self.root/'work'/DELIVERY_RETIREMENT_BLOCKER,{})
        with self.assertRaises(ValueError):recovery.validate_publication(self.root,self.job,self.sha,candidate)

    def test_retired_marker_projection_requires_exact_contents_inode_and_mapping(self):
        from scripts.resolve_pending_quarantine import _file_stamp
        proof,read=self.relocated_output();path=self.job/'retired.json';self.put(path,{'same':'authority'})
        stamp=list(_file_stamp(path));stamp[0]=read.old_device
        intent={'authority_stamps':{'active':stamp},'authority_sha256':{'active':_sha(path)}}
        before=copy.deepcopy(intent);self.assertTrue(read.marker(path,intent,'active'));self.assertEqual(intent,before)
        for index in (0,1,2,3,5,6,7):
            bad=copy.deepcopy(intent);bad['authority_stamps']['active'][index]+=1
            with self.subTest(index=index):
                try:result=read.marker(path,bad,'active')
                except ValueError:result=False
                self.assertFalse(result)
        self.put(path,{'changed':'authority'})
        self.assertFalse(read.marker(path,intent,'active'))
