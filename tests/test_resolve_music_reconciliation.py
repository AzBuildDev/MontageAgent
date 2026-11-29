import copy
import json
from pathlib import Path
import tempfile
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import patch

from scripts import resolve_music_reconciliation as recovery
from scripts.resolve_backend import canonical
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_task_backend import OFFICIAL
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION


class UnknownMusicPrefixTests(unittest.TestCase):
    def test_late_append_readback_binds_the_dispatch_context_and_one_item(self):
        prepared=recovery.Evidence().pin(self.journal/'operation-0006.prepared.json')
        original=recovery.Evidence().pin(self.journal/'operation-0006.observed.json')
        snapshot=copy.deepcopy(original['snapshot'])
        snapshot['view']=prepared['preflight']['view']
        read={'context':self.context,'value':snapshot}
        witness={'format':'montage-late-music-append-readback-1','dispatched_sha256':'a'*64,
                 'reads':[read,copy.deepcopy(read)]}
        seen=recovery.observation_from_late_append(prepared,'a'*64,witness)
        p=prepared['params']
        result=recovery.inspect_acknowledged_append(prepared,seen,track_index=p['track_index'],
            media_id=p['clip_id'],soundtrack_path=p['path'],restored_view=True)
        self.assertFalse(result['original_retry_allowed'])
        for mode in ('wrong dispatch','other context','missing item','different result'):
            changed=copy.deepcopy(witness)
            if mode=='wrong dispatch':changed['dispatched_sha256']='b'*64
            elif mode=='other context':
                for r in changed['reads']:r['context']={'project_id':'elsewhere','timeline_id':'timeline'}
            elif mode=='missing item':
                for r in changed['reads']:r['value']['structure']['tracks']['audio']['tracks'][-1]['items']=[]
            else:changed['reads'][1]['value']['rendering']=True
            with self.subTest(mode=mode),self.assertRaises(ValueError):
                recovery.observation_from_late_append(prepared,'a'*64,changed)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve(); (self.root/'work').mkdir()
        self.job = self.root/'work'/('openmontage-app-'+'a'*32); self.job.mkdir()
        self.journal = self.job/('native-official-recovered-music-'+'b'*32); self.journal.mkdir()
        self.output = self.job/('music-apply-'+'c'*32); self.output.mkdir()
        self.plan = self.job/'assembly-plan.json'; self.write(self.plan, {'plan_sha256':'a'*64})
        self.digest = 'a'*64; self.context = {'project_id':'project','timeline_id':'timeline'}
        self.music = self.job/('music-'+'d'*32); self.music.mkdir()
        self.audio = self.music/'Soundtrack.wav'; self.audio.write_bytes(b'fake-pcm'); self.audio.chmod(0o600)
        self.inputs = {'format':'montage-official-soundtrack-input-binding-1','job_id':self.job.name,
            'plan_sha256':self.digest,'soundtrack_path':str(self.audio),'soundtrack_sha256':_sha(self.audio),
            'music_receipt_path':str(self.music/'operation.json'),'timeline_fps':24,
            'timeline_rate':{'numerator':24,'denominator':1,'frames':24},
            'audio_probe':{'sample_rate':48000,'channels':2,'duration_seconds':1},
            'anchors':{str(self.audio):_sha(self.audio),str(self.plan):_sha(self.plan)},
            'write_authorized':False,'audio_review':'audio_not_reviewed','final_film':False}
        self.write(self.job/'music-current.json', {'receipt_path':self.inputs['music_receipt_path']})
        self.claim = {'format':'montage-official-music-attempt-1','job_id':self.job.name,'plan_sha256':self.digest,
            'journal_directory':str(self.journal),'output_directory':str(self.output),
            'input_binding_sha256':recovery._digest(self.inputs),'automatic_retry_allowed':False,
            'audio_review':'audio_not_reviewed','final_film':False}
        self.write(self.job/'music-native-attempt.json',self.claim)
        video = {'timeline_item_id':'picture','source_start':0,'source_end':24,'native_source_end':24,
                 'right_offset':0,'media_pool_item_id':'video'}
        self.initial = {'context':self.context,'project':{'name':'Project'},'rendering':False,
            'inventory':{'clips':[{'id':'video','file_path':'/video','fps':24}]},
            'inspection':{'timeline_frame_rate':'24'},'view':{'page':'color','timecode':'01:00:00:00'},
            'source_color':{'media_properties':{'video':{'File Path':'/video'}}},
            'structure':{'start_frame':86400,'end_frame':86424,'start_timecode':'01:00:00:00','item_count':1,
                'tracks':{'video':{'track_count':1,'tracks':[{'track_index':1,'item_count':1,'items':[video]}]},
                          'audio':{'track_count':1,'tracks':[{'track_index':1,'item_count':0,'items':[]}]}}}}
        self.basis_anchors = {str(self.plan):_sha(self.plan)}
        def assert_live(value):
            if value!=self.initial: raise ValueError('basis changed')
        self.backend = SimpleNamespace(job=self.job, expected_context=self.context, owned_project_id='project',
            work_id='timeline', plan={}, receipt={'project':{'name':'Project'},'shots':[{'source_path':'/video'}]},
            anchors=self.basis_anchors, sources={}, media={'/video':{'id':'video','fps':24}}, baseline=self.initial,
            grade_inputs={'fixture':True}, registered_timeline_ids={'source':'s','parent':'p','child':'timeline'},
            _bind_environment=lambda:None, _check_anchors=lambda:None, _assert_live=assert_live)
        self.binding = {'format':'montage-official-timeline-1','job_id':self.job.name,'plan_path':str(self.plan),
            'plan_sha256':self.digest,'purpose':'apply_recovered_music','backend':OFFICIAL,'resolve_version':'21.1',
            'client_code_sha256':recovery.AUDITED_CLIENT_CODE,'official_binary_sha256':recovery.AUDITED_BINARY,
            'assembly_evidence_sha256':recovery._digest(self.basis_anchors),
            'source_bindings_sha256':recovery._digest({})}
        self.write(self.journal/'binding.json',self.binding)
        self.grade = {'all_grade_bodies_match':True,'fixture':'grade','input_stamps':{}}
        self.write(self.journal/'checkpoint-proof.json',self.grade)
        self.grade_file=self.journal/'CurrentGradeReadback.drp'; self.grade_file.write_bytes(b'grade');self.grade_file.chmod(0o600)
        self.backup=self.output/'BeforeSoundtrack.drp';self.backup.write_bytes(b'backup');self.backup.chmod(0o600)
        clocks=self.job/'live-source-clock-evidence';clocks.mkdir()
        self.clock_dir=clocks/('native-source-clock-'+'e'*32+'.fcpxml');self.clock_dir.mkdir()
        self.xml=self.clock_dir/'Info.fcpxml';self.xml.write_bytes(b'<fixture/>');self.xml.chmod(0o600)
        self.ranges=[{'timeline_item_id':'picture','fixture':'range'}]
        self.write(self.journal/('source-clock-proof-'+'f'*32+'.json'),
            {'format':'montage-recovered-source-clock-1','job_id':self.job.name,'plan_sha256':self.digest,
             'timeline_id':'timeline','picture_approved':False,'ranges':self.ranges,
             'grade_checkpoint_sha256':_sha(self.grade_file),'clock':{'xml_path':str(self.xml),'xml_sha256':_sha(self.xml)}})
        imported=copy.deepcopy(self.initial)
        imported['inventory']['clips'].append({'id':'music','name':'m','file_path':str(self.audio),'fps':'24'})
        imported['source_color']['media_properties']['music']={'File Path':str(self.audio)}
        tracked=copy.deepcopy(imported);tracked['structure']['tracks']['audio']['track_count']=2
        tracked['structure']['tracks']['audio']['tracks'].append({'track_index':2,'item_count':0,'items':[]})
        self.item={'name':'Soundtrack','timeline_item_id':'audio-item','track_type':'audio','track_index':2,'item_index':0,
            'start':86400,'end':86424,'duration':24,'source_start':0,'source_end':24,'native_source_end':22,
            'media_pool_item_id':'music','file_path':str(self.audio)}
        appended=copy.deepcopy(tracked);appended['structure']['item_count']+=1
        appended['structure']['tracks']['audio']['tracks'][1].update(item_count=1,items=[self.item])
        appended['view']={'page':'edit','timecode':'01:00:01:00'}
        export_ack={'success':True,'project_id':'project','with_stills_and_luts':True}
        rows=[('project_manager','export_recovery_project',{'name':'Project','path':str(self.grade_file),'expected_project_id':'project'}, self.initial,export_ack),
              ('timeline','export',{'path':str(self.clock_dir),'format':'fcpxml'},self.initial,{'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'}),
              ('project_manager','export_recovery_project',{'name':'Project','path':str(self.backup),'expected_project_id':'project'},self.initial,export_ack),
              ('media_pool','safe_import_media',{'paths':[str(self.audio)]},imported,{'success':True,'count':1,'clips':[{'id':'music','name':'m','file_path':str(self.audio)}]}),
              ('timeline','music_add_stereo_track',{'expected_count':1},tracked,{'success':True,'track_index':2,'sub_type':'stereo'}),
              ('timeline','music_append_soundtrack',{'clip_id':'music','path':str(self.audio),'track_index':2,'end_frame':24,'expected_fps':24},appended,{'success':True,'track_index':2,'timeline_item_id':'audio-item','media_pool_item_id':'music'})]
        before=self.initial
        for number,(tool,action,params,after,ack) in enumerate(rows,1):
            stem=f'operation-{number:04d}';_,_,template=compile_production_action(tool,action,params,self.context,preflight=before)
            if number==6:template=recovery.historical_append_template(params,self.context,before)
            record={**self.binding,'operation_id':stem,'tool':tool,'action':action,'params':params,
                    'expected_context':self.context,'template_sha256':template,'preflight':copy.deepcopy(before),
                    'source_clock_gate':None}
            self.write(self.journal/(stem+'.prepared.json'),record)
            self.write(self.journal/(stem+'.dispatched.json'),{**record,'dispatched_at':number})
            self.write(self.journal/(stem+'.observed.json'),{'value':ack,'snapshot':after})
            if number<6:
                done={**record,'status':'verified','value':ack,'readback':after,'verified_at':number+.5}
                if number in (1,2,3):
                    path={1:self.grade_file,2:self.xml,3:self.backup}[number]
                    done['artifact']={'path':str(path),'sha256':_sha(path)}
                    if number==1:done['artifact']['grade_proof_sha256']=_sha(self.journal/'checkpoint-proof.json')
                self.write(self.journal/(stem+'.verified.json'),done)
                self.write(self.journal/(stem+'.authority.json'),{'format':'montage-active-native-write-1',
                    'backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':self.digest,'operation_id':stem,
                    'journal_directory':str(self.journal),'expected_context':self.context})
            else:self.write(self.journal/(stem+'.unknown.json'),{'status':'unknown','failure':{'kind':'local_or_transport_failure'},'automatic_retry_allowed':False})
            before=copy.deepcopy(after)
        _,_,template=compile_production_action('timeline','music_track_state',{'index':2},self.context)
        self.write(self.journal/'music-track-before.json',{'format':'montage-official-music-track-read-1',
            'phase':'track_readback','job_id':self.job.name,'plan_sha256':self.digest,'expected_context':self.context,
            'music_claim_sha256':_sha(self.job/'music-native-attempt.json'),'native_operations':5,
            'tool':'timeline','action':'music_track_state','params':{'index':2},'template_sha256':template,
            'value':{'index':2,'sub_type':'stereo','enabled':True,'locked':False},'snapshot_sha256':recovery._digest(tracked)})
        self.write(self.root/'work'/ACTIVE_NATIVE_WRITE,{'format':'montage-active-native-write-1',
            'backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':self.digest,'operation_id':'operation-0006',
            'journal_directory':str(self.journal),'expected_context':self.context})
        self.write(self.root/'work'/OFFICIAL_NATIVE_SESSION,{'format':'montage-official-native-session-1',
            'job_id':self.job.name,'plan_sha256':self.digest,'journal_directory':str(self.journal),'owner_pid':123456})
        self.write(self.journal/'unknown-client-close.json',{'format':'montage-official-unknown-client-close-1',
            'job_id':self.job.name,'plan_sha256':self.digest,'journal_directory':str(self.journal),
            'operation_outcome':'unknown','automatic_retry_allowed':False,'active_authority_sha256':_sha(self.root/'work'/ACTIVE_NATIVE_WRITE),
            'session_authority_sha256':_sha(self.root/'work'/OFFICIAL_NATIVE_SESSION),'client':{'all_children_exit_verified':False,'client_close_completed':True,
            'parent_exit_observed':True,'process_group_cleanup_attempted':True,'resolve_side_quiescence_verified':False}})
        patches=[patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=self.backend),
            patch('scripts.resolve_music_backend.bind_official_soundtrack_inputs',return_value=self.inputs),
            patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value=self.grade),
            patch('scripts.openmontage_source_clock.verify_source_clock',return_value=self.ranges),
            patch('scripts.resolve_music_backend._drp_artifact',side_effect=lambda path,pid:{'path':str(path),'sha256':_sha(path),'project_id':pid})]
        for mocked in patches:mocked.start();self.addCleanup(mocked.stop)

    def write(self,path,value):
        path.write_bytes(canonical(value));path.chmod(0o600)

    def change(self,name,edit):
        path=self.journal/name;d=json.loads(path.read_text());edit(d);self.write(path,d)

    def verify(self):return recovery.verify_unknown_music_prefix(self.root,self.plan,self.digest)

    def test_exact_prefix_is_diagnostic_only_and_does_not_change_original_bytes(self):
        before={p.name:p.read_bytes() for p in self.journal.iterdir()}
        result=self.verify()
        self.assertEqual(result['original_outcome'],'unknown');self.assertFalse(result['current_native_verified'])
        self.assertFalse(result['authority_retirement_allowed']);self.assertFalse(result['original_retry_allowed'])
        self.assertEqual(result['track_index'],2);self.assertEqual(result['structural_proof']['timeline_item_id'],'audio-item')
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.journal.iterdir()})

    def test_unacknowledged_append_or_extra_drift_cannot_be_reconciled(self):
        path=self.journal/'operation-0006.observed.json';original=path.read_bytes()
        edits=[lambda d:d['value'].update(success=False),lambda d:d['value'].update(extra=True),
               lambda d:d['snapshot']['view'].update(page='deliver'),
               lambda d:d['snapshot']['view'].update(timecode='01:00:00:23'),
               lambda d:d['snapshot']['inventory']['clips'][0].update(fps=30),
               lambda d:d['snapshot']['structure']['tracks']['audio']['tracks'][1]['items'][0].update(media_pool_item_id='other')]
        for edit in edits:
            with self.subTest(edit=edit):
                path.write_bytes(original);self.change(path.name,edit)
                with self.assertRaises(ValueError):self.verify()
        path.write_bytes(original)

    def test_journal_inventory_runtime_and_chain_tampering_fail_closed(self):
        for name in ('operation-0006.verified.json','operation-0007.prepared.json','unbound.json'):
            with self.subTest(name=name):
                p=self.journal/name;self.write(p,{})
                with self.assertRaisesRegex(ValueError,'missing or extra'):self.verify()
                p.unlink()
        self.change('operation-0004.verified.json',lambda d:d['readback']['inventory']['clips'][0].update(fps=30))
        with self.assertRaisesRegex(ValueError,'verified prefix'):self.verify()

    def test_missing_ack_and_unsafe_symlink_fail_before_any_native_action(self):
        observed=self.journal/'operation-0006.observed.json';observed.unlink()
        with self.assertRaisesRegex(ValueError,'missing or extra'):self.verify()
        outside=self.root/'outside.json';self.write(outside,{});observed.symlink_to(outside)
        with self.assertRaisesRegex(ValueError,'canonical'):self.verify()

    def test_claim_and_stereo_readback_cannot_grant_unrelated_task_or_track(self):
        self.change('music-track-before.json',lambda d:d['value'].update(locked=True))
        with self.assertRaisesRegex(ValueError,'stereo readback'):self.verify()
        self.write(self.job/'music-native-attempt.json',{**self.claim,'automatic_retry_allowed':True})
        with self.assertRaisesRegex(ValueError,'claim identity'):self.verify()

    def test_failed_export_ack_cannot_be_hidden_by_matching_observed_and_verified_values(self):
        for number in (1,2):
            changed=[]
            for suffix in ('observed','verified'):
                name=f'operation-{number:04d}.{suffix}.json';path=self.journal/name;changed.append((path,path.read_bytes()))
                self.change(name,lambda d:d['value'].update(success=False))
            with self.subTest(number=number),self.assertRaisesRegex(ValueError,'acknowledgement'):
                self.verify()
            for path,raw in changed:path.write_bytes(raw)

    def test_operation_inserted_during_expensive_grade_validation_is_rejected(self):
        def changed(*args,**kwargs):
            self.write(self.journal/'operation-0007.prepared.json',{})
            return self.grade
        with patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'journal changed'):self.verify()

    def test_closure_hash_must_bind_exact_original_global_authority(self):
        self.change('unknown-client-close.json',lambda d:d.update(active_authority_sha256='f'*64))
        with self.assertRaisesRegex(ValueError,'authority differs'):self.verify()

    def test_historical_authority_requires_exact_separate_archive_and_retains_unknown(self):
        archive=self.job/('native-official-music-reconciliation-'+'9'*32)/'authority';archive.mkdir(parents=True)
        for source,target in ((ACTIVE_NATIVE_WRITE,'original-active-authority.json'),
                              (OFFICIAL_NATIVE_SESSION,'original-session-authority.json')):
            p=self.root/'work'/source;(archive/target).write_bytes(p.read_bytes());(archive/target).chmod(0o600)
            p.unlink()
        result=recovery.verify_unknown_music_prefix(self.root,self.plan,self.digest,authority_directory=archive)
        self.assertEqual(result['original_outcome'],'unknown');self.assertFalse(result['authority_retirement_allowed'])
        with self.assertRaises(FileNotFoundError):self.verify()

    def clock_fixture(self):
        with wave.open(str(self.audio),'wb') as audio:
            audio.setnchannels(2);audio.setsampwidth(3);audio.setframerate(48000)
            audio.writeframes(bytes(48000*6))
        snapshot=json.loads((self.journal/'operation-0006.observed.json').read_text())['snapshot']
        prefix={'observed_snapshot':snapshot,'input_binding':{**self.inputs,'soundtrack_sha256':_sha(self.audio)},
            'structural_proof':{'status':'soundtrack_structure_verified','timeline_item_id':'audio-item'},
            'media_pool_item_id':'music','track_index':2}
        read={'snapshots':[copy.deepcopy(snapshot),copy.deepcopy(snapshot)],
            'track':{'index':2,'sub_type':'stereo','enabled':True,'locked':False},
            'source_times':{'timeline_item_id':'audio-item','media_pool_item_id':'music',
                            'source_start_seconds':0.0,'source_end_seconds':1.0}}
        return prefix,read

    def test_audio_clock_includes_verified_pcm_and_the_unique_current_wav(self):
        prefix,read=self.clock_fixture()
        structure,media,clocks=recovery.music_clock_inputs(prefix,read,self.backend.media)
        self.assertEqual(clocks['audio-item']['sample_frames'],48000)
        self.assertEqual(clocks['audio-item']['native_source_end_seconds'],1.0)
        self.assertEqual(media[str(self.audio)]['id'],'music')
        self.assertTrue(structure['tracks']['audio']['tracks'][1]['items'][0]['file_exists'])
        self.assertNotIn('file_exists',prefix['observed_snapshot']['structure']['tracks']['audio']['tracks'][1]['items'][0])

    def test_audio_clock_rejects_one_extra_sample_wrong_identity_and_nonboolean_track(self):
        prefix,read=self.clock_fixture()
        for change in (lambda r:r['source_times'].update(source_end_seconds=1+1/48000),
                       lambda r:r['source_times'].update(timeline_item_id='other'),
                       lambda r:r['track'].update(enabled=1),
                       lambda r:r['snapshots'][1].update(rendering=0)):
            wrong=copy.deepcopy(read);change(wrong)
            with self.subTest(change=change),self.assertRaises(ValueError):
                recovery.music_clock_inputs(prefix,wrong,self.backend.media)

    def test_audio_clock_rejects_extra_item_or_pcm_content_change(self):
        prefix,read=self.clock_fixture()
        wrong=copy.deepcopy(prefix);wrong['observed_snapshot']['structure']['tracks']['audio']['tracks'][0].update(
            item_count=1,items=[{**self.item,'timeline_item_id':'foreign','track_index':1}])
        changed=copy.deepcopy(read);changed['snapshots']=[copy.deepcopy(wrong['observed_snapshot'])]*2
        with self.assertRaisesRegex(ValueError,'extra or unbound'):
            recovery.music_clock_inputs(wrong,changed,self.backend.media)
        raw=bytearray(self.audio.read_bytes());raw[-1]=1;self.audio.write_bytes(raw)
        with self.assertRaisesRegex(ValueError,'PCM bytes'):
            recovery.music_clock_inputs(prefix,read,self.backend.media)


    def make_normal(self):
        """Same complete ledger, current v2 append and restored view."""
        from scripts.resolve_internal_transport import client_code_sha256
        self.backend.color_binding={'format':'montage-completed-color-child-binding-1'}
        self.binding['client_code_sha256']=client_code_sha256()
        self.write(self.journal/'binding.json',self.binding)
        for number in range(1,7):
            for suffix in ('prepared','dispatched','verified') if number<6 else ('prepared','dispatched'):
                path=self.journal/f'operation-{number:04d}.{suffix}.json'
                row=json.loads(path.read_text());row['client_code_sha256']=self.binding['client_code_sha256']
                if number==6:
                    _,_,row['template_sha256']=compile_production_action('timeline','music_append_soundtrack',
                        row['params'],self.context,preflight=row['preflight'])
                self.write(path,row)
        observed=json.loads((self.journal/'operation-0006.observed.json').read_text())
        before=json.loads((self.journal/'operation-0006.prepared.json').read_text())['preflight']
        observed['snapshot']['view']=copy.deepcopy(before['view'])
        self.write(self.journal/'operation-0006.observed.json',observed)


class RecoveryEvidenceTests(unittest.TestCase):
    def test_change_to_an_earlier_anchor_during_last_hash_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();a=root/'a';b=root/'b'
            for p in (a,b):p.write_bytes(b'initial');p.chmod(0o600)
            e=recovery.Evidence();e.pin(a,json_file=False);e.pin(b,json_file=False)
            original=recovery._sha
            def hash_and_change(path):
                result=original(path)
                if path==b:a.write_bytes(b'changed')
                return result
            with patch('scripts.resolve_music_reconciliation._sha',side_effect=hash_and_change):
                with self.assertRaisesRegex(ValueError,'changed'):e.check()

    def test_resolve_export_mode_is_preserved_but_changes_are_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp).resolve()/'checkpoint.drp';p.write_bytes(b'checkpoint');p.chmod(0o666)
            e=recovery.Evidence();e.pin(p,json_file=False);e.check()
            self.assertEqual(p.stat().st_mode&0o777,0o666)
            p.chmod(0o600)
            with self.assertRaisesRegex(ValueError,'changed'):e.check()

    def test_replaced_binary_or_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();p=root/'pcm.wav';p.write_bytes(b'pcm');p.chmod(0o600)
            e=recovery.Evidence();e.directory(root);e.pin(p,json_file=False)
            p.unlink();p.write_bytes(b'pcm');p.chmod(0o600)
            with self.assertRaisesRegex(ValueError,'changed'):e.check()

    def test_writable_json_and_symlink_are_not_recovery_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();p=root/'evidence.json';p.write_text('{}');p.chmod(0o666)
            with self.assertRaisesRegex(ValueError,'unsafe'):recovery.Evidence().pin(p)
            p.chmod(0o600);alias=root/'alias.json';alias.symlink_to(p)
            with self.assertRaisesRegex(ValueError,'canonical'):recovery.Evidence().pin(alias)



class NormalAcknowledgedMusicTests(UnknownMusicPrefixTests):
    def setUp(self):
        super().setUp();self.make_normal()

    # The inherited historical-runtime drift-specific assertions are covered by
    # the old suite. Current normal runtime gets its own positive/adversarial path.
    def test_current_normal_prefix_restored_view_and_no_native_retry(self):
        result=self.verify()
        self.assertEqual(result['original_view'],result['observed_view'])
        self.assertFalse(result['original_retry_allowed'])
        self.assertEqual(result['original_outcome'],'unknown')
        self.change('operation-0006.observed.json',lambda d:d['value'].update(success=False))
        with self.assertRaises(ValueError):self.verify()
