"""No-enqueue control-flow evidence; synthetic fixtures grant no native capability."""
import copy,json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import resolve_delivery_restart as restart
from scripts.resolve_backend import canonical
from scripts.resolve_task_backend import OFFICIAL
from scripts.resolve_production_backend import _event,_sha
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION


class DeliveryRestartPrefixTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve();self.job=self.root/'work'/('openmontage-app-'+'a'*32);self.job.mkdir(parents=True,mode=0o700)
        self.plan_path=self.job/'assembly-plan.json';self.digest='b'*64
        self.plan={'source_clock_validation':{'policy':'fixture'},'source_index_kind':'local_verified'};_event(self.plan_path,self.plan)
        self.context={'project_id':'project','timeline_id':'timeline'}
        self.journal=self.job/('native-official-recovered-delivery-'+'c'*32);self.journal.mkdir(mode=0o700)
        self.attempt=self.job/'native-official-delivery';self.attempt.mkdir(mode=0o700)
        self.output=self.job/('final-'+'d'*32);self.output.mkdir(mode=0o700)
        self.before={'context':self.context,'rendering':False,'view':{'page':'edit','timecode':'01:00:00:00'},
            'inventory':{'clips':[]},'inspection':{'timeline_frame_rate':'24'},
            'structure':{'start_frame':86400,'end_frame':86424,'start_timecode':'01:00:00:00'}}
        self.receipt={'project':{'id':'project','name':'Project'},'working_timeline':{'id':'timeline','name':'Timeline'},'timeline_fps':24.0}
        self.backend=SimpleNamespace(anchors={str(self.plan_path):_sha(self.plan_path)},sources={},
            receipt=self.receipt,expected_context=self.context,_bind_environment=lambda:None,_check_anchors=lambda:None)
        self.binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'job_id':self.job.name,
            'plan_path':str(self.plan_path),'plan_sha256':self.digest,'purpose':'deliver_recovered_music',
            'client_code_sha256':restart.AUDITED_CREATE_CODE,'official_binary_sha256':restart.AUDITED_BINARY,
            'resolve_version':'21.1','assembly_evidence_sha256':restart._digest(self.backend.anchors),
            'source_bindings_sha256':restart._digest({})}
        _event(self.journal/'binding.json',self.binding)
        _event(self.journal/'initial-native-context.json',{'database_type':'Disk','identity':{**self.context,
            'project_name':'Project','timeline_name':'Timeline'},'resolve_version':'21.1.0.14'})
        self.active={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':self.job.name,
            'plan_sha256':self.digest,'operation_id':'operation-0003','journal_directory':str(self.journal),'expected_context':self.context}
        self.session={'format':'montage-official-native-session-1','job_id':self.job.name,'plan_sha256':self.digest,
            'journal_directory':str(self.journal),'owner_pid':99999999}
        _event(self.root/'work'/ACTIVE_NATIVE_WRITE,self.active);_event(self.root/'work'/OFFICIAL_NATIVE_SESSION,self.session)
        self.grade=self.journal/'CurrentGradeReadback.drp';self.grade.write_bytes(b'synthetic-historical-artifact')
        _event(self.journal/'checkpoint-proof.json',{'fixture':'not a current grade approval'})
        target=self.job/'live-source-clock-evidence'/('native-source-clock-'+'e'*32+'.fcpxml');target.mkdir(parents=True,mode=0o700)
        self.xml=target/'Info.fcpxml';self.xml.write_bytes(b'<fixture/>')
        self.clock=self.journal/('source-clock-proof-'+'f'*32+'.json')
        _event(self.clock,{'clock':{'xml_path':str(self.xml),'xml_sha256':_sha(self.xml)}})
        self.intent={'output_directory':str(self.output),'fps':24.0,'with_audio':True}
        steps=[('project_manager','export_recovery_project',{'name':'Project','path':str(self.grade),'expected_project_id':'project'},
            {'success':True,'project_id':'project','with_stills_and_luts':True},
            {'path':str(self.grade),'sha256':_sha(self.grade),'grade_proof_sha256':_sha(self.journal/'checkpoint-proof.json')}),
            ('timeline','export',{'path':str(target),'format':'fcpxml'},
             {'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'},
             {'path':str(self.xml),'format':'fcpxml','sha256':_sha(self.xml)}),
            ('render','delivery_create_job',self.intent,None,None)]
        for i,(tool,action,params,value,artifact) in enumerate(steps,1):
            stem='operation-'+str(i).zfill(4)
            if i==3:template=restart.stopped_before_enqueue_digest(params,self.context,self.before)['template_sha256']
            else:_,_,template=compile_production_action(tool,action,params,self.context,preflight=self.before)
            record={**self.binding,'operation_id':stem,'tool':tool,'action':action,'params':params,
                'expected_context':self.context,'template_sha256':template,'preflight':self.before,
                'source_clock_gate':self.plan['source_clock_validation']}
            _event(self.journal/(stem+'.prepared.json'),record);_event(self.journal/(stem+'.dispatched.json'),{**record,'dispatched_at':100.0+i})
            if i<3:
                _event(self.journal/(stem+'.observed.json'),{'value':value,'snapshot':self.before})
                _event(self.journal/(stem+'.verified.json'),{**record,'status':'verified','value':value,'readback':self.before,
                    'verified_at':110.0+i,'artifact':artifact,'range_acceptance':'pending_exact_fcpxml_business_gate'})
                _event(self.journal/(stem+'.authority.json'),{**self.active,'operation_id':stem})
        trace=restart.stopped_before_enqueue_digest(self.intent,self.context,self.before)
        _event(self.journal/'operation-0003.unknown.json',{'status':'unknown','automatic_retry_allowed':False,
            'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error','exception_type':'ValueError',
                'error_sha256':trace['error_sha256'],'reported_fixed_assertion':None}}})
        _event(self.journal/'delivery-track-readback.json',{'job_id':self.job.name,'plan_sha256':self.digest,
            'context':self.context,'snapshot_sha256':restart._digest(self.before)})
        _event(self.attempt/'binding.json',{'format':'montage-official-delivery-attempt-1','plan_sha256':self.digest,
            'job_path':str(self.job),'output_path':str(self.output/'Film.mp4'),
            'directory_identity':{'device':self.output.stat().st_dev,'inode':self.output.stat().st_ino},
            'timeline_id':'timeline','timeline_name':'Timeline','start_frame':86400,'end_frame':86424,'fps':24.0,'with_audio':True})
        _event(self.attempt/'create-dispatched.json',{'intent':self.intent,'automatic_retry_allowed':False})
        self.close={'client_close_completed':True,'parent_exit_observed':True,'process_group_cleanup_attempted':True,
            'all_children_exit_verified':False,'resolve_side_quiescence_verified':False}
        _event(self.journal/'unknown-client-close.json',{'format':'montage-official-unknown-client-close-1','job_id':self.job.name,
            'plan_sha256':self.digest,'journal_directory':str(self.journal),'operation_outcome':'unknown','automatic_retry_allowed':False,
            'active_authority_sha256':_sha(self.root/'work'/ACTIVE_NATIVE_WRITE),
            'session_authority_sha256':_sha(self.root/'work'/OFFICIAL_NATIVE_SESSION),'client':self.close})
        mocks=[patch('scripts.resolve_task_backend._plan',return_value=(self.plan_path,self.plan)),
            patch('scripts.resolve_task_backend.task_backend',return_value={'backend':OFFICIAL}),
            patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=self.backend)]
        for mock in mocks:mock.start();self.addCleanup(mock.stop)

    def verify(self,**kwargs):return restart.verify_failed_delivery_create(self.root,self.plan_path,self.digest,**kwargs)

    def change(self,name,callback):
        path=self.journal/name;value=json.loads(path.read_text());callback(value);path.write_bytes(canonical(value))

    def test_complete_prefix_proves_only_no_enqueue_and_never_changes_original_bytes(self):
        before={p:p.read_bytes() for p in [self.root/'work'/ACTIVE_NATIVE_WRITE,self.root/'work'/OFFICIAL_NATIVE_SESSION,
            self.journal/'operation-0003.unknown.json',self.attempt/'create-dispatched.json']}
        result=self.verify()
        self.assertTrue(result['old_enqueue_not_reached']);self.assertEqual(result['original_outcome'],'unknown')
        self.assertFalse(result['new_render_authorized']);self.assertFalse(result['current_grade_verified'])
        self.assertFalse(result['render_globals_unchanged'])
        self.assertTrue(all(p.read_bytes()==value for p,value in before.items()))

    def test_matching_error_text_cannot_cover_a_different_or_post_enqueue_template(self):
        original=restart.CREATE_V1_BODY
        replacement=original.replace('job_id = p.AddRenderJob()','job_id = "not_enqueued"').replace(
            'if not p.SetRenderSettings(settings):','job_id = p.AddRenderJob()\nif not p.SetRenderSettings(settings):')
        with patch.object(restart,'CREATE_V1_BODY',replacement):
            with self.assertRaisesRegex(ValueError,'before its sole enqueue'):self.verify()
        self.change('operation-0003.prepared.json',lambda v:v.update(template_sha256='0'*64))
        with self.assertRaises(ValueError):self.verify()

    def test_extra_later_work_or_missing_export_ack_remains_blocked(self):
        extra=self.journal/'operation-0004.dispatched.json';extra.write_text('{}')
        with self.assertRaisesRegex(ValueError,'extra or incomplete'):self.verify()
        extra.unlink();(self.journal/'operation-0002.verified.json').unlink()
        with self.assertRaisesRegex(ValueError,'extra or incomplete'):self.verify()

    def test_create_ack_or_start_record_is_not_a_settings_only_failure(self):
        for name in ('create-verified.json','start-dispatched.json'):
            path=self.attempt/name;path.write_text('{}')
            with self.assertRaisesRegex(ValueError,'already has an enqueue ACK'):self.verify()
            path.unlink()

    def test_existing_output_and_replaced_output_directory_are_rejected(self):
        output=self.output/'Film.mp4';output.write_bytes(b'must preserve')
        with self.assertRaises(ValueError):self.verify()
        self.assertEqual(output.read_bytes(),b'must preserve');output.unlink()
        self.output.rmdir();self.output.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError,'output or create claim'):self.verify()

    def test_error_digest_and_numeric_boolean_cannot_fabricate_pre_enqueue_failure(self):
        self.change('operation-0003.unknown.json',lambda v:v['failure']['diagnostic'].update(error_sha256='0'*64))
        with self.assertRaisesRegex(ValueError,'exact synchronous'):self.verify()

    def test_initial_export_ack_scalar_types_are_checked(self):
        self.change('operation-0001.observed.json',lambda v:v['value'].update(success=1))
        with self.assertRaises(ValueError):self.verify()

    def test_closed_client_or_matching_original_authority_cannot_be_omitted(self):
        self.change('unknown-client-close.json',lambda v:v['client'].update(parent_exit_observed=False))
        with self.assertRaisesRegex(ValueError,'closure facts'):self.verify()

    def test_historical_archive_has_its_own_exact_task_scope(self):
        archive=self.job/('native-official-delivery-preenqueue-recovery-'+'1'*32)/'authority';archive.mkdir(parents=True,mode=0o700)
        for source,saved in [(ACTIVE_NATIVE_WRITE,'original-active-authority.json'),(OFFICIAL_NATIVE_SESSION,'original-session-authority.json')]:
            (archive/saved).write_bytes((self.root/'work'/source).read_bytes());(archive/saved).chmod(0o600)
        result=self.verify(authority_directory=archive)
        self.assertTrue(result['old_enqueue_not_reached']);self.assertFalse(result['new_render_authorized'])
        wrong=self.job/'foreign'/'authority';wrong.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError,'outside its task'):self.verify(authority_directory=wrong)

    def test_last_inventory_callback_cannot_change_an_earlier_anchor(self):
        from scripts import resolve_music_reconciliation as common
        original=common._inventory;changed=False
        def scan(path):
            nonlocal changed
            value=original(path)
            if path==self.output and not changed:
                self.change('operation-0003.unknown.json',lambda v:v.update(automatic_retry_allowed=True));changed=True
            return value
        with patch.object(common,'_inventory',side_effect=scan):
            with self.assertRaises(ValueError):self.verify()
        self.assertTrue(changed)


class DeliveryRestartTransactionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from unittest.mock import AsyncMock
        from scripts import resolve_production_backend as production
        self.f=DeliveryRestartPrefixTests('test_complete_prefix_proves_only_no_enqueue_and_never_changes_original_bytes')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.root=self.f.root;self.job=self.f.job;self.plan=self.f.plan_path;self.digest=self.f.digest
        self.lock=self.root/'work/.resolve-internal-host.lock';self.lock.write_bytes(b'');self.lock.chmod(0o600)
        self.original={name:(self.root/'work'/name).read_bytes() for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)}
        self.close_error=False;self.bad_queue=False;self.opens=0;self.reads=0
        outer=self
        class Client:
            async def __aenter__(self):outer.opens+=1;self.closed=False;return self
            async def __aexit__(self,*args):
                if outer.close_error:raise ConnectionError('injected close failure')
                self.closed=True
            async def _fixed_script(self,script):
                from scripts.resolve_official_actions import compile_action
                prefix={'context':outer.f.context}
                for name,kind,tool,action,params in restart._read_requests(prefix):
                    if kind=='production':spec,expected,_=compile_production_action(tool,action,params,outer.f.context)
                    else:spec,expected,_=compile_action(tool,action,params)
                    if script!=expected:continue
                    outer.reads+=1
                    if spec.writes:raise AssertionError('observer attempted a native mutation')
                    if kind=='production':return {'context':outer.f.context,'value':copy.deepcopy(outer.f.before)}
                    if name.startswith('queue'):return {'jobs':[{'JobId':'foreign'}] if outer.bad_queue else []}
                    return {'identity':{**outer.f.context,'project_name':'Project','timeline_name':'Timeline'},
                        'database_type':'Disk','resolve_version':'21.1.0.14'}
                raise AssertionError('non-fixed diagnostic script')
            def close_evidence(self):return {**outer.f.close,'client_close_completed':self.closed,'parent_exit_observed':self.closed}
        self.client=Client();self.real_sha=production._sha
        mocks=[patch('scripts.resolve_official_mcp.OfficialMCP',return_value=self.client),
            patch('scripts.resolve_internal_transport.client_code_sha256',return_value='9'*64),
            patch('scripts.resolve_production_backend._sha',side_effect=lambda p:
                restart.AUDITED_BINARY if Path(p)==Path('/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolveMCP') else self.real_sha(p))]
        for mocked in mocks:mocked.start();self.addCleanup(mocked.stop)

    async def recover(self):return await restart.recover_delivery_settings(self.root,self.plan,self.digest)

    def directory(self):return Path(json.loads((self.job/restart.INTENT).read_text())['journal_directory'])

    def assert_preserved(self):
        for name,value in self.original.items():self.assertEqual((self.root/'work'/name).read_bytes(),value)

    async def test_archive_and_seal_grant_only_a_distinct_uncreated_attempt(self):
        result=await self.recover();self.assertEqual(result['mode'],'restart');self.assertFalse(result['new_render_authorized'])
        self.assertNotEqual(Path(result['attempt_path']),self.f.attempt);self.assertFalse(Path(result['attempt_path']).exists())
        self.assertEqual(list(Path(result['output_path']).parent.iterdir()),[])
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists());self.assertFalse((self.root/'work'/OFFICIAL_NATIVE_SESSION).exists())
        self.assertEqual(self.opens,1);self.assertEqual(self.reads,5)
        self.assertTrue((self.f.journal/'operation-0003.unknown.json').exists())
        self.assertFalse((self.f.journal/'operation-0003.verified.json').exists())
        self.assertEqual(set(p.name for p in self.f.attempt.iterdir()),{'binding.json','create-dispatched.json'})

    async def test_sealed_reentry_never_removes_another_tasks_markers_or_reads_resolve(self):
        result=await self.recover()
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):_event(self.root/'work'/name,{'foreign':True})
        again=await self.recover();self.assertEqual(again['attempt_path'],result['attempt_path']);self.assertEqual(self.opens,1)
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):self.assertEqual(json.loads((self.root/'work'/name).read_text()),{'foreign':True})

    async def test_live_native_queue_blocks_retirement_and_creates_no_attempt(self):
        self.bad_queue=True
        with self.assertRaisesRegex(ValueError,'nonempty native queue'):await self.recover()
        self.assert_preserved();self.assertFalse((self.job/restart.PUBLICATION).exists())
        self.assertFalse((self.directory()/'publication-seal.json').exists())

    async def test_client_close_failure_keeps_original_pair_and_same_transaction(self):
        self.close_error=True
        with self.assertRaises(ConnectionError):await self.recover()
        directory=self.directory();self.assert_preserved()
        self.close_error=False;await self.recover();self.assertEqual(self.directory(),directory)

    async def test_ready_interruption_and_half_retirement_resume_only_the_same_paths(self):
        import os
        from scripts import resolve_production_backend as production
        original=production._event
        def interrupt(path,value):
            if path.name=='publication-seal.json':raise RuntimeError('seal interruption')
            return original(path,value)
        with patch('scripts.resolve_production_backend._event',side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError,'seal interruption'):await self.recover()
        directory=self.directory();intent=json.loads((self.job/restart.INTENT).read_text())
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        with self.assertRaises(ValueError):restart.validate_delivery_restart_publication(self.root,self.plan,self.digest)
        result=await self.recover()
        self.assertEqual(result['attempt_path'],intent['new_attempt_directory']);self.assertEqual(self.directory(),directory)

    async def test_foreign_marker_after_last_runtime_hash_is_not_removed(self):
        from scripts import resolve_production_backend as production
        changed=False
        def hash_and_change(path):
            nonlocal changed
            if str(path).endswith('/ResolveMCP'):
                if not (self.root/'work'/OFFICIAL_NATIVE_SESSION).exists() and not changed:
                    p=self.root/'work'/ACTIVE_NATIVE_WRITE;p.write_bytes(canonical({'foreign':True}));changed=True
                return restart.AUDITED_BINARY
            return self.real_sha(path)
        with patch('scripts.resolve_production_backend._sha',side_effect=hash_and_change):
            with self.assertRaisesRegex(ValueError,'foreign global authority'):await self.recover()
        self.assertTrue(changed);self.assertEqual(json.loads((self.root/'work'/ACTIVE_NATIVE_WRITE).read_text()),{'foreign':True})
        self.assertFalse((self.directory()/'publication-seal.json').exists())

    async def test_replaced_host_lock_refuses_to_retire_original_pair(self):
        original=self.client._fixed_script
        async def change(script):
            value=await original(script)
            self.lock.unlink();self.lock.write_bytes(b'');self.lock.chmod(0o600)
            return value
        self.client._fixed_script=change
        with self.assertRaisesRegex(ValueError,'lease changed'):await self.recover()
        self.assert_preserved()

    async def test_partial_or_tampered_publication_never_selects_an_attempt(self):
        result=await self.recover();p=self.job/restart.PUBLICATION;value=json.loads(p.read_text())
        value['new_attempt_directory']=str(self.root/'foreign');p.write_bytes(canonical(value))
        with self.assertRaisesRegex(ValueError,'publication pointer differs'):
            restart.validate_delivery_restart_publication(self.root,self.plan,self.digest)

    async def test_old_output_insertion_during_final_inventory_prevents_retirement(self):
        from scripts import resolve_music_reconciliation as common
        original=common._inventory;inserted=False
        def scan(path):
            nonlocal inserted
            value=original(path)
            if path==self.f.output and (self.job/restart.PUBLICATION).exists() and not inserted:
                (path/'Film.mp4').write_bytes(b'foreign output');inserted=True
            return value
        with patch.object(common,'_inventory',side_effect=scan):
            with self.assertRaises(ValueError):await self.recover()
        self.assertTrue(inserted);self.assert_preserved()

    async def test_crash_after_pair_retirement_keeps_a_global_blocker(self):
        from scripts.resolve_internal_instance import native_write_pending,DELIVERY_RETIREMENT_BLOCKER
        from scripts import resolve_production_backend as production
        original=production._event
        def interrupt(path,value):
            if path.name=='publication-seal.json':raise RuntimeError('crash before seal')
            return original(path,value)
        with patch('scripts.resolve_production_backend._event',side_effect=interrupt):
            with self.assertRaises(RuntimeError):await self.recover()
        self.assertTrue(native_write_pending(self.root))
        self.assertTrue((self.root/'work'/DELIVERY_RETIREMENT_BLOCKER).is_file())
        await self.recover()
        self.assertFalse(native_write_pending(self.root))

    async def test_foreign_authority_swapped_at_atomic_move_is_preserved(self):
        original=restart._rename_exclusive;swapped=False
        def swap(source,target):
            nonlocal swapped
            if source.name==OFFICIAL_NATIVE_SESSION and not swapped:
                source.unlink();source.write_bytes(canonical({'foreign':True}));source.chmod(0o600);swapped=True
            return original(source,target)
        with patch.object(restart,'_rename_exclusive',side_effect=swap):
            with self.assertRaisesRegex(ValueError,'foreign global authority moved'):await self.recover()
        self.assertTrue(swapped)
        self.assertEqual(json.loads((self.root/'work'/OFFICIAL_NATIVE_SESSION).read_text()),{'foreign':True})
        self.assertEqual((self.root/'work'/ACTIVE_NATIVE_WRITE).read_bytes(),self.original[ACTIVE_NATIVE_WRITE])

    async def test_restart_selector_pins_output_and_never_reopens_existing_attempt(self):
        from scripts.resolve_delivery_backend import DeliveryJobState,DeliveryAttemptJournal,recover_delivery_for_read_only
        result=await self.recover();attempt=Path(result['attempt_path']);output=Path(result['output_path'])
        self.assertFalse(attempt.exists())
        settings=dict(timeline_id='timeline',timeline_name='Timeline',start_frame=86400,end_frame=86424,fps=24.0,with_audio=True)
        state=DeliveryJobState(self.job,self.digest,output,**settings)
        journal=DeliveryAttemptJournal(state);journal.dispatch_create()
        self.assertEqual(journal.directory,attempt)
        self.assertEqual(json.loads((attempt/'binding.json').read_text())['attempt_selection'],result['selection_binding'])
        with self.assertRaises(FileExistsError):DeliveryAttemptJournal(DeliveryJobState(self.job,self.digest,output,**settings))
        with self.assertRaises(FileNotFoundError):recover_delivery_for_read_only(self.job,self.digest,output,**settings)
        wrong=self.job/('final-'+'9'*32);wrong.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError,'independently selected restart'):
            DeliveryJobState(self.job,self.digest,wrong/'Film.mp4',**settings)

    async def test_partial_intent_and_duplicate_restart_can_never_select_new_writes(self):
        self.bad_queue=True
        with self.assertRaises(ValueError):await self.recover()
        with self.assertRaises(ValueError):restart.select_delivery_attempt(self.job,self.digest)
        self.bad_queue=False;result=await self.recover()
        other=self.job/('native-official-delivery-restart-'+'8'*32);other.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError,'duplicate attempt'):restart.select_delivery_attempt(self.job,self.digest)
        self.assertFalse(Path(result['attempt_path']).exists())


class DeliveryNavigationTests(unittest.TestCase):
    def test_only_fixed_deliver_last_frame_drift_is_accepted_and_content_is_preserved(self):
        from scripts.resolve_delivery_backend import delivery_snapshot_matches
        before={'context':{'project_id':'p','timeline_id':'t'},'rendering':False,
            'view':{'page':'edit','timecode':'01:00:00:00'},
            'structure':{'start_timecode':'01:00:00:00','end_frame':86424},
            'inspection':{'timeline_frame_rate':'24'},'grades':{'cut':'exact'}}
        after=copy.deepcopy(before);after['view']={'page':'deliver','timecode':'01:00:00:23'}
        self.assertTrue(delivery_snapshot_matches(after,before))
        after['rendering']=True
        self.assertTrue(delivery_snapshot_matches(after,before,allow_rendering=True))
        self.assertFalse(delivery_snapshot_matches(after,before))
        for key,value in [('view',{'page':'deliver','timecode':'01:00:00:22'}),
                          ('grades',{'cut':'changed'}),('context',{'project_id':'other','timeline_id':'t'})]:
            forged=copy.deepcopy(after);forged[key]=value
            self.assertFalse(delivery_snapshot_matches(forged,before,allow_rendering=True))


class DeliverySelectionScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture=DeliveryRestartTransactionTests('test_archive_and_seal_grant_only_a_distinct_uncreated_attempt')
        self.fixture._callCleanup=unittest.TestCase._callCleanup.__get__(self.fixture)
        self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.job=self.fixture.job;self.digest=self.fixture.digest

    async def ready(self):return await self.fixture.recover()

    async def test_nested_selection_reconstructs_twice_and_does_not_share_mutable_results(self):
        await self.ready();original=restart.validate_delivery_restart_publication
        with patch.object(restart,'validate_delivery_restart_publication',wraps=original) as verify:
            with restart._delivery_selection_scope(self.job,self.digest):
                first=restart.select_delivery_attempt(self.job,self.digest);first['anchors'].clear()
                with restart._delivery_selection_scope(self.job,self.digest):
                    for _ in range(5):self.assertTrue(restart.select_delivery_attempt(self.job,self.digest)['anchors'])
                self.assertEqual(verify.call_count,1)
            self.assertEqual(verify.call_count,2)
        self.assertFalse(Path(first['attempt_path']).exists())

    async def test_state_and_journal_consume_only_the_same_bound_selection(self):
        from scripts.resolve_delivery_backend import DeliveryJobState,DeliveryAttemptJournal
        result=await self.ready();original=restart.validate_delivery_restart_publication
        with patch.object(restart,'validate_delivery_restart_publication',wraps=original) as verify:
            with restart._delivery_selection_scope(self.job,self.digest):
                state=DeliveryJobState(self.job,self.digest,result['output_path'],timeline_id='timeline',
                    timeline_name='Timeline',start_frame=86400,end_frame=86424,fps=24.0,with_audio=True)
                journal=DeliveryAttemptJournal(state)
                self.assertEqual(journal.directory,Path(result['attempt_path']))
                self.assertEqual(verify.call_count,1)
            self.assertEqual(verify.call_count,2)
        self.assertFalse((journal.directory/'create-dispatched.json').exists())

    async def test_changed_bytes_and_replaced_identity_reject_before_cached_selection(self):
        await self.ready()
        with self.assertRaises(ValueError):
            with restart._delivery_selection_scope(self.job,self.digest):
                p=self.fixture.f.journal/'operation-0003.unknown.json';v=json.loads(p.read_text());v['automatic_retry_allowed']=True
                p.write_bytes(canonical(v));restart.select_delivery_attempt(self.job,self.digest)

    async def test_extra_history_or_duplicate_restart_rejects_inside_scope(self):
        await self.ready()
        with self.assertRaises(ValueError):
            with restart._delivery_selection_scope(self.job,self.digest):
                (self.fixture.f.journal/'extra.json').write_text('{}')
                restart.select_delivery_attempt(self.job,self.digest)

    async def test_retired_authority_in_place_edit_is_a_cached_dependency(self):
        await self.ready();intent=json.loads((self.job/restart.INTENT).read_text())
        marker=Path(intent['journal_directory'])/'retired-authority/active.json'
        with self.assertRaises(ValueError):
            with restart._delivery_selection_scope(self.job,self.digest):
                value=json.loads(marker.read_text());value['job_id']='foreign';marker.write_bytes(canonical(value))
                restart.select_delivery_attempt(self.job,self.digest)

    async def test_output_directory_replacement_cannot_rebind_to_cached_proof(self):
        result=await self.ready();output=Path(result['output_path']).parent
        with self.assertRaises(ValueError):
            with restart._delivery_selection_scope(self.job,self.digest):
                output.rename(output.with_name(output.name+'-retained'));output.mkdir(mode=0o700)
                restart.select_delivery_attempt(self.job,self.digest)

    async def test_wrong_task_and_runtime_cannot_use_a_cached_success(self):
        await self.ready()
        with restart._delivery_selection_scope(self.job,self.digest):
            with self.assertRaises(ValueError):restart.select_delivery_attempt(self.job,'0'*64)
            with patch('scripts.resolve_internal_transport.client_code_sha256',return_value='0'*64):
                with self.assertRaisesRegex(ValueError,'runtime'):restart.select_delivery_attempt(self.job,self.digest)

    async def test_context_cannot_outlive_its_stack_or_cross_a_thread(self):
        import contextvars,concurrent.futures
        await self.ready()
        with restart._delivery_selection_scope(self.job,self.digest):
            context=contextvars.copy_context();bound=restart._SELECTION_SCOPE.get()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                with self.assertRaisesRegex(ValueError,'lifetime'):
                    pool.submit(context.run,restart.select_delivery_attempt,self.job,self.digest).result()
        token=restart._SELECTION_SCOPE.set(bound)
        try:
            with self.assertRaisesRegex(ValueError,'lifetime'):restart.select_delivery_attempt(self.job,self.digest)
        finally:restart._SELECTION_SCOPE.reset(token)

    async def test_child_async_task_cannot_inherit_the_parent_verification_scope(self):
        import asyncio
        await self.ready()
        async def child():return restart.select_delivery_attempt(self.job,self.digest)
        with restart._delivery_selection_scope(self.job,self.digest):
            with self.assertRaisesRegex(ValueError,'lifetime'):
                await asyncio.create_task(child())

    async def test_mutation_during_final_inventory_read_is_not_hidden_by_cache(self):
        from scripts import resolve_music_reconciliation as common
        await self.ready();original=common._inventory;changed=False
        def scan(path):
            nonlocal changed
            value=original(path)
            if path==self.fixture.f.output and not changed:
                p=self.fixture.f.journal/'operation-0003.unknown.json';p.write_bytes(p.read_bytes()+b' ');changed=True
            return value
        with self.assertRaises(ValueError):
            with restart._delivery_selection_scope(self.job,self.digest):
                with patch.object(common,'_inventory',side_effect=scan):restart.select_delivery_attempt(self.job,self.digest)
        self.assertTrue(changed)

    async def test_file_added_after_last_scope_inventory_cannot_hide_behind_directory_identity(self):
        from scripts import resolve_music_reconciliation as common
        await self.ready();original=common._inventory;changed=False
        def scan(path):
            nonlocal changed
            result=original(path)
            if path==self.fixture.f.output and not changed:
                (self.fixture.f.journal/'extra.json').write_text('{}');changed=True
            return result
        with self.assertRaises(ValueError):
            with restart._delivery_selection_scope(self.job,self.digest):
                with patch.object(common,'_inventory',side_effect=scan):restart.select_delivery_attempt(self.job,self.digest)
        self.assertTrue(changed)

    async def test_no_initial_scope_survives_appearance_of_a_recovery_claim(self):
        other=self.job.parent/('openmontage-app-'+'7'*32);other.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError,'appeared'):
            with restart._delivery_selection_scope(other,self.digest):
                (other/restart.INTENT).write_text('{}');restart.select_delivery_attempt(other,self.digest)

    def test_decorators_reject_lazy_or_async_bodies(self):
        async def asynchronous(*args):return None
        def generator(*args):yield None
        for decorator in (restart._reuse_selection_from_state,restart._reuse_selection_from_plan):
            for body in (asynchronous,generator):
                with self.assertRaisesRegex(TypeError,'synchronous only'):decorator(body)
