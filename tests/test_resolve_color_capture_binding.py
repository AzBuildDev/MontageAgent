"""Synthetic guarded ledger; grade/XML parsers mocked, native SDK never used."""
import copy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from scripts.resolve_backend import canonical
from scripts.resolve_color_child_binding import _Files
from scripts.resolve_color_capture_binding import bind_current_color_capture
from scripts.resolve_task_backend import OFFICIAL


class CompletedColorCurrentCaptureTests(unittest.TestCase):
    def put(self,path,value):path.write_bytes(canonical(value))
    def sha(self,path):return hashlib.sha256(path.read_bytes()).hexdigest()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.workspace=Path(self.tmp.name).resolve();self.job=self.workspace/'work'/('openmontage-app-'+'1'*32)
        self.job.mkdir(parents=True);self.journal=self.job/('native-official-capture-'+'2'*32);self.journal.mkdir()
        self.preview=self.job/('preview-'+'3'*32);images=self.preview/'frames';images.mkdir(parents=True)
        self.digest='d'*64;self.context={'project_id':'project','timeline_id':'child'}
        self.baseline={'context':self.context,'project':{'id':'project'},'rendering':False,
            'view':{'page':'edit','timecode':'00:00:00:00'},'inventory':{'clips':[]},
            'structure':{'tracks':{'video':{'tracks':[{'items':[{'timeline_item_id':'item','source_start':0,
                'native_source_end':3,'right_offset':0}]}]}}},
            'inspection':{'timeline_frame_rate':24},
            'settings':{'timelineResolutionWidth':'16','timelineResolutionHeight':'16'}}
        self.inputs={'expected_items':['item']};self.plan={'shots':[{}]};frames=[]
        for i in range(3):
            p=images/f'{i}.png';Image.new('RGB',(16,16),(i*60,80,90)).save(p)
            frames.append({'path':str(p),'cut_index':1,'record_frame':i})
        self.capture={'job_id':self.job.name,'plan_sha256':self.digest,'operation':'frames',
            'status':'frames_ready_for_review','picture_verification':'pending','final_film':False,'picture_preview':None,
            'frames':frames,'review_timeline':{'id':'child'},'review_geometry':[{'rotation':0}],
            'review_candidates':[{'timeline_item_id':'item'}],
            'frame_capture_receipt':str(self.preview/'operation.json'),'receipt_path':str(self.preview/'operation.json')}
        self.historical=copy.deepcopy(self.capture);self.historical['frame_capture_receipt']=str(self.job/'preview-old'/'operation.json')
        self.put(self.preview/'operation.json',self.capture);self.put(self.job/'preview-current.json',self.capture)
        self.put(self.job/'resolve-receipt.json',{'project':{'id':'project'},'working_timeline':{'id':'child'},
                                                'timeline_items':[{'id':'item'}],'shots':[{}]})
        self.proofs={};self.roles={'source':'source','parent':'parent','child':'child'}
        for name,proofname in [('CurrentGradeReadback.drp','checkpoint-proof.json'),
                               ('AfterCaptureGradeReadback.drp','after-capture-grade-proof.json')]:
            p=self.journal/name;p.write_bytes(name.encode())
            proof={'all_grade_bodies_match':True,'checkpoint_sha256':self.sha(p),'timeline_ids':self.roles,
                   'original_backup_sha256':'b'*64,'grade_bindings':[{'timeline_item_id':'item'}],
                   'timeline_grade_body_proofs':[{}, {}, {}]}
            self.put(self.journal/proofname,proof);self.proofs[self.sha(p)]=proof
        clocks=self.job/'live-source-clock-evidence';clocks.mkdir();self.clocks=[]
        for i in range(3):
            p=clocks/f'clock-{i}.fcpxml';p.write_bytes(f'XML parser fixture {i}'.encode());self.clocks.append(p)
        self.qc=[{'cut_index':1}];clock=self.journal/'source-clock-proof.json'
        self.put(clock,{'format':'montage-recovered-source-clock-1','job_id':self.job.name,'plan_sha256':self.digest,
            'timeline_id':'child','grade_checkpoint_sha256':self.sha(self.journal/'CurrentGradeReadback.drp'),
            'picture_approved':False,'ranges':self.qc,
            'clock':{'xml_path':str(self.clocks[0]),'xml_sha256':self.sha(self.clocks[0])}})
        self.put(self.journal/'capture-publication.prepared.json',{
            'result_sha256':hashlib.sha256(canonical({k:v for k,v in self.capture.items() if k!='receipt_path'})).hexdigest(),
            'frame_sha256':{f['path']:self.sha(Path(f['path'])) for f in frames},
            'grade_before_sha256':self.sha(self.journal/'CurrentGradeReadback.drp'),
            'grade_after_sha256':self.sha(self.journal/'AfterCaptureGradeReadback.drp'),
            'source_clock_receipt':{'path':str(clock),'sha256':self.sha(clock)},'picture_approved':False})
        self.put(self.journal/'capture-publication.verified.json',{'status':'verified',
            'receipt_path':str(self.preview/'operation.json'),'receipt_sha256':self.sha(self.preview/'operation.json'),
            'pointer_sha256':self.sha(self.job/'preview-current.json'),
            'prepared_sha256':self.sha(self.journal/'capture-publication.prepared.json'),
            'grade_after_proof_sha256':self.sha(self.journal/'after-capture-grade-proof.json')})
        binding={'job_id':self.job.name,'plan_sha256':self.digest,'backend':OFFICIAL,'purpose':'capture_picture'}
        self.put(self.journal/'binding.json',binding)
        self.put(self.journal/'retired-authority.json',{'job_id':self.job.name,'plan_sha256':self.digest,'journal_directory':str(self.journal)})
        entries=[('project_manager','export_recovery_project'),('timeline','export'),('timeline','export'),
            ('resolve_control','open_page'),*([('timeline','capture_frame')]*3),('resolve_control','open_page'),
            ('timeline','export'),('project_manager','export_recovery_project')]
        for index,(tool,action) in enumerate(entries,1):
            prefix=f'operation-{index:04d}';params={};artifact={}
            if index in (1,10):
                artifact={'grade_proof_sha256':self.sha(self.journal/('checkpoint-proof.json' if index==1 else 'after-capture-grade-proof.json'))}
            if index in (2,3,9):
                p=self.clocks[{2:0,3:1,9:2}[index]];artifact={'path':str(p),'sha256':self.sha(p),'format':'fcpxml'}
            if index in (5,6,7):
                f=frames[index-5];params={'path':f['path'],'record_frame':f['record_frame'],'timeline_item_id':'item'}
                artifact={'output':{'path':f['path'],'sha256':self.sha(Path(f['path']))}}
            intent={**binding,'operation_id':prefix,'tool':tool,'action':action,'params':params,
                    'expected_context':self.context,'preflight':self.baseline}
            for suffix,body in [('prepared',intent),('dispatched',intent),
                ('observed',{'value':{'success':True},'snapshot':self.baseline}),
                ('verified',{**intent,'status':'verified','value':{'success':True},'readback':self.baseline,'artifact':artifact}),
                ('authority',{'operation_id':prefix,'job_id':self.job.name,'plan_sha256':self.digest,
                              'journal_directory':str(self.journal),'expected_context':self.context})]:
                self.put(self.journal/f'{prefix}.{suffix}.json',body)
        self.put(self.journal/'business-result.json',{'status':'frames_ready_for_review','result':self.capture,
            'native_operations':10,'picture_verified':False,'final_film':False,'original_view':{},'restored_view':{},
            'capture_publication_verified_sha256':self.sha(self.journal/'capture-publication.verified.json')})

    def bind(self,*,grade=None,clock=None,parent_binding=None):
        files=_Files();current=files.obj(self.job/'preview-current.json',self.job)
        with patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',side_effect=grade or
                   (lambda workspace,checkpoint,**kwargs:copy.deepcopy(self.proofs[checkpoint['sha256']]))), \
             patch('scripts.openmontage_source_clock.verify_source_clock',side_effect=clock or (lambda *args,**kwargs:copy.deepcopy(self.qc))):
            proof=bind_current_color_capture(files,self.job,self.digest,current,self.historical,self.inputs,self.baseline,self.plan,parent_binding=parent_binding)
        files.finish();return proof,files

    def test_guarded_current_capture_keeps_all_local_bytes_pinned_without_approval(self):
        proof,files=self.bind();self.assertFalse(proof['picture_approved'])
        self.assertEqual(proof['kind'],'guarded_color_capture')
        for p in [*self.journal.iterdir(),*self.clocks,*self.preview.rglob('*')]:
            if p.is_file():self.assertEqual(files.hashes[str(p)],self.sha(p))

    def test_grade_and_source_clock_must_rederive(self):
        with self.assertRaisesRegex(ValueError,'grade bracket does not rederive'):self.bind(grade=lambda *a,**k:{})
        with self.assertRaisesRegex(ValueError,'source clock does not rederive'):self.bind(clock=lambda *a,**k:[])

    def test_unknown_extra_native_record_or_changed_png_reject(self):
        for name in ('operation-0011.unknown.json','operation-0011.dispatched.json'):
            p=self.journal/name;self.put(p,{})
            with self.assertRaises(ValueError):self.bind()
            p.unlink()
        Path(self.capture['frames'][0]['path']).write_bytes(b'changed')
        with self.assertRaises(ValueError):self.bind()

    def test_changed_original_geometry_and_foreign_native_baseline_reject(self):
        self.historical['review_geometry']=[]
        with self.assertRaisesRegex(ValueError,'geometry'):self.bind()
        self.historical['review_geometry']=copy.deepcopy(self.capture['review_geometry'])
        self.baseline['rendering']=True
        with self.assertRaisesRegex(ValueError,'native state'):self.bind()

    def test_linked_evidence_and_inventory_mutation_reject(self):
        p=self.journal/'linked.json';p.symlink_to(self.job/'resolve-receipt.json')
        with self.assertRaises(ValueError):self.bind()
        p.unlink()
        def inject(*a,**k):
            self.put(self.journal/'new.json',{})
            return copy.deepcopy(self.qc)
        with self.assertRaisesRegex(ValueError,'directory changed|inventory changed'):self.bind(clock=inject)

    def test_existing_geometry_flag_does_not_approve_new_frames(self):
        self.capture['picture_verification']='verified_existing_geometry'
        self.put(self.preview/'operation.json',self.capture);self.put(self.job/'preview-current.json',self.capture)
        import json
        p=self.journal/'capture-publication.prepared.json';prepared=json.loads(p.read_bytes())
        prepared['result_sha256']=hashlib.sha256(canonical({k:v for k,v in self.capture.items() if k!='receipt_path'})).hexdigest()
        self.put(p,prepared)
        p=self.journal/'capture-publication.verified.json';verified=json.loads(p.read_bytes())
        verified.update(receipt_sha256=self.sha(self.preview/'operation.json'),pointer_sha256=self.sha(self.job/'preview-current.json'),
                        prepared_sha256=self.sha(self.journal/'capture-publication.prepared.json'))
        self.put(p,verified)
        p=self.journal/'business-result.json';outcome=json.loads(p.read_bytes());outcome['result']=self.capture
        outcome['capture_publication_verified_sha256']=self.sha(self.journal/'capture-publication.verified.json');self.put(p,outcome)
        proof,unused=self.bind();self.assertFalse(proof['picture_approved'])

    def test_empty_directory_or_permissions_change_during_validation_reject(self):
        def add_directory(*args,**kwargs):
            (self.journal/'unbound-empty').mkdir(exist_ok=True)
            return copy.deepcopy(self.qc)
        with self.assertRaises(ValueError):self.bind(clock=add_directory)
        (self.journal/'unbound-empty').rmdir()
        def chmod_directory(*args,**kwargs):
            self.journal.chmod(0o777)
            return copy.deepcopy(self.qc)
        try:
            with self.assertRaisesRegex(ValueError,'unsafe evidence directory'):
                self.bind(clock=chmod_directory)
        finally:self.journal.chmod(0o755)

    def test_directory_replacement_after_helper_is_detected_at_final_finish(self):
        unused,files=self.bind()
        before=self.journal.stat();other=self.journal.with_name(self.journal.name+'-replaced')
        self.journal.rename(other);self.journal.mkdir()
        self.assertNotEqual(before.st_ino,self.journal.stat().st_ino)
        with self.assertRaisesRegex(ValueError,'directory changed'):
            files.finish()

    def test_boolean_and_numeric_metadata_are_not_interchangeable(self):
        self.baseline['rendering']=0
        with self.assertRaisesRegex(ValueError,'native state'):self.bind()
        self.baseline['rendering']=False
        self.historical['frames'][0]['record_frame']=False
        with self.assertRaisesRegex(ValueError,'original frame positions'):self.bind()

    def test_preview_movie_fallback_does_not_replace_the_frame_capture_or_approve_it(self):
        import json
        movie=self.job/'EarlierPreview.mp4';movie.write_bytes(b'cached preview, not an approved film')
        pointer={**self.capture,'picture_preview':str(movie)};self.put(self.job/'preview-current.json',pointer)
        p=self.journal/'capture-publication.verified.json';verified=json.loads(p.read_bytes())
        verified['pointer_sha256']=self.sha(self.job/'preview-current.json');self.put(p,verified)
        p=self.journal/'business-result.json';outcome=json.loads(p.read_bytes())
        outcome['capture_publication_verified_sha256']=self.sha(self.journal/'capture-publication.verified.json');self.put(p,outcome)
        proof,files=self.bind();self.assertFalse(proof['picture_approved'])
        self.assertEqual(files.hashes[str(movie)],self.sha(movie))

    def test_real_native_xml_package_and_drp_modes_are_verified_without_chmod(self):
        import json
        replacements={}
        for i,old in enumerate(self.clocks):
            package=old.parent/f'native-source-clock-{i+1:032x}.fcpxml';package.mkdir();package.chmod(0o777)
            new=package/'Info.fcpxml';old.rename(new);new.chmod(0o666);replacements[str(old)]=str(new)
        def rewrite(value):
            if isinstance(value,str):return replacements.get(value,value)
            if isinstance(value,dict):return {k:rewrite(v) for k,v in value.items()}
            if isinstance(value,list):return [rewrite(v) for v in value]
            return value
        for index in (2,3,9):
            p=self.journal/f'operation-{index:04d}.verified.json';self.put(p,rewrite(json.loads(p.read_bytes())))
        clock=self.journal/'source-clock-proof.json';self.put(clock,rewrite(json.loads(clock.read_bytes())))
        p=self.journal/'capture-publication.prepared.json';prepared=json.loads(p.read_bytes())
        prepared['source_clock_receipt']['sha256']=self.sha(clock);self.put(p,prepared)
        p=self.journal/'capture-publication.verified.json';verified=json.loads(p.read_bytes())
        verified['prepared_sha256']=self.sha(self.journal/'capture-publication.prepared.json');self.put(p,verified)
        p=self.journal/'business-result.json';outcome=json.loads(p.read_bytes())
        outcome['capture_publication_verified_sha256']=self.sha(self.journal/'capture-publication.verified.json');self.put(p,outcome)
        for name in ('CurrentGradeReadback.drp','AfterCaptureGradeReadback.drp'):(self.journal/name).chmod(0o666)
        proof,files=self.bind();self.assertFalse(proof['picture_approved'])
        for path in replacements.values():
            self.assertEqual(Path(path).parent.stat().st_mode&0o777,0o777)
            self.assertEqual(Path(path).stat().st_mode&0o777,0o666)

    def test_unrelated_clock_cache_is_pinned_without_changing_authoritative_lineage(self):
        unused,before=self.bind()
        extra=self.job/'live-source-clock-evidence'/'another-session.fcpxml';extra.write_bytes(b'other session cache')
        unused,after=self.bind()
        self.assertEqual(after.hashes[str(extra)],self.sha(extra))
        self.assertIn(str(extra),after.transient_caches)
        before_authoritative={p:sha for p,sha in before.hashes.items() if p not in before.transient_caches}
        after_authoritative={p:sha for p,sha in after.hashes.items() if p not in after.transient_caches}
        self.assertEqual(before_authoritative,after_authoritative)
        for path in self.clocks:self.assertNotIn(str(path),after.transient_caches)

    def inherited_clock(self):
        parent=self.job.parent/('openmontage-app-'+'4'*32);parent.mkdir()
        journal=parent/('native-official-color-execution-'+'5'*32);journal.mkdir()
        package=self.job/'live-source-clock-evidence'/('native-source-clock-'+'6'*32+'.fcpxml')
        package.mkdir();package.chmod(0o777)
        image=package/'Info.fcpxml';image.write_bytes(b'inherited native XML');image.chmod(0o666)
        record=journal/'operation-0001.verified.json'
        self.put(record,{'tool':'timeline','action':'export','status':'verified','job_id':parent.name,
            'plan_sha256':self.digest,'expected_context':self.context,
            'artifact':{'path':str(image),'sha256':self.sha(image),'format':'fcpxml'}})
        binding={'format':'montage-completed-color-child-binding-1','job_id':self.job.name,
            'parent_job_id':parent.name,'publication_journal':str(journal),'plan_sha256':self.digest,
            'context':self.context,'anchors':{str(p):self.sha(p) for p in (record,image)},
            'file_stamps':{str(p):_Files.stamp(p.lstat()) for p in (record,image)},
            'directory_stamps':{str(package):_Files.stamp(package.lstat())}}
        return binding,record,image

    def test_recapture_accepts_exact_inherited_native_package_without_backend_or_approval(self):
        binding,record,image=self.inherited_clock()
        with self.assertRaisesRegex(ValueError,'unsafe evidence directory'):self.bind()
        with patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__') as sdk:
            proof,files=self.bind(parent_binding=binding);sdk.assert_not_called()
        self.assertEqual(proof['kind'],'guarded_color_capture');self.assertFalse(proof['picture_approved'])
        self.assertEqual(files.hashes[str(image)],self.sha(image))
        self.assertEqual(image.parent.stat().st_mode&0o777,0o777)
        self.assertEqual(image.stat().st_mode&0o777,0o666)

    def test_recapture_rejects_foreign_or_unpinned_parent_binding(self):
        binding,record,image=self.inherited_clock()
        for key,value in [('job_id','foreign'),('plan_sha256','e'*64),('context',{}),
                          ('publication_journal',str(self.journal))]:
            bad=copy.deepcopy(binding);bad[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):self.bind(parent_binding=bad)
        for key,path in [('anchors',record),('anchors',image),('file_stamps',record),('file_stamps',image)]:
            bad=copy.deepcopy(binding);del bad[key][str(path)]
            with self.subTest(key=key,path=path.name),self.assertRaises(ValueError):self.bind(parent_binding=bad)

    def test_recapture_rejects_replaced_inherited_xml_and_package_extra_member(self):
        binding,record,image=self.inherited_clock()
        extra=image.parent/'extra';extra.write_bytes(b'x')
        with self.assertRaises(ValueError):self.bind(parent_binding=binding)
        extra.unlink()
        other=image.with_name('replacement');other.write_bytes(image.read_bytes());other.replace(image)
        with self.assertRaises(ValueError):self.bind(parent_binding=binding)

    def test_inherited_cache_change_during_capture_verification_rejects(self):
        binding,record,image=self.inherited_clock()
        def change(*args,**kwargs):
            image.write_bytes(b'changed during verification')
            return copy.deepcopy(self.qc)
        with self.assertRaises(ValueError):self.bind(parent_binding=binding,clock=change)

    def add_native_settle(self):
        from scripts.resolve_production_actions import compile_production_action
        import json
        stem='operation-0005';record=json.loads((self.journal/(stem+'.verified.json')).read_text())
        output=Path(record['params']['path']);settle=output.with_name('.'+output.stem+'-settle.png')
        settle.write_bytes(output.read_bytes());settle.chmod(0o666)
        params={**record['params'],'settle_path':str(settle),'track_type':'video','track_index':1,
                'item_index':0,'media_pool_item_id':'media','timecode':'00:00:00:00'}
        _,_,template=compile_production_action('timeline','capture_frame',params,self.context,preflight=self.baseline)
        prepared=json.loads((self.journal/(stem+'.prepared.json')).read_text())
        prepared.update(params=params,template_sha256=template)
        self.put(self.journal/(stem+'.prepared.json'),prepared);self.put(self.journal/(stem+'.dispatched.json'),prepared)
        from scripts.resolve_capture_backend import png_artifact
        record.update(params=params,template_sha256=template)
        record['artifact'].update(kind='native_frame_export',settle=png_artifact(settle,(16,16)))
        self.put(self.journal/(stem+'.verified.json'),record)
        return settle,stem,record

    def test_exact_native_settle_png_with_native_permissions_is_accepted_and_pinned(self):
        settle,stem,record=self.add_native_settle()
        proof,files=self.bind()
        self.assertEqual(proof['kind'],'guarded_color_capture')
        self.assertEqual(files.hashes[str(settle)],self.sha(settle))
        self.assertEqual(settle.stat().st_mode&0o777,0o666)
        self.assertFalse(proof['picture_approved'])

    def test_settle_exception_cannot_accept_unrecorded_or_foreign_writable_file(self):
        settle,stem,record=self.add_native_settle()
        extra=settle.with_name('.foreign.png');extra.write_bytes(settle.read_bytes());extra.chmod(0o666)
        with self.assertRaises(ValueError):self.bind()
        extra.unlink();record['artifact']['settle']['path']=str(extra)
        self.put(self.journal/(stem+'.verified.json'),record)
        with self.assertRaisesRegex(ValueError,'foreign native settle'):self.bind()

    def test_settle_template_and_png_digest_must_match_the_fixed_export(self):
        settle,stem,record=self.add_native_settle()
        originals={suffix:(self.journal/(stem+'.'+suffix+'.json')).read_bytes()
                   for suffix in ['prepared','dispatched','verified']}
        import json
        for suffix,raw in originals.items():
            forged=json.loads(raw);forged['template_sha256']='a'*64
            self.put(self.journal/(stem+'.'+suffix+'.json'),forged)
        with self.assertRaisesRegex(ValueError,'unrecognized native settle export template'):self.bind()
        for suffix,raw in originals.items():(self.journal/(stem+'.'+suffix+'.json')).write_bytes(raw)
        settle.write_bytes(b'not a native PNG')
        with self.assertRaises(ValueError):self.bind()

    def test_settle_identity_is_pinned_across_expensive_capture_checks(self):
        settle,stem,record=self.add_native_settle()
        def replace(*args,**kwargs):
            other=settle.with_name('replacement');other.write_bytes(settle.read_bytes());other.replace(settle)
            return copy.deepcopy(self.qc)
        with self.assertRaises(ValueError):self.bind(clock=replace)

    def test_missing_native_settle_artifact_or_file_stays_blocked(self):
        settle,stem,record=self.add_native_settle()
        original=copy.deepcopy(record)
        del record['artifact']['settle'];self.put(self.journal/(stem+'.verified.json'),record)
        with self.assertRaisesRegex(ValueError,'missing native settle export artifact'):self.bind()
        self.put(self.journal/(stem+'.verified.json'),original);settle.unlink()
        with self.assertRaises(ValueError):self.bind()
