import copy
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts.resolve_backend import canonical
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_pending_recovery_proof import PendingProofExports
from scripts.resolve_pending_recovery_verify import verify_pending_recovery_proof
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_recovery_environment import inspect_recovery_environment
from scripts.resolve_production_actions import compile_production_action


class PendingVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name).resolve()
        self.job=self.root/'work/openmontage-app-test';self.job.mkdir(parents=True)
        self.plan=self.job/'assembly-plan.json';self.plan.write_text('{}');self.digest='a'*64
        self.directory=self.job/('native-official-post-reboot-proof-'+'1'*32);self.directory.mkdir()
        self.old=self.job/('native-official-capture-'+'2'*32);self.old.mkdir()
        self.context={'project_id':'p','timeline_id':'t'}
        self.snapshot={k:{} for k in ('inventory','source_color','grades','gallery')}
        self.snapshot.update(context=self.context,project={'id':'p','name':'Project'},rendering=False,
            timelines=[],settings={'perfCacheClipsLocation':''},inspection={'timeline_frame_rate':24},
            structure={'tracks':{'video':{'tracks':[{'items':[]}]}}},view={'page':'color','timecode':'01:00:00:00'})
        self.backend=SimpleNamespace(workspace=self.root,job=self.job,digest=self.digest,baseline=self.snapshot,
            expected_context=self.context,owned_project_id='p',receipt={'project':{'id':'p','name':'Project'},'shots':[]},
            sources={},media={},grade_inputs={},_check_anchors=lambda:None,_snapshot_params=lambda:{'full':True})
        active={'format':'montage-active-native-write-1','operation_id':'operation-0005','expected_context':self.context,'job_id':self.job.name,
            'plan_sha256':self.digest,'journal_directory':str(self.old)}
        session={k:v for k,v in active.items() if k not in {'operation_id','expected_context'}}
        session['format']='montage-official-native-session-1'
        session['owner_pid']=12345
        original_binding={'format':'montage-official-timeline-1','backend':'blackmagic-official-stdio-v1',
            'job_id':self.job.name,'plan_path':str(self.plan),'plan_sha256':self.digest,'purpose':'capture_picture',
            'source_bindings_sha256':hashlib.sha256(canonical({})).hexdigest()}
        actions=[('project_manager','export_recovery_project',{'name':'Project','path':str(self.old/'Original.drp'),'expected_project_id':'p'}),
            ('timeline','export',{'path':str(self.job/'Clock1.fcpxml'),'format':'fcpxml'}),
            ('timeline','export',{'path':str(self.job/'Clock2.fcpxml'),'format':'fcpxml'}),
            ('resolve_control','open_page',{'page':'color'}),
            ('timeline','capture_frame',{'path':str(self.job/'preview.png'),'settle_path':str(self.job/'settle.png'),
                'timecode':'01:00:00:00','record_frame':0,'track_type':'video','track_index':1,'item_index':0,
                'timeline_item_id':'item','media_pool_item_id':'media'})]
        original_records={}
        for n,(tool,action,params) in enumerate(actions,1):
            _,_,template=compile_production_action(tool,action,params,self.context,preflight=self.snapshot)
            row={**original_binding,'operation_id':f'operation-{n:04d}','expected_context':self.context,
                'tool':tool,'action':action,'params':params,'preflight':self.snapshot,'template_sha256':template}
            original_records[self.old/f'operation-{n:04d}.prepared.json']=row
            original_records[self.old/f'operation-{n:04d}.dispatched.json']={**row,'dispatched_at':1}
            if n<5:
                original_records[self.old/f'operation-{n:04d}.verified.json']={**row,'status':'verified','value':{'success':True},'readback':self.snapshot}
                original_records[self.old/f'operation-{n:04d}.observed.json']={'value':{'success':True},'snapshot':self.snapshot}
                original_records[self.old/f'operation-{n:04d}.authority.json']={**active,'operation_id':f'operation-{n:04d}','backend':'blackmagic-official-stdio-v1'}
        prepared=original_records[self.old/'operation-0005.prepared.json']
        records={self.root/'work/.resolve-active-native-write.json':active,
            self.root/'work/.resolve-official-native-session.json':session,
            self.old/'binding.json':original_binding,
            self.old/'operation-0005.prepared.json':prepared,
            self.old/'operation-0005.dispatched.json':{**prepared,'dispatched_at':1},
            self.old/'operation-0005.unknown.json':{'status':'unknown','automatic_retry_allowed':False}}
        for path,value in records.items():_event(path,value)
        self.original={str(p):p.read_bytes() for p in records};hashes={str(p):_stable_read(p)[1] for p in records}
        for path,value in original_records.items():
            if path not in records:_event(path,value)
        env=inspect_recovery_environment(self.snapshot,[self.snapshot,self.snapshot])
        env.update(readbacks=[self.snapshot,self.snapshot],sources_sha256={},authority_sha256={
            'active':hashes[str(self.root/'work/.resolve-active-native-write.json')],
            'session':hashes[str(self.root/'work/.resolve-official-native-session.json')]})
        self.proof={'all_grade_bodies_match':True,'grade_bindings':[],'timeline_grade_body_proofs':[]}
        client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.send))
        exports=PendingProofExports(self.backend,self.directory,client,self.snapshot,hashes)
        env.update(job_id=self.job.name,plan_sha256=self.digest,original_authority_preserved=True,client_code_sha256=exports.code_sha)
        binding={'format':'montage-pending-recovery-proof-binding-1','job_id':self.job.name,
            'plan_path':str(self.plan),'plan_sha256':self.digest,'journal_directory':str(self.directory),
            'original_journal_directory':str(self.old),'original_authority_sha256':hashes,
            'expected_context':self.context,'environment_observation':env,
            'client_code_sha256':exports.code_sha,'official_binary_sha256':exports.binary_sha,
            'original_attempt_retry_allowed':False,'original_authority_retirement_allowed':False}
        _event(self.directory/'binding.json',binding)
        _event(self.old/'post-reboot-proof-claim.json',{'format':'montage-pending-recovery-proof-claim-1',
            'job_id':self.job.name,'plan_sha256':self.digest,'journal_directory':str(self.directory),'owner_pid':12345,'automatic_retry_allowed':False})
        with patch('scripts.resolve_pending_recovery_proof._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value=self.proof), \
             patch('scripts.openmontage_source_clock.verify_source_clock',return_value=[]):
            grade,_=await exports.export('grade');clock,_=await exports.export('clock')
        _event(self.directory/'business-result.json',{'format':'montage-pending-recovery-proof-result-1',
            'status':'fresh_grade_and_clock_verified_original_capture_unknown','job_id':self.job.name,
            'plan_sha256':self.digest,'journal_directory':str(self.directory),'grade_artifact':grade,'clock_artifact':clock,
            'native_exports':2,'grade_mutations':0,'clip_grade_count':0,'clock_shot_count':0,
            'original_authority_preserved':True,'original_attempt_retry_allowed':False,
            'original_authority_retirement_allowed':False,'picture_approved':False,'final_film':False})

    async def send(self,script):
        if 'manager.ExportProject(' in script:
            (self.directory/'CurrentGradeReadback.drp').write_bytes(b'drp')
            value={'success':True,'project_id':'p','with_stills_and_luts':True}
        elif 't.Export(' in script:
            (self.directory/'SourceClock.fcpxml').write_text('<fcpxml/>')
            value={'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'}
        else:value=copy.deepcopy(self.snapshot)
        return {'context':self.context,'value':value}

    def artifact(self,path,project):return {'path':str(path),'sha256':_sha(path),'project_id':project,'crc_verified':True}

    def verify(self, **kwargs):
        with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=self.backend), \
             patch('scripts.resolve_pending_recovery_verify._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value=self.proof), \
             patch('scripts.openmontage_source_clock.verify_source_clock',return_value=[]):
            return verify_pending_recovery_proof(self.root,self.plan,self.digest,self.directory,**kwargs)

    def archive_pair(self):
        archive=self.job/('native-official-post-reboot-quarantine-'+'3'*32);archive.mkdir()
        pair=(self.root/'work/.resolve-active-native-write.json',self.root/'work/.resolve-official-native-session.json')
        hashes={str(p):_sha(p) for p in pair}
        for p,name in zip(pair,('original-active-authority.json','original-session-authority.json')):
            p.rename(archive/name)
        _event(archive/'binding.json',{'format':'montage-pending-capture-quarantine-1',
            'job_id':self.job.name,'plan_path':str(self.plan),'plan_sha256':self.digest,
            'journal_directory':str(archive),'original_journal_directory':str(self.old),
            'diagnostic_journal_directory':str(self.directory),'original_authority_sha256':hashes,
            'original_capture_status':'unknown','original_attempt_retry_allowed':False,'picture_approved':False})
        return archive

    async def test_exact_archived_pair_verifies_without_granting_retirement(self):
        archive=self.archive_pair()
        result=self.verify(quarantine_directory=archive)
        self.assertEqual(len(result['archived_authority_paths']),2)
        self.assertFalse(result['original_authority_retirement_allowed'])
        with self.assertRaises(FileNotFoundError):self.verify()

    async def test_retained_pair_requires_exact_both_globals_and_never_grants_retirement(self):
        archive=self.archive_pair()
        for p in (self.root/'work/.resolve-active-native-write.json',self.root/'work/.resolve-official-native-session.json'):
            p.write_bytes(self.original[str(p)]);p.chmod(0o600)
        result=self.verify(quarantine_directory=archive,allow_retained_authority=True)
        self.assertFalse(result['original_authority_retirement_allowed'])
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive)
        marker=self.root/'work/.resolve-official-native-session.json';marker.write_text('{}')
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive,allow_retained_authority=True)
        marker.unlink()
        with self.assertRaises(FileNotFoundError):self.verify(quarantine_directory=archive,allow_retained_authority=True)

    async def test_archive_only_proof_does_not_authorize_or_depend_on_current_write_state(self):
        archive=self.archive_pair()
        (self.root/'work/.resolve-active-native-write.json').write_text('{"new_write":"unknown"}')
        result=self.verify(quarantine_directory=archive,archive_only=True)
        self.assertFalse(result['original_authority_retirement_allowed'])
        self.assertFalse(result['picture_approved']);self.assertEqual(result['native_writes'],0)
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive)
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive,archive_only=True,allow_retained_authority=True)

    async def test_archive_rejects_changed_bytes_binding_extra_files_and_global_pair(self):
        archive=self.archive_pair()
        for name in ('original-active-authority.json','binding.json'):
            p=archive/name;original=p.read_bytes();p.write_bytes(b'{}')
            with self.subTest(name=name),self.assertRaises(ValueError):self.verify(quarantine_directory=archive)
            p.write_bytes(original)
        extra=archive/'unexpected.json';extra.write_text('{}')
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive)
        extra.unlink()
        global_path=self.root/'work/.resolve-active-native-write.json';global_path.write_text('{}')
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive)
        global_path.unlink();global_path.symlink_to(archive/'absent')
        with self.assertRaises(ValueError):self.verify(quarantine_directory=archive)

    async def test_archive_rejects_global_pair_reappearing_during_verification(self):
        archive=self.archive_pair()
        def changed():
            (self.root/'work/.resolve-official-native-session.json').write_text('{}')
        self.backend._check_anchors=changed
        with self.assertRaisesRegex(ValueError,'global authority changed'):
            self.verify(quarantine_directory=archive)

    async def test_archive_rejects_symlink_and_cross_task_directory(self):
        archive=self.archive_pair()
        alias=self.job/('native-official-post-reboot-quarantine-'+'4'*32);alias.symlink_to(archive,target_is_directory=True)
        with self.assertRaises(ValueError):self.verify(quarantine_directory=alias)
        other=self.root/'work/openmontage-app-other';other.mkdir()
        moved=other/archive.name;archive.rename(moved)
        with self.assertRaises(ValueError):self.verify(quarantine_directory=moved)

    async def test_archive_parent_symlink_replacement_during_verification_is_rejected(self):
        archive=self.archive_pair()
        def changed(*args,**kwargs):
            moved=archive.with_name('moved-archive');archive.rename(moved)
            archive.symlink_to(moved,target_is_directory=True)
            return self.proof
        with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=self.backend), \
             patch('scripts.resolve_pending_recovery_verify._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',side_effect=changed), \
             patch('scripts.openmontage_source_clock.verify_source_clock',return_value=[]):
            with self.assertRaisesRegex(ValueError,'no longer canonical'):
                verify_pending_recovery_proof(self.root,self.plan,self.digest,self.directory,quarantine_directory=archive)

    async def test_complete_records_verify_without_granting_retirement(self):
        result=self.verify();self.assertEqual(result['clock_shot_count'],0)
        self.assertFalse(result['original_authority_retirement_allowed'])
        self.assertEqual({p:Path(p).read_bytes() for p in self.original},self.original)

    async def test_record_artifact_original_marker_and_extra_file_changes_are_rejected(self):
        paths=[self.directory/'operation-0001.dispatched.json',self.directory/'CurrentGradeReadback.drp',
               self.root/'work/.resolve-active-native-write.json']
        for path in paths:
            original=path.read_bytes();path.write_bytes(b'{}')
            with self.subTest(path=path.name),self.assertRaises(ValueError):self.verify()
            path.write_bytes(original)
        (self.directory/'operation-0002.unknown.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'unexpected records'):self.verify()

    async def test_original_verified_record_appearing_midverification_is_rejected(self):
        def changed(*args,**kwargs):
            (self.old/'operation-0005.verified.json').write_text('{}')
            return self.proof
        with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=self.backend), \
             patch('scripts.resolve_pending_recovery_verify._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',side_effect=changed), \
             patch('scripts.openmontage_source_clock.verify_source_clock',return_value=[]):
            with self.assertRaisesRegex(ValueError,'original capture inventory changed'):
                verify_pending_recovery_proof(self.root,self.plan,self.digest,self.directory)

    async def test_consistently_rehashed_original_template_tamper_is_still_rejected(self):
        import json
        prepared_path=self.old/'operation-0005.prepared.json'
        value=json.loads(prepared_path.read_text());value['template_sha256']='0'*64
        prepared_path.write_bytes(canonical(value))
        dispatched=self.old/'operation-0005.dispatched.json';dispatched.write_bytes(canonical({**value,'dispatched_at':1}))
        binding_path=self.directory/'binding.json';binding=json.loads(binding_path.read_text())
        for path in (prepared_path,dispatched):binding['original_authority_sha256'][str(path)]=_sha(path)
        binding_path.write_bytes(canonical(binding))
        with self.assertRaisesRegex(ValueError,'original capture fixed template differs'):self.verify()
