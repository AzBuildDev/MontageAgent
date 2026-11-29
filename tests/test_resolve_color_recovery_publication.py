"""Publication/loader contract tests; native evidence verifier is tested separately."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_color_recovery_publication as recovery
from scripts.openmontage_resolve import plan_sha256
from scripts.openmontage_preview import load_job
from scripts.resolve_backend import canonical
from scripts.resolve_task_backend import OFFICIAL, PIN


class PartialColorContinuationTests(unittest.IsolatedAsyncioTestCase):
    def test_advice_requires_the_exact_closed_owner_and_keeps_unknown_recovery_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace=Path(temp).resolve()
            work=workspace/'work'
            job=work/('openmontage-app-'+'a'*32)
            journal=job/('native-official-color-execution-'+'b'*32)
            journal.mkdir(parents=True)
            digest='c'*64
            context={'project_id':'project','timeline_id':'child'}
            prefix='operation-0062'

            def save(path,value):
                path.write_bytes(canonical(value))
                return hashlib.sha256(path.read_bytes()).hexdigest()

            shared={'job_id':job.name,'plan_sha256':digest,'journal_directory':str(journal)}
            active=save(work/recovery.ACTIVE_NATIVE_WRITE, dict(shared,format='montage-active-native-write-1',
                        backend=OFFICIAL,operation_id=prefix,expected_context=context))
            session=save(work/recovery.OFFICIAL_NATIVE_SESSION,dict(shared,format='montage-official-native-session-1',owner_pid=123))
            save(journal/f'{prefix}.prepared.json',{'tool':'timeline_item_color','action':'add_bound_local_version',
                 'expected_context':context,'params':{'item_index':5},
                 'preflight':{'structure':{'tracks':{'video':{'tracks':[{'items':[{}]*6}]}}}}})
            save(journal/f'{prefix}.unknown.json',{'status':'unknown','automatic_retry_allowed':False,
                 'failure':recovery.EMPTY_NATIVE_VERSION_REPLY})
            save(journal/'unknown-client-close.json',{'active_authority_sha256':active,'session_authority_sha256':session,
                 'client':{'client_close_completed':True,'parent_exit_observed':True}})
            plan=job/'assembly-plan.json'
            with patch.object(recovery.os,'kill'):
                self.assertIsNone(recovery.interrupted_color_advice(workspace,plan,digest))
            with patch.object(recovery.os,'kill',side_effect=ProcessLookupError):
                self.assertIsNone(recovery.interrupted_color_advice(workspace,plan,'foreign'))
                self.assertEqual(recovery.interrupted_color_advice(workspace,plan,digest),
                                 {'source_color_resume_phase':'last_cut_pending','source_color_resume_cut':6})
                continuation=journal/'interrupted-version-cut-continuation'
                continuation.mkdir()
                save(continuation/'verified.json',{'status':'native_graph_read_back'})
                save(continuation/'client-close.json',{'parent_exit_observed':True})
                self.assertEqual(recovery.interrupted_color_advice(workspace,plan,digest)['source_color_resume_phase'],
                                 'checkpoint_pending')
                save(continuation/'unknown.json',{'status':'unknown'})
                self.assertIsNone(recovery.interrupted_color_advice(workspace,plan,digest))

    async def test_reopening_only_runs_phases_without_completed_receipts(self):
        for phase, expected in [('last_cut_pending',(1,1,1)),('checkpoint_pending',(0,1,1)),
                                ('publication_pending',(0,0,1)),(None,(0,0,0))]:
            with self.subTest(phase=phase):
                advice = {'source_color_resume_phase':phase} if phase else None
                with patch.object(recovery,'interrupted_color_advice',return_value=advice), \
                     patch.object(recovery,'apply_interrupted_color_cut',new_callable=AsyncMock) as write, \
                     patch.object(recovery,'export_interrupted_color_checkpoint',new_callable=AsyncMock) as export, \
                     patch.object(recovery,'publish_interrupted_color_checkpoint',return_value={'job_id':'child'}) as publish:
                    if phase:
                        self.assertEqual(await recovery.resume_interrupted_color('/workspace','/plan','digest'),{'job_id':'child'})
                    else:
                        with self.assertRaisesRegex(ValueError,'no recoverable final cut'):
                            await recovery.resume_interrupted_color('/workspace','/plan','digest')
                    self.assertEqual((write.await_count,export.await_count,publish.call_count),expected)


class EmptySeekRecoveryTests(unittest.TestCase):
    def test_only_two_exact_readbacks_reconcile_an_empty_seek(self):
        context={'project_id':'project','timeline_id':'parent'}
        row={'timeline_item_id':'item','media_pool_item_id':'media','start':100,'end':160}
        before={'context':context,'rendering':False,'view':{'page':'color','timecode':'01:00:00:00'},
                'structure':{'tracks':{'video':{'tracks':[{'items':[row]}]}}},'grades':{'item':'original'}}
        pending={'tool':'timeline_markers','action':'seek_bound_frame','expected_context':context,
                 'preflight':before,'params':{'track_type':'video','track_index':1,'item_index':0,
                 'timeline_item_id':'item','media_pool_item_id':'media','record_frame':120,'timecode':'01:00:00:20'}}
        unknown={'status':'unknown','automatic_retry_allowed':False,'failure':{
            'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error',
            'exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}}}
        after=copy.deepcopy(before)
        after['view']['timecode']=pending['params']['timecode']
        read={'snapshot':after,'item':{'id':'item'}}
        witness={'format':'montage-parent-seek-readback-1','reads':[read,copy.deepcopy(read)],'dispatch_sha256':'a'*64}
        recovery._verify_parent_seek(pending,unknown,context,witness)

        for mutation in ('grade','page','item','timecode','missing','disagreement','out of bounds','nonempty error'):
            with self.subTest(mutation=mutation):
                p,u,w=copy.deepcopy((pending,unknown,witness))
                if mutation=='missing':
                    w['reads'].pop()
                elif mutation=='disagreement':
                    w['reads'][1]['item']['id']='other'
                elif mutation=='item':
                    for r in w['reads']:r['item']['id']='other'
                elif mutation=='nonempty error':
                    u['failure']['diagnostic']['error_sha256']='0'*64
                elif mutation=='out of bounds':
                    p['params']['record_frame']=160
                elif mutation=='grade':
                    for r in w['reads']:r['snapshot']['grades']['item']='changed'
                else:
                    for r in w['reads']:r['snapshot']['view'][mutation]='changed'
                with self.assertRaises(ValueError):
                    recovery._verify_parent_seek(p,u,context,w)


class SourceNavigationRecoveryTests(unittest.TestCase):
    def test_one_frame_difference_preserves_source_and_requires_two_live_readbacks(self):
        parent={'project_id':'project','timeline_id':'parent'}
        source={'project_id':'project','timeline_id':'source'}
        row={'id':'source','index':1}
        prior={'context':parent,'view':{'page':'color'},'timelines':[row,{'id':'child','index':3}]}
        baseline={'context':source,'view':{'page':'edit','timecode':'01:00:09:30'},
                 'timelines':[row],'rendering':False,'grades':{'item':'original'}}
        snapshot={**baseline,'timelines':prior['timelines'],'view':{'page':'color','timecode':'01:00:09:29'}}
        observed={'snapshot':snapshot,'value':{'success':True,'timecode':'01:00:09:30','timeline_id':'source'}}
        witness={'format':'montage-source-selection-readback-1','reads':[snapshot,copy.deepcopy(snapshot)],
                 'dispatch_sha256':'a'*64}
        pending={'tool':'timeline','action':'select_owned_color_source','expected_context':parent,
                 'preflight':prior,'params':{'index':1,'timeline_id':'source'}}
        unknown={'status':'unknown','automatic_retry_allowed':False,'failure':{'kind':'local_or_transport_failure'}}
        recovery._verify_source_selection(pending,unknown,baseline,observed,witness)
        disputed=copy.deepcopy(witness)
        disputed['reads'][1]['grades']['item']='other'
        with self.assertRaises(ValueError):
            recovery._verify_source_selection(pending,unknown,baseline,observed,disputed)
        wrong_ack=copy.deepcopy(observed)
        wrong_ack['value']['timecode']='01:00:09:31'
        with self.assertRaises(ValueError):
            recovery._verify_source_selection(pending,unknown,baseline,wrong_ack,witness)


class RecoveryPublicationTests(unittest.TestCase):
    def test_mount_device_change_does_not_change_historical_record(self):
        old={'checkpoint_proof':{'input_sha256':{'a':'hash','b':'other'},
             'input_stamps':{'a':[10,101,9,20,21,33060,1,501], 'b':[10,102,8,22,23,33060,1,501]}}}
        current=copy.deepcopy(old)
        for row in current['checkpoint_proof']['input_stamps'].values(): row[0]=11
        original=copy.deepcopy(old)
        self.assertTrue(recovery._recovery_record_matches(old,current))
        self.assertEqual(old,original)
        for field in (1,2,3,4,5,6,7):
            changed=copy.deepcopy(current);changed['checkpoint_proof']['input_stamps']['a'][field]+=1
            self.assertFalse(recovery._recovery_record_matches(old,changed))
        changed=copy.deepcopy(current);changed['checkpoint_proof']['input_stamps']['b'][0]=12
        self.assertFalse(recovery._recovery_record_matches(old,changed))
        changed=copy.deepcopy(current);changed['checkpoint_proof']['input_sha256']['a']='different'
        self.assertFalse(recovery._recovery_record_matches(old,changed))

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();(self.root/'work').mkdir()
        self.parent=self.root/'work'/('openmontage-app-'+'1'*32);self.parent.mkdir()
        self.failed=self.root/'work'/('openmontage-app-'+'2'*32);self.failed.mkdir()
        self.plan={'format':'openmontage-resolve-assembly-1','resolve_backend':OFFICIAL,'shots':[{'cut':1}]}
        self.digest=plan_sha256(self.plan);self.plan['plan_sha256']=self.digest
        self.path=self.parent/'assembly-plan.json';self.path.write_text(json.dumps(self.plan,indent=2))
        self.old=self.failed/'source-color-operation.json';self.old.write_text('{"status":"failed_requires_inspection"}')
        self.export=self.parent/'retained-export.drp';self.export.write_bytes(b'checkpoint fixture; no media')
        self.snapshot={'context':{'project_id':'project','timeline_id':'child'},
            'timelines':[{'id':x,'name':x,'index':i+1} for i,x in enumerate(['source','parent','child'])],
            'structure':{'tracks':{'video':{'tracks':[{'items':[{'timeline_item_id':'child-item',
                'name':'shot','start':100,'end':160,'duration':60}]}]}}},
            'grades':{'child-item':{'item':{'id':'child-item','versions':{'current':{'versionType':0}}}}}}
        parent_receipt={'status':'assembled_pending_audio_render','openmontage_plan_sha256':self.digest,
            'shots':self.plan['shots'],'project':{'id':'project','name':'project'},'timeline_fps':60,
            'source_timeline':self.snapshot['timelines'][0],'working_timeline':self.snapshot['timelines'][1],
            'timeline_items':[{'id':'parent-item','name':'shot','start':100,'end':160,'duration':60}],
            'native_source_ranges':[{'timeline_item_id':'parent-item'}],
            'frame_qc':[{'timeline_item_id':'parent-item','source_clock':{
                'native_getter_projection':{'timeline_item_id':'parent-item','native_source_start_frame':0}}}],
            'picture_check_receipt':'old-approval','picture_preview':'old-preview'}
        self.hashes={str(p):self.sha(p) for p in (self.path,self.old,self.export)}
        self.basis={'parent_job_id':self.parent.name,'failed_child_job_id':self.failed.name,'plan':self.plan,
            'parent_receipt':parent_receipt,'parent_baseline':{},'snapshot':self.snapshot,
            'roles':dict(source='source',parent='parent',child='child'),
            'checkpoint':{'path':str(self.export),'sha256':self.sha(self.export)},'checkpoint_proof':{'all_grade_bodies_match':True},
            'pipeline':{'policy':'fixture-sdr'},'color_policy':'fixture-policy','style_card_sha256':'a'*64,
            'source_conversion_applied':True,'sources':{},'inputs':self.hashes,
            'stamps':{str(p):recovery._Files.stamp(p.stat()) for p in (self.path,self.old,self.export)},
            'origin':{'parent_plan_path':str(self.path),'failed_receipt_path':str(self.old),'export_directory':str(self.parent)},
            'write_authorized':False}
        def inspected(*a,**kw):
            for name,sha in self.hashes.items():
                if self.sha(Path(name))!=sha:raise ValueError('origin changed')
            return copy.deepcopy(self.basis)
        mock=patch.object(recovery,'inspect_recovery_basis',side_effect=inspected)
        self.inspect=mock.start();self.addCleanup(mock.stop)

    @staticmethod
    def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def publish(self):
        result=recovery.publish_checkpoint_recovery(self.root,str(self.path),self.digest,str(self.old),str(self.parent))
        self.job=Path(result['plan_path']).parent
        return result

    def load(self):return load_job(self.root,str(self.job/'assembly-plan.json'),self.digest)

    def replace_file(self,path,raw):
        temp=path.with_name(path.name+'.replacement');temp.write_bytes(raw);temp.replace(path)

    def reseal(self):
        seal=json.loads((self.job/recovery.SEAL).read_text())
        seal['file_sha256']={n:self.sha(self.job/n) for n in recovery.FILES}
        self.replace_file(self.job/recovery.SEAL,canonical(seal))

    def test_new_task_loads_with_old_failure_unchanged_and_no_transferred_approval(self):
        old=self.old.read_bytes();r=self.publish();_,_,receipt=self.load()
        self.assertEqual(self.old.read_bytes(),old)
        self.assertEqual(r['new_grade_applications'],0);self.assertFalse(r['write_authorized'])
        self.assertNotEqual(self.job,self.failed)
        self.assertNotIn('picture_check_receipt',receipt);self.assertNotIn('picture_preview',receipt)
        self.assertFalse(receipt['editing_authorized'])
        self.assertEqual(receipt['frame_qc'][0]['source_clock']['native_getter_projection']['timeline_item_id'],'child-item')
        self.assertEqual(receipt['native_source_ranges'][0]['timeline_item_id'],'child-item')
        self.assertFalse(receipt['source_clock_derivation']['fresh_child_export_verified'])
        self.assertEqual((self.job/'assembly-plan.json').read_bytes(),self.path.read_bytes())
        self.assertEqual((self.job/'RecoveredCheckpoint.drp').read_bytes(),self.export.read_bytes())

    def test_missing_seal_and_tampered_output_cannot_load(self):
        self.publish();seal=(self.job/recovery.SEAL).read_bytes();(self.job/recovery.SEAL).unlink()
        with self.assertRaises((ValueError,FileNotFoundError)):self.load()
        (self.job/recovery.SEAL).write_bytes(seal);self.replace_file(self.job/'RecoveredCheckpoint.drp',b'changed')
        with self.assertRaises(ValueError):self.load()

    def test_resealed_forged_receipt_or_approval_still_fails_derivation(self):
        self.publish();p=self.job/'resolve-receipt.json';r=json.loads(p.read_text());r['editing_authorized']=True
        self.replace_file(p,canonical(r));self.reseal()
        with self.assertRaisesRegex(ValueError,'derivation'):self.load()

    def test_resealed_plan_reformat_cannot_replace_exact_parent_bytes(self):
        self.publish();self.replace_file(self.job/'assembly-plan.json',canonical(self.plan));self.reseal()
        with self.assertRaisesRegex(ValueError,'exact approved parent bytes'):self.load()

    def test_changed_origin_or_unknown_publication_kind_is_rejected(self):
        self.publish();self.old.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'origin changed'):self.load()
        self.old.write_text('{"status":"failed_requires_inspection"}')
        p=self.job/'resolve-receipt.json';r=json.loads(p.read_text());r['source_color_variant']['publication_kind']='other'
        self.replace_file(p,canonical(r));self.reseal()
        with self.assertRaisesRegex(ValueError,'unknown technical color|cannot be downgraded'):self.load()

    def test_removing_or_emptying_variant_cannot_downgrade_a_sealed_recovery(self):
        self.publish();path=self.job/'resolve-receipt.json';original=json.loads(path.read_text())
        for value in ['missing',None,{}, {'parent_job_id':self.parent.name}]:
            receipt=copy.deepcopy(original)
            if value=='missing':receipt.pop('source_color_variant')
            else:receipt['source_color_variant']=value
            self.replace_file(path,canonical(receipt));self.reseal()
            with self.assertRaisesRegex(ValueError,'cannot be downgraded'):self.load()

    def test_early_partial_publication_is_hidden_and_cannot_start_fresh_assembly(self):
        from scripts.resolve_internal_bootstrap import load_fresh_plan
        from scripts.macos_app_bridge import _list_openmontage_jobs
        create=recovery._create
        def interrupted(path,raw):
            if Path(path).name=='RecoveredCheckpoint.drp':raise OSError('controlled early interruption')
            return create(path,raw)
        with patch.object(recovery,'_create',side_effect=interrupted):
            with self.assertRaises(OSError):self.publish()
        job=next(j for j in (self.root/'work').glob('openmontage-app-*') if j not in (self.parent,self.failed))
        self.assertFalse((job/'resolve-receipt.json').exists())
        with self.assertRaisesRegex(ValueError,'already attempted'):
            load_fresh_plan(self.root,str(job/'assembly-plan.json'),self.digest)
        self.path.unlink()
        self.assertEqual(_list_openmontage_jobs({'workspace_root':str(self.root)},self.root)['jobs'],[])

    def test_normal_color_operation_cannot_be_fabricated_in_recovery_task(self):
        self.publish();(self.job/'source-color-operation.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'impersonate'):self.load()

    def test_sealed_recovery_missing_receipt_cannot_be_listed_as_fresh_assembly(self):
        from scripts.macos_app_bridge import _list_openmontage_jobs
        self.publish();self.path.unlink();(self.job/'resolve-receipt.json').unlink()
        with self.assertRaises(FileNotFoundError):
            _list_openmontage_jobs({'workspace_root':str(self.root)},self.root)

    def test_loading_is_readonly_during_another_native_session(self):
        self.publish();(self.root/'work'/recovery.OFFICIAL_NATIVE_SESSION).write_text('{}')
        self.load();self.assertTrue(self.inspect.call_args.kwargs['allow_pending_read'])

    def test_native_pending_blocks_publication_before_task_creation(self):
        (self.root/'work'/recovery.ACTIVE_NATIVE_WRITE).write_text('{}')
        # Host lease enforces this separately from the mocked evidence inspector.
        with self.assertRaises(Exception):self.publish()
        self.assertEqual(len(list((self.root/'work').glob('openmontage-app-*'))),2)

    def test_interruption_before_seal_cannot_make_a_loadable_task(self):
        create=recovery._create
        def interrupted(path,raw):
            if Path(path).name==recovery.SEAL:raise OSError('controlled interruption')
            return create(path,raw)
        with patch.object(recovery,'_create',side_effect=interrupted):
            with self.assertRaises(OSError):self.publish()
        jobs=[j for j in (self.root/'work').glob('openmontage-app-*') if j not in (self.parent,self.failed)]
        self.job=jobs[0]
        with self.assertRaises((ValueError,FileNotFoundError)):self.load()
