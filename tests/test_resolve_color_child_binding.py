"""Technical file fixtures only; no live Resolve or visual acceptance."""
import copy
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import resolve_color_child_binding as binding
from scripts.resolve_backend import canonical
from scripts.resolve_task_backend import OFFICIAL,PIN
from tests import test_resolve_color_apply_backend as fixture


class CompletedColorChildBindingTests(unittest.IsolatedAsyncioTestCase):
    fixture_name=fixture.ColorApplyTests.fixture_name
    attach=fixture.ColorApplyTests.attach
    new_backend=fixture.ColorApplyTests.new_backend
    sha=staticmethod(fixture.ColorApplyTests.sha)
    publish_operation=fixture.ColorApplyTests.publish_operation
    duplicate=fixture.ColorApplyTests.duplicate
    register_child=fixture.ColorApplyTests.register_child
    ledger=fixture.ColorApplyTests.ledger

    def setUp(self):
        fixture.ColorApplyTests.setUp(self)

    def put(self,path,value):
        Path(path).write_bytes(canonical(value))

    async def asyncSetUp(self):
        # Reuse the real publication gate's complete positive fixture, then add
        # a closed, internally consistent native ledger for attachment tests.
        await fixture.ColorApplyTests.test_complete_publication_binds_official_child_and_rejects_later_plan_or_prepared_proof_tampering(self)
        self.put(self.child/'assembly-plan.json',self.backend.plan)
        self.directory=self.backend.directory
        self.pub=copy.deepcopy(self.backend.publication_expected)
        self.states=self.pub['role_states'];self.roles=self.pub['registered_timeline_ids']
        child_rows=binding._rows(self.states['child'])
        self.pub['receipt']['timeline_items']=[{'id':r['timeline_item_id'],**{k:r[k] for k in ('name','start','end','duration')}} for r in child_rows]
        self.pub['receipt']['source_color_variant']['grade_readback']=[self.states['child']['grades'][r['timeline_item_id']]['item'] for r in child_rows]
        self.put(self.child/'resolve-receipt.json',self.pub['receipt'])
        self.native_binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'purpose':'apply_source_color',
            'job_id':self.job.name,'plan_path':str(self.plan_path),'plan_sha256':self.digest,
            'client_code_sha256':'a'*64,'official_binary_sha256':'b'*64,'resolve_version':'21.1',
            'assembly_evidence_sha256':hashlib.sha256(canonical(self.backend.anchors)).hexdigest(),
            'source_bindings_sha256':hashlib.sha256(canonical(self.backend.sources)).hexdigest()}
        self.put(self.directory/'binding.json',self.native_binding)
        self.current=copy.deepcopy(self.states['parent']);self.records=[]
        def switch(role):
            target=self.states[role]
            self.add('timeline','select_owned_timeline',{'index':next(t['index'] for t in target['timelines'] if t['id']==self.roles[role]),
                'timeline_id':self.roles[role],'timecode':target['view']['timecode']},
                {'success':True,'timeline_id':self.roles[role],'timecode':target['view']['timecode']},after=target)
        switch('source');switch('parent')
        exports={(x['role'],x['stage'],x['cut_index']):x for x in self.pub['grade_exports']}
        def export_stage(role,stage):
            if self.current['context']!=self.states[role]['context']:switch(role)
            for i,row in enumerate(binding._rows(self.states[role]),1):
                entry=exports[role,stage,i]
                params={'item_index':i-1,'folder_path':str(self.child/f'{stage}-grade-{i}'),
                    'timeline_item_id':row['timeline_item_id'],'media_pool_item_id':row['media_pool_item_id'],
                    'record_frame':row['start']+row['duration']//2}
                artifact={'artifacts':[{'format':kind,'path':entry[kind],'sha256':self.pub['file_sha256'][entry[kind]]} for kind in ('drx','png')]}
                self.add('gallery_stills','export_grade',params,{'export_succeeded':True,'temporary_still_deleted':True},artifact=artifact)
                entry['operation']=len(self.records)
                self.put(self.directory/f'operation-{len(self.records):04d}.image-health.json',{'status':'known_placeholder_not_detected'})
        export_stage('parent','original')
        backup=str(self.child/'BeforeTechnicalColor.drp')
        self.add('project_manager','export_recovery_project',{'path':backup},
                 {'success':True,'with_stills_and_luts':True},artifact={'path':backup,'sha256':self.pub['file_sha256'][backup]})
        self.add('timeline','duplicate_color_child',{'timeline_id':self.roles['parent']},
                 {'success':True,'id':self.roles['child']})
        export_stage('child','duplicate')
        template=str(self.child/'fixture.approved.drx')
        for i,row in enumerate(binding._rows(self.states['child'])):
            version=self.pub['operation']['applied'][i]['grade_version']
            locator={'item_index':i,'timeline_item_id':row['timeline_item_id']}
            self.add('timeline_item_color','add_bound_local_version',{**locator,'name':version},{'success':True})
            self.add('timeline_item_color','apply_bound_drx',{**locator,'path':template},{'success':True})
        export_stage('child','applied');export_stage('child','final');export_stage('parent','parent');switch('child')
        for frame in self.pub['capture']['frames']:
            path=Path(frame['path']);settle=path.with_name(path.stem+'-settle.png');settle.write_bytes(path.read_bytes())
            artifact={'output':{'path':str(path),'sha256':self.sha(path)},'settle':{'path':str(settle),'sha256':self.sha(settle)}}
            self.add('timeline','capture_frame',{'item_index':frame['cut_index']-1,'record_frame':frame['record_frame']},
                     {'success':True},artifact=artifact)
        export_stage('child','captured')
        self.put(self.directory/'publication.prepared.json',self.pub)
        self.publish_verified()
        self.business={'status':binding.SUCCESS,'plan_sha256':self.digest,'child_job_id':self.child.name,
            'result':{'source_color_execution_status':binding.SUCCESS,'source_color_child_plan_path':str(self.child/'assembly-plan.json'),'visual_verified':False},
            'native_operations':len(self.records),'registered_timeline_ids':self.roles,'grade_applied':True,'visual_verified':False,'final_film':False,
            'input_anchors':{**self.backend.anchors,**self.backend.inputs},'execution_files':self.pub['file_sha256']}
        self.put(self.directory/'business-result.json',self.business)
        self.put(self.directory/'retired-authority.json',{'format':'montage-official-native-session-1','job_id':self.job.name,
            'plan_sha256':self.digest,'journal_directory':str(self.directory),'owner_pid':123})

    def add(self,tool,action,params,value,*,artifact=None,after=None):
        before=copy.deepcopy(self.current);after=copy.deepcopy(after if after is not None else before)
        prefix=f'operation-{len(self.records)+1:04d}'
        record={**self.native_binding,'operation_id':prefix,'tool':tool,'action':action,'params':params,
            'expected_context':before['context'],'template_sha256':'c'*64,'preflight':before}
        verified={**record,'status':'verified','value':value,'readback':after}
        if artifact is not None:verified['artifact']=artifact
        rows={'prepared':record,'dispatched':{**record,'dispatched_at':1},'observed':{'value':value,'snapshot':after},
            'verified':verified,'authority':{'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':self.job.name,
            'plan_sha256':self.digest,'operation_id':prefix,'journal_directory':str(self.directory),'expected_context':before['context']}}
        for suffix,body in rows.items():self.put(self.directory/f'{prefix}.{suffix}.json',body)
        self.current=after;self.records.append(verified)

    def publish_verified(self):
        self.put(self.directory/'publication.verified.json',{'status':'verified','child_job_id':self.child.name,
            'prepared_sha256':self.sha(self.directory/'publication.prepared.json'),'operation_sha256':self.sha(self.operation),
            'plan_sha256':self.digest,'backend_binding_sha256':self.sha(self.child/PIN),'visual_verified':False})

    def bind(self):
        return binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest)

    async def test_complete_child_is_bound_without_native_calls_or_visual_approval(self):
        before={str(p):self.sha(p) for p in self.root.rglob('*') if p.is_file()}
        with patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',side_effect=AssertionError('must not connect')):
            result=self.bind()
        self.assertEqual(result['context'],self.states['child']['context'])
        self.assertEqual(result['baseline'],self.states['child'])
        self.assertEqual(result['source_baseline'],self.states['parent'])
        self.assertFalse(result['visual_verified']);self.assertFalse(result['write_authorized'])
        self.assertEqual(result['sources'],self.backend.sources)
        self.assertEqual(before,{str(p):self.sha(p) for p in self.root.rglob('*') if p.is_file()})

    async def test_canonical_hash_scope_rebuilds_full_lineage_and_never_caches_approval(self):
        original=binding._bind_completed_color_child
        with patch.object(binding,'_bind_completed_color_child',wraps=original) as fullbind, \
             patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',side_effect=AssertionError('no SDK')):
            with binding.canonical_color_file_read(self.root):
                first=self.bind();first['write_authorized']=True;first['visual_verified']=True
                first['current_capture']['picture_approved']=True;first['anchors'].clear()
                second=self.bind()
                self.assertFalse(second['write_authorized']);self.assertFalse(second['visual_verified'])
                self.assertFalse(second['current_capture']['picture_approved']);self.assertTrue(second['anchors'])
            self.assertEqual(fullbind.call_count,2)

    async def test_canonical_hash_scope_still_rejects_new_unknown_and_recovery_evidence(self):
        for path in (self.directory/'operation-9999.unknown.json',self.child/'recovery-publication-pending.json'):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    with binding.canonical_color_file_read(self.root):
                        self.bind();self.put(path,{});self.bind()
                path.unlink()

    async def test_pending_global_authority_and_session_reject_before_attachment(self):
        for name in (binding.ACTIVE_NATIVE_WRITE,binding.OFFICIAL_NATIVE_SESSION):
            path=self.root/'work'/name;path.write_text('{}')
            with self.assertRaises(ValueError):self.bind()
            path.unlink()

    async def test_failed_unknown_and_incomplete_journals_reject(self):
        for name in ('business-failed.json','operation-9999.unknown.json'):
            path=self.directory/name;path.write_text('{}')
            with self.assertRaises(ValueError):self.bind()
            path.unlink()
        path=self.directory/'operation-0001.authority.json';raw=path.read_bytes();path.unlink()
        with self.assertRaises(ValueError):self.bind()
        path.write_bytes(raw)

    async def test_plan_receipt_pin_claim_and_pointer_tampering_reject(self):
        paths=[self.plan_path,self.child/'assembly-plan.json',self.child/'resolve-receipt.json',self.child/PIN,
            self.job/'source-color-execution-claim.json',self.job/'source-color-execution-current.json']
        for path in paths:
            path=Path(path)
            raw=path.read_bytes();path.write_text('{}')
            with self.assertRaises((ValueError,KeyError)):self.bind()
            path.write_bytes(raw)

    async def test_operation_pending_failed_or_visual_promotion_reject(self):
        original=json.loads(self.operation.read_text())
        for updates in ({'status':'started'},{'status':'failed_requires_inspection'},{'visual_verified':True},{'parent_job_id':self.child.name}):
            self.put(self.operation,{**original,**updates})
            with self.assertRaises(ValueError):self.bind()
        self.put(self.operation,original)

    async def test_publication_and_retired_session_tampering_reject(self):
        for name in ('publication.prepared.json','publication.verified.json','retired-authority.json','business-result.json'):
            path=self.directory/name;raw=path.read_bytes();path.write_text('{}')
            with self.assertRaises((ValueError,KeyError)):self.bind()
            path.write_bytes(raw)

    async def test_changed_or_missing_grade_png_and_capture_are_rejected(self):
        entry=self.pub['grade_exports'][0]
        for name in (entry['drx'],entry['png'],self.pub['capture']['frames'][0]['path']):
            path=Path(name);raw=path.read_bytes();path.write_bytes(b'changed')
            with self.assertRaises(ValueError):self.bind()
            path.write_bytes(raw);path.unlink()
            with self.assertRaises((ValueError,FileNotFoundError)):self.bind()
            path.write_bytes(raw)

    async def test_symlink_hardlink_and_out_of_scope_outputs_reject(self):
        path=Path(self.pub['grade_exports'][0]['png']);raw=path.read_bytes();other=self.root/'other.png';other.write_bytes(raw)
        path.unlink();path.symlink_to(other)
        with self.assertRaises(ValueError):self.bind()
        path.unlink();os.link(other,path)
        with self.assertRaises(ValueError):self.bind()
        path.unlink();path.write_bytes(raw)
        self.pub['file_sha256'][str(other)]=self.sha(other)
        self.put(self.directory/'publication.prepared.json',self.pub);self.publish_verified()
        with self.assertRaises(ValueError):self.bind()

    async def test_source_change_is_rejected(self):
        path=Path(next(iter(self.backend.sources)));path.write_bytes(b'changed source')
        with self.assertRaises(ValueError):self.bind()

    async def test_swapped_project_or_timeline_in_native_readback_rejects(self):
        path=self.directory/'operation-0001.observed.json';body=json.loads(path.read_text());body['snapshot']['context']['project_id']='foreign'
        self.put(path,body)
        with self.assertRaises(ValueError):self.bind()

    async def test_truncated_grade_coverage_rejects_even_with_rehashed_publication(self):
        self.pub['grade_exports'].pop();self.put(self.directory/'publication.prepared.json',self.pub);self.publish_verified()
        with self.assertRaises(ValueError):self.bind()

    async def test_input_replacement_during_binding_is_rejected(self):
        original=binding._Files.finish
        path=self.child/'preview-current.json';raw=path.read_bytes()
        def replace_then_finish(files):
            path.unlink();path.write_bytes(raw)
            return original(files)
        with patch.object(binding._Files,'finish',replace_then_finish):
            with self.assertRaises(ValueError):self.bind()

    async def test_child_receipt_cannot_keep_parent_item_ids_or_omit_grade_readback(self):
        original=copy.deepcopy(self.pub['receipt'])
        for case in ('items','grades'):
            receipt=copy.deepcopy(original)
            if case=='items':receipt['timeline_items'][0]['id']=binding._rows(self.states['parent'])[0]['timeline_item_id']
            else:receipt['source_color_variant']['grade_readback']=[]
            self.pub['receipt']=receipt;self.put(self.child/'resolve-receipt.json',receipt)
            self.put(self.directory/'publication.prepared.json',self.pub);self.publish_verified()
            with self.assertRaises(ValueError):self.bind()

    async def test_missing_native_capture_batch_rejects(self):
        path=Path(self.pub['capture']['frame_capture_receipt']).parent/'capture-1.json';path.unlink()
        with self.assertRaises(ValueError):self.bind()

    async def test_completed_grade_inputs_bind_original_backup_and_final_child_exports(self):
        result=self.bind();inputs=result['grade_inputs']
        self.assertFalse(result['current_live_verified'])
        self.assertEqual(inputs['timeline_ids'],self.roles)
        self.assertEqual(inputs['original_backup'],{'path':str(self.child/'BeforeTechnicalColor.drp'),
            'sha256':self.sha(self.child/'BeforeTechnicalColor.drp')})
        rows=binding._rows(self.states['child'])
        self.assertEqual(inputs['expected_items'],[r['timeline_item_id'] for r in rows])
        captured=[e for e in self.pub['grade_exports'] if e['role']=='child' and e['stage']=='captured']
        self.assertEqual(inputs['grade_exports'],[{'path':e['drx'],'sha256':self.sha(Path(e['drx'])),
            'timeline_item_id':row['timeline_item_id']} for e,row in zip(captured,rows)])
        for artifact in [inputs['original_backup'],*inputs['grade_exports']]:
            self.assertEqual(result['anchors'][artifact['path']],artifact['sha256'])

    async def test_ordinary_lineage_selection_and_grade_adapter_are_readonly(self):
        from scripts.resolve_color_lineage import bind_color_lineage
        from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
        before={str(p):self.sha(p) for p in self.root.rglob('*') if p.is_file()}
        with patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',side_effect=AssertionError('must not connect')):
            selected=bind_color_lineage(self.root,self.child,self.pub['plan'],self.digest,self.pub['receipt'])
            adapter=RecoveredGradeCheckpointBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        self.assertEqual(adapter.grade_inputs,selected['grade_inputs'])
        self.assertEqual(adapter.expected_context,self.states['child']['context'])
        self.assertEqual(adapter.baseline,self.states['child'])
        self.assertFalse(selected['visual_verified']);self.assertFalse(selected['write_authorized'])
        self.assertFalse((self.child/'source-color-recovery.json').exists())
        self.assertEqual(before,{str(p):self.sha(p) for p in self.root.rglob('*') if p.is_file()})

    async def test_lineage_selection_rejects_recovery_downgrade_and_unknown_kind(self):
        from scripts.resolve_color_lineage import bind_color_lineage
        for n in ('recovery-publication.json','source-color-recovery.json','recovery-publication-pending.json'):
            p=self.child/n;self.put(p,{})
            with self.assertRaises(ValueError):
                bind_color_lineage(self.root,self.child,self.pub['plan'],self.digest,self.pub['receipt'])
            p.unlink()
        for kind in (None,'ordinary','foreign'):
            receipt=copy.deepcopy(self.pub['receipt']);receipt['source_color_variant']['publication_kind']=kind
            with self.assertRaises(ValueError):
                bind_color_lineage(self.root,self.child,self.pub['plan'],self.digest,receipt)
        changed=copy.deepcopy(self.pub['receipt']);changed['working_timeline']['id']='foreign'
        with self.assertRaises(ValueError):
            bind_color_lineage(self.root,self.child,self.pub['plan'],self.digest,changed)

    async def test_boolean_grade_version_cannot_become_a_local_version_capability(self):
        original=binding._validate_outputs
        for value in (False,0.0):
            def validate_then_inject_boolean(files,child,publication,records,prepared,outputs,**options):
                original(files,child,publication,records,prepared,outputs,**options)
                rows=binding._rows(publication['role_states']['child'])
                self.assertGreaterEqual(len(rows),2)
                # The first cut stays a valid integer zero. Dict equality alone
                # would still consider the later bool/float version identical.
                publication['role_states']['child']['grades'][rows[1]['timeline_item_id']]['item']['versions']['current']['versionType']=value
            with self.subTest(value=value),patch.object(binding,'_validate_outputs',validate_then_inject_boolean):
                with self.assertRaisesRegex(ValueError,'common local grade version'):
                    self.bind()

    async def test_ordinary_adapter_cannot_inherit_recovery_environment_records(self):
        from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
        from scripts.resolve_pending_quarantine import PUBLICATION
        from scripts.resolve_capture_continuation import PENDING,INHERITED,SEAL
        adapter=RecoveredGradeCheckpointBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        adapter._bind_environment()
        for name in (PUBLICATION,PENDING,INHERITED,SEAL):
            p=self.child/name;self.put(p,{})
            try:
                with self.assertRaisesRegex(ValueError,'cannot inherit a recovery environment'):
                    adapter._bind_environment()
            finally:p.unlink()

    async def test_historical_pointer_digest_cannot_be_rewritten_as_current_evidence(self):
        name=str(self.child/'preview-current.json')
        self.pub['file_sha256'][name]='f'*64
        self.put(self.directory/'publication.prepared.json',self.pub)
        self.publish_verified()
        with self.assertRaisesRegex(ValueError,'historical pointer bytes'):
            self.bind()

    async def test_original_pointer_cannot_hide_a_later_incomplete_capture(self):
        journal=self.child/('native-official-capture-'+'9'*32);journal.mkdir()
        self.put(journal/'operation-0001.unknown.json',{})
        with self.assertRaisesRegex(ValueError,'rolled back or capture publication is incomplete'):
            self.bind()

    async def test_new_current_pointer_does_not_replace_historical_capture_lineage(self):
        from scripts.resolve_color_capture_binding import bind_current_color_capture
        old=copy.deepcopy(self.pub['capture']);current=copy.deepcopy(old)
        directory=self.child/('preview-'+'9'*32);directory.mkdir()
        current['frame_capture_receipt']=str(directory/'operation.json')
        self.put(directory/'operation.json',current);self.put(self.child/'preview-current.json',current)
        # This is a call-boundary test. The separate helper tests exercise a
        # complete synthetic ledger with the real closed-capture verifier.
        proof={'kind':'guarded_color_capture','picture_approved':False}
        with patch('scripts.resolve_color_capture_binding.bind_current_color_capture',return_value=proof) as check:
            result=self.bind()
        inherited=check.call_args.kwargs['parent_binding']
        self.assertEqual(inherited['publication_journal'],str(self.directory))
        self.assertEqual(inherited['job_id'],self.child.name)
        self.assertTrue(inherited['anchors'])
        args=check.call_args.args
        self.assertEqual(args[3],current);self.assertEqual(args[4],old)
        self.assertEqual(result['current_capture'],proof)
        self.assertEqual(result['historical_pointer_sha256'],self.pub['file_sha256'][str(self.child/'preview-current.json')])
        self.assertEqual(result['anchors'][str(self.child/'preview-current.json')],self.sha(self.child/'preview-current.json'))
        self.assertNotEqual(result['anchors'][str(self.child/'preview-current.json')],result['historical_pointer_sha256'])
        self.assertIn(old['frame_capture_receipt'],result['anchors'])
        self.assertFalse(result['visual_verified']);self.assertFalse(result['write_authorized'])
        with self.assertRaises(ValueError):self.bind()

    async def test_exact_music_lease_allows_independent_read_binding_without_new_write_authority(self):
        from scripts import resolve_internal_instance as leases
        from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
        producer=RecoveredGradeCheckpointBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        producer.directory=self.child/('native-official-recovered-music-'+'8'*32)
        producer.directory.mkdir(mode=0o700);producer.purpose='apply_recovered_music'
        producer.context=copy.deepcopy(producer.expected_context)
        manager=leases.host_instance(self.root)
        with manager as host,patch.object(leases,'_native_code_identity',return_value=('c'*64,'b'*64)):
            producer.lease=manager;producer._host_lease=host
            producer.binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'job_id':self.child.name,
                'plan_path':str(self.child/'assembly-plan.json'),'plan_sha256':self.digest,'purpose':producer.purpose,
                'client_code_sha256':'c'*64,'official_binary_sha256':'b'*64}
            self.put(producer.directory/'binding.json',producer.binding)
            session=self.root/'work'/leases.OFFICIAL_NATIVE_SESSION
            self.put(session,{'format':'montage-official-native-session-1','job_id':self.child.name,
                'plan_sha256':self.digest,'journal_directory':str(producer.directory),'owner_pid':os.getpid()})
            try:
                cap=leases._bind_native_session(producer)
                with self.assertRaises(ValueError):self.bind()
                result=binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
                consumer=RecoveredGradeCheckpointBackend(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
                self.assertEqual(consumer.grade_inputs,result['grade_inputs'])
                self.assertIsNone(consumer.lease)
                self.assertIsNone(getattr(consumer,'_native_lease',None))
                self.assertFalse(result['write_authorized']);self.assertFalse(result['visual_verified'])
                with patch('scripts.resolve_official_mcp.OfficialMCP.__aenter__',side_effect=AssertionError('no SDK')):
                    with self.assertRaisesRegex(ValueError,'内部会话仍在运行'):
                        await consumer.__aenter__()
                original=binding._Files.finish
                unknown=producer.directory/'operation-9999.unknown.json'
                def insert_unknown(files):
                    original(files);self.put(unknown,{})
                with patch.object(binding._Files,'finish',insert_unknown):
                    with self.assertRaisesRegex(ValueError,'active, blocked or unknown'):
                        binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
                unknown.unlink()
                leases._close_native_session(producer)
                with self.assertRaises(ValueError):
                    binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
            finally:
                leases._close_native_session(producer);session.unlink(missing_ok=True)

    async def test_common_review_binding_accepts_original_color_capture_without_recovery_records(self):
        from scripts.resolve_color_review_binding import bind_color_capture_for_review,check_color_capture_for_review
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        result=bind_color_capture_for_review(self.root,str(self.child/'assembly-plan.json'),self.digest)
        self.assertEqual(result['format'],'montage-color-review-capture-binding-1')
        self.assertEqual(result['capture_proof']['kind'],'original_color_capture')
        self.assertEqual(result['capture_proof']['frame_count'],len(self.pub['capture']['frames']))
        self.assertFalse(result['picture_approved'])
        self.assertFalse((self.child/'source-color-recovery.json').exists())
        check_color_capture_for_review(self.child,self.digest,result)
        adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        self.assertEqual(adapter.review_capture_binding,result)
        adapter._check_anchors()

    async def test_review_read_scope_checks_frozen_evidence_while_own_native_marker_is_active(self):
        from scripts.resolve_color_review_binding import check_color_capture_scope,bind_color_capture_for_review
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        from scripts.resolve_internal_instance import host_instance,ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        manager=host_instance(self.root)
        with manager as token:
            adapter._host_lease=token;adapter.lease=manager
            paths=[self.root/'work'/n for n in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)]
            for p in paths:self.put(p,{})
            try:
                check_color_capture_scope(adapter,adapter._capture_read_scope)
                with self.assertRaises(ValueError):
                    bind_color_capture_for_review(self.root,str(self.child/'assembly-plan.json'),self.digest)
                adapter._check_anchors()
            finally:
                for p in paths:p.unlink()
        with self.assertRaises(ValueError):check_color_capture_scope(adapter,adapter._capture_read_scope)

    async def test_review_read_scope_rejects_replaced_identical_bytes_and_metadata_splice(self):
        from scripts.resolve_color_review_binding import check_color_capture_scope
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        old=adapter.review_capture_binding['plan_sha256'];adapter.review_capture_binding['plan_sha256']='f'*64
        with self.assertRaisesRegex(ValueError,'metadata changed'):
            check_color_capture_scope(adapter,adapter._capture_read_scope)
        adapter.review_capture_binding['plan_sha256']=old
        p=Path(self.pub['capture']['frames'][0]['path']);raw=p.read_bytes();p.rename(p.with_name('retained-frame.png'));p.write_bytes(raw)
        with self.assertRaisesRegex(ValueError,'evidence changed'):
            check_color_capture_scope(adapter,adapter._capture_read_scope)

    async def test_review_read_scope_cannot_be_borrowed_by_child_task_or_another_backend(self):
        import asyncio
        from scripts.resolve_color_review_binding import check_color_capture_scope
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        another=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        with self.assertRaisesRegex(ValueError,'another owner'):
            check_color_capture_scope(another,adapter._capture_read_scope)
        async def child():check_color_capture_scope(adapter,adapter._capture_read_scope)
        with self.assertRaisesRegex(ValueError,'crossed its process, thread or async task'):
            await asyncio.create_task(child())
        check_color_capture_scope(adapter,adapter._capture_read_scope)

    async def test_review_scope_rejects_new_unknown_or_empty_directory_in_closed_journal(self):
        from scripts.resolve_color_review_binding import check_color_capture_scope
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        for kind in ('unknown','directory'):
            adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
            path=self.directory/('operation-9999.unknown.json' if kind=='unknown' else 'unbound-empty')
            if kind=='unknown':self.put(path,{})
            else:path.mkdir()
            try:
                with self.assertRaises(ValueError):check_color_capture_scope(adapter,adapter._capture_read_scope)
            finally:
                if kind=='unknown':path.unlink()
                else:path.rmdir()

    async def test_review_scope_final_sweep_detects_earlier_anchor_changed_during_last_hash(self):
        from scripts import resolve_color_review_binding as review
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        state=review._SCOPES[adapter._capture_read_scope];paths=list(state.anchors)
        first,last=Path(paths[0]),Path(paths[-1]);original=review._sha
        def mutate_late(path):
            sha=original(path)
            if Path(path)==last:first.write_bytes(first.read_bytes()+b' ')
            return sha
        with patch.object(review,'_sha',side_effect=mutate_late):
            with self.assertRaisesRegex(ValueError,'changed before scope check finished'):
                review.check_color_capture_scope(adapter,adapter._capture_read_scope)

    async def test_review_scope_allows_only_its_verified_new_clock_exports(self):
        from scripts import resolve_color_review_binding as review
        from scripts import resolve_internal_instance as leases
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        adapter=RecoveredReviewBackend(self.root,str(self.child/'assembly-plan.json'),self.digest)
        manager=leases.host_instance(self.root)
        with manager as token,patch.object(leases,'_native_code_identity',return_value=('c'*64,'b'*64)):
            adapter.lease=manager;adapter._host_lease=token;adapter.context=copy.deepcopy(adapter.expected_context)
            adapter.directory.mkdir(mode=0o700)
            adapter.binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'job_id':self.child.name,
                'plan_sha256':self.digest,'purpose':adapter.purpose,'client_code_sha256':'c'*64,'official_binary_sha256':'b'*64}
            self.put(adapter.directory/'binding.json',adapter.binding)
            session=self.root/'work'/leases.OFFICIAL_NATIVE_SESSION
            self.put(session,{'format':'montage-official-native-session-1','job_id':self.child.name,
                'plan_sha256':self.digest,'journal_directory':str(adapter.directory),'owner_pid':os.getpid()})
            try:
                leases._bind_native_session(adapter)
                clock=self.child/'live-source-clock-evidence';clock.mkdir(exist_ok=True)
                review.check_color_capture_scope(adapter,adapter._capture_read_scope)
                package=clock/('native-source-clock-'+'8'*32+'.fcpxml');package.mkdir();package.chmod(0o777)
                xml=package/'Info.fcpxml';xml.write_bytes(b'upstream verified XML fixture');xml.chmod(0o666)
                self.put(adapter.directory/'operation-0001.verified.json',{'tool':'timeline','action':'export',
                    'status':'verified','job_id':self.child.name,'plan_sha256':self.digest,
                    'expected_context':adapter.expected_context,'artifact':{'path':str(xml),'sha256':self.sha(xml),'format':'fcpxml'}})
                active=self.root/'work'/leases.ACTIVE_NATIVE_WRITE;self.put(active,{})
                review.check_color_capture_scope(adapter,adapter._capture_read_scope)
                unexpected=clock/'foreign-empty';unexpected.mkdir()
                with self.assertRaisesRegex(ValueError,'inventory changed'):
                    review.check_color_capture_scope(adapter,adapter._capture_read_scope)
                unexpected.rmdir();active.unlink()
            finally:
                leases._close_native_session(adapter);session.unlink(missing_ok=True)
                (self.root/'work'/leases.ACTIVE_NATIVE_WRITE).unlink(missing_ok=True)

    def held_color_reader(self,backend_type,purpose):
        from contextlib import contextmanager
        from scripts import resolve_internal_instance as leases
        @contextmanager
        def held():
            producer=backend_type(self.root,str(self.child/'assembly-plan.json'),self.digest)
            producer.directory=self.child/('native-official-test-reader-'+'8'*32)
            producer.directory.mkdir(mode=0o700);producer.purpose=purpose
            producer.context=copy.deepcopy(producer.expected_context)
            manager=leases.host_instance(self.root)
            with manager as host,patch.object(leases,'_native_code_identity',return_value=('c'*64,'b'*64)):
                producer.lease=manager;producer._host_lease=host
                producer.binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'job_id':self.child.name,
                    'plan_path':str(self.child/'assembly-plan.json'),'plan_sha256':self.digest,'purpose':purpose,
                    'client_code_sha256':'c'*64,'official_binary_sha256':'b'*64}
                self.put(producer.directory/'binding.json',producer.binding)
                session=self.root/'work'/leases.OFFICIAL_NATIVE_SESSION
                self.put(session,{'format':'montage-official-native-session-1','job_id':self.child.name,
                    'plan_sha256':self.digest,'journal_directory':str(producer.directory),'owner_pid':os.getpid()})
                try:
                    leases._bind_native_session(producer)
                    yield producer
                finally:
                    leases._close_native_session(producer);session.unlink(missing_ok=True)
            # Multiple purpose cases in a single test use fresh journals.
            import shutil
            shutil.rmtree(producer.directory)
        return held()

    async def test_public_capture_reader_and_state_require_complete_original_color_evidence(self):
        from scripts.openmontage_preview import load_picture_capture,preview_state
        receipt=json.loads((self.child/'resolve-receipt.json').read_text())
        capture,current=load_picture_capture(self.child,self.digest)
        self.assertEqual(capture['frames'],self.pub['capture']['frames'])
        state=preview_state(self.child,receipt,self.digest)
        self.assertEqual(state['picture_check_status'],'pending')
        self.assertEqual(state['picture_frames'],capture['frames'])
        image=Path(capture['frames'][0]['path']);image.write_bytes(b'changed')
        with self.assertRaises(ValueError):load_picture_capture(self.child,self.digest)
        state=preview_state(self.child,receipt,self.digest)
        self.assertEqual(state['preview_status'],'capture_requires_inspection')
        self.assertEqual(state['picture_frames'],[])

    async def test_public_readers_borrow_exact_review_and_capture_purposes_and_reject_foreign_tasks(self):
        import asyncio
        from scripts.openmontage_preview import load_picture_capture,preview_state
        from scripts.resolve_color_lineage import color_guard_read_lease
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend,RecoveredCaptureBackend
        for cls,purpose,method in ((RecoveredReviewBackend,'prepare_recovered_picture_review','before_review_publish'),
                                   (RecoveredCaptureBackend,'capture_picture','before_capture_publish')):
            with self.held_color_reader(cls,purpose) as owner:
                cap=color_guard_read_lease(getattr(owner,method),purpose)
                self.assertIs(cap,owner._native_lease)
                with self.assertRaises(ValueError):load_picture_capture(self.child,self.digest)
                capture,_=load_picture_capture(self.child,self.digest,_color_lease=cap)
                state=preview_state(self.child,owner.receipt,self.digest,_color_lease=cap)
                self.assertEqual(state['picture_frames'],capture['frames'])
                async def foreign():
                    with self.assertRaises(ValueError):load_picture_capture(self.child,self.digest,_color_lease=cap)
                await asyncio.create_task(foreign())
                from scripts import resolve_internal_instance as leases
                active=self.root/'work'/leases.ACTIVE_NATIVE_WRITE;self.put(active,{})
                try:
                    with self.assertRaises(ValueError):load_picture_capture(self.child,self.digest,_color_lease=cap)
                finally:active.unlink()

    async def test_reader_rejects_wrong_purpose_revoked_token_and_recovery_branch_token_bypass(self):
        from scripts.openmontage_preview import load_picture_capture
        from scripts.resolve_color_review_binding import check_color_capture_for_review
        from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
        from scripts import resolve_internal_instance as leases
        with self.held_color_reader(RecoveredGradeCheckpointBackend,'unrelated_purpose') as owner:
            with self.assertRaisesRegex(ValueError,'purpose cannot borrow'):
                load_picture_capture(self.child,self.digest,_color_lease=owner._native_lease)
            cap=owner._native_lease;leases._close_native_session(owner)
            with self.assertRaises(ValueError):load_picture_capture(self.child,self.digest,_color_lease=cap)
        with patch('scripts.resolve_recovered_timeline_backend.check_recovered_capture_for_review') as old:
            with self.assertRaises(ValueError):
                check_color_capture_for_review(self.child,self.digest,
                    {'format':'montage-recovered-review-capture-binding-1','picture_approved':False},_lease=object())
            old.assert_not_called()

    async def test_capture_binder_rechecks_lease_after_its_last_expensive_frame_hash(self):
        from scripts.resolve_color_review_binding import bind_color_capture_for_review
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        from scripts import resolve_internal_instance as leases
        import scripts.resolve_color_review_binding as review
        with self.held_color_reader(RecoveredReviewBackend,'prepare_recovered_picture_review') as owner:
            sha=review._sha;last=self.pub['capture']['frames'][-1]['path'];cap=owner._native_lease
            def revoke(path):
                result=sha(path)
                if str(path)==last:leases._close_native_session(owner)
                return result
            with patch.object(review,'_sha',side_effect=revoke):
                with self.assertRaises(ValueError):
                    bind_color_capture_for_review(self.root,owner.plan_path,self.digest,_lease=cap)

    async def test_public_guard_wrappers_forward_only_their_real_bound_producer_capability(self):
        from unittest.mock import AsyncMock
        from scripts import openmontage_preview as preview
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend,RecoveredCaptureBackend
        for cls,purpose,method in ((RecoveredReviewBackend,'prepare_recovered_picture_review','before_review_publish'),
                                   (RecoveredCaptureBackend,'capture_picture','before_capture_publish')):
            with self.held_color_reader(cls,purpose) as owner:
                if cls is RecoveredReviewBackend:
                    capture,_=preview.load_picture_capture(self.child,self.digest,_color_lease=owner._native_lease)
                    reviews=[{'path':f['path'],'observation':'synthetic fixture only','orientation_correct':True,
                        'mirror_checked':True,'framing_acceptable':True,'color_acceptable':True} for f in capture['frames']]
                    with patch.object(preview,'_commit_picture_review_with_inputs',new_callable=AsyncMock,return_value={}) as commit:
                        await preview.commit_picture_review_with_call(AsyncMock(),self.root,str(owner.plan_path),self.digest,
                            reviews,before_publish=owner.before_review_publish)
                        self.assertIs(commit.call_args.kwargs['_color_lease'],owner._native_lease)
                else:
                    with patch.object(preview,'_run_preview_with_context',new_callable=AsyncMock,return_value={}) as capture_call:
                        await preview.run_preview_with_call(AsyncMock(),self.root,str(owner.plan_path),self.digest,
                            before_publish=owner.before_capture_publish)
                        self.assertIs(capture_call.call_args.kwargs['_color_lease'],owner._native_lease)

    async def test_new_valid_capture_invalidates_old_review_without_removing_evidence(self):
        from scripts.openmontage_preview import checked_picture,preview_state
        receipt=json.loads((self.child/'resolve-receipt.json').read_text())
        path=self.child/('picture-check-'+'9'*32+'.json')
        self.put(path,{'official_review':{'format':'montage-recovered-picture-review-1',
            'journal_directory':str(self.child/('native-official-recovered-review-'+'6'*32)),
            'capture_receipt_sha256':'0'*64}})
        self.put(self.child/'picture-check-current.json',{'plan_sha256':self.digest,'receipt_path':str(path)})
        old=path.read_bytes()
        self.assertIsNone(checked_picture(self.child,receipt))
        state=preview_state(self.child,receipt,self.digest)
        self.assertEqual(state['picture_check_status'],'pending')
        self.assertEqual(state['picture_frames'],self.pub['capture']['frames'])
        self.assertEqual(path.read_bytes(),old)
        # A corrupt current capture is not treated as a legitimate replacement.
        Path(self.pub['capture']['frames'][0]['path']).write_bytes(b'changed')
        with self.assertRaises(ValueError):checked_picture(self.child,receipt)

    async def test_dispatch_uses_real_closed_lineage_before_any_adapter_and_rejects_malformed_variants(self):
        from unittest.mock import AsyncMock
        from scripts.resolve_production_backend import execute_official_business
        params={'plan_path':str(self.child/'assembly-plan.json'),'plan_sha256':self.digest}
        path=self.child/'resolve-receipt.json';receipt=json.loads(path.read_text())
        for action,name in (('inspect_live','inspect_recovered_timeline'),('capture_picture','capture_recovered_timeline'),
                            ('commit_picture_review','commit_recovered_picture')):
            args={**params,**({'reviews':[],'ai_report_path':None} if action=='commit_picture_review' else {})}
            with patch('scripts.resolve_recovered_timeline_backend.'+name,new_callable=AsyncMock,return_value={'route':action}) as route:
                self.assertEqual(await execute_official_business(self.root,action,args),{'route':action})
                route.assert_awaited_once();route.reset_mock()
                for malformed in (None,{},[],{'publication_kind':'other'}):
                    self.put(path,{**receipt,'source_color_variant':malformed})
                    with self.assertRaises((ValueError,TypeError,KeyError)):
                        await execute_official_business(self.root,action,args)
                    route.assert_not_called()
                self.put(path,receipt)

    async def test_ai_report_evidence_reloads_under_the_exact_review_lease(self):
        from scripts import openmontage_picture_ai as ai
        from scripts.resolve_recovered_timeline_backend import RecoveredReviewBackend
        from scripts.openmontage_preview import load_picture_capture
        with self.held_color_reader(RecoveredReviewBackend,'prepare_recovered_picture_review') as owner:
            cap=owner._native_lease
            _,pointer=load_picture_capture(self.child,self.digest,_color_lease=cap)
            _,evidence=ai.snapshot(self.root,str(owner.plan_path),self.digest,pointer['frame_capture_receipt'],_color_lease=cap)
            report_dir=self.child/('picture-ai-'+'7'*32);report_dir.mkdir()
            path=report_dir/'operation.json'
            self.put(path,{'job_id':self.child.name,'plan_sha256':self.digest,'model_id':ai.MODEL,
                'frame_capture_receipt':pointer['frame_capture_receipt'],'evidence':evidence})
            report,read=ai.read_report(self.root,str(owner.plan_path),self.digest,str(path),_color_lease=cap)
            self.assertEqual(read,evidence)
            with self.assertRaises(ValueError):ai.read_report(self.root,str(owner.plan_path),self.digest,str(path))
            self.put(self.child/'picture-ai-current.json',{'plan_sha256':self.digest,'receipt_path':str(path)})
            with patch.object(ai,'read_report',return_value=(report,evidence)) as read_report:
                with self.assertRaises(KeyError): # deliberately incomplete AI results never approve
                    ai.accepted_ai_reviews(self.root,str(owner.plan_path),self.digest,str(path),_color_lease=cap)
                self.assertIs(read_report.call_args.kwargs['_color_lease'],cap)

    async def test_ordinary_music_and_delivery_routes_validate_lineage_before_native_adapter(self):
        from unittest.mock import AsyncMock
        from scripts.resolve_production_backend import execute_official_business
        params={'plan_path':str(self.child/'assembly-plan.json'),'plan_sha256':self.digest}
        receipt_path=self.child/'resolve-receipt.json';original=json.loads(receipt_path.read_text())
        with patch('scripts.resolve_music_backend.apply_recovered_music',new_callable=AsyncMock,return_value={'music':True}) as music, \
             patch('scripts.resolve_recovered_delivery_backend.prepare_recovered_music_delivery',new_callable=AsyncMock,
                return_value={'native_session_retired':True,'final_film':False,'readiness':{'native_journal':'/journal'}}) as prepare, \
             patch('scripts.resolve_recovered_delivery_backend.publish_recovered_delivery',return_value={'final_film':False}) as publish:
            self.assertEqual(await execute_official_business(self.root,'apply_music',
                {**params,'music_receipt_path':str(self.child/'music/operation.json')}),{'music':True})
            self.assertEqual(await execute_official_business(self.root,'render_final',{**params,'audio_mode':'prepared_music'}),{'final_film':False})
            music.reset_mock();prepare.reset_mock();publish.reset_mock()
            with self.assertRaises(ValueError):
                await execute_official_business(self.root,'render_final',{**params,'audio_mode':'picture_only'})
            for variant in (None,{},[],{'publication_kind':'other'}):
                self.put(receipt_path,{**original,'source_color_variant':variant})
                for action,extra in (('apply_music',{'music_receipt_path':str(self.child/'music/operation.json')}),
                                     ('render_final',{'audio_mode':'prepared_music'})):
                    with self.assertRaises((ValueError,KeyError,TypeError)):
                        await execute_official_business(self.root,action,{**params,**extra})
            music.assert_not_awaited();prepare.assert_not_awaited();publish.assert_not_called()
            self.put(receipt_path,original)

    async def test_owned_delivery_read_uses_real_lease_and_rejects_foreign_task_thread_and_revocation(self):
        import asyncio
        from scripts.resolve_recovered_delivery_backend import _owned_delivery_read,verify_delivery_grade_evidence
        from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
        from scripts.resolve_music_backend import validate_published_recovered_music
        from scripts import resolve_internal_instance as leases
        called=[]
        @_owned_delivery_read
        def pure(workspace,plan,digest,*,_lease=None):
            called.append(True)
            return RecoveredGradeCheckpointBackend(workspace,plan,digest,_lease=_lease).color_binding
        with self.held_color_reader(RecoveredGradeCheckpointBackend,'deliver_recovered_music') as owner:
            cap=owner._native_lease
            result=pure(self.root,owner.plan_path,self.digest,_lease=cap)
            self.assertFalse(result['write_authorized'])
            with self.assertRaises(ValueError):pure(self.root,owner.plan_path,self.digest)
            with self.assertRaises(ValueError):
                await asyncio.to_thread(pure,self.root,owner.plan_path,self.digest,_lease=cap)
            async def foreign():
                with self.assertRaises(ValueError):pure(self.root,owner.plan_path,self.digest,_lease=cap)
            await asyncio.create_task(foreign())
            with self.assertRaisesRegex(ValueError,'no recovered native proof'):
                validate_published_recovered_music(self.root,self.child,self.digest,{'official_music':{}},_lease=cap)
            with self.assertRaisesRegex(ValueError,'outside the recovered task'):
                verify_delivery_grade_evidence(self.root,owner.plan_path,self.digest,None,owner.directory,_lease=cap)
            @_owned_delivery_read
            def revoke(workspace,plan,digest,*,_lease=None):
                leases._close_native_session(owner)
                return 'must not escape'
            with self.assertRaises(ValueError):revoke(self.root,owner.plan_path,self.digest,_lease=cap)
            with self.assertRaises(ValueError):pure(self.root,owner.plan_path,self.digest,_lease=cap)

    async def test_music_read_capability_cannot_be_used_as_delivery_authority(self):
        from scripts.resolve_recovered_delivery_backend import _owned_delivery_read
        from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
        @_owned_delivery_read
        def pure(workspace,plan,digest,*,_lease=None):raise AssertionError('wrong purpose reached body')
        with self.held_color_reader(RecoveredGradeCheckpointBackend,'apply_recovered_music') as owner:
            with self.assertRaisesRegex(ValueError,'exact delivery purpose'):
                pure(self.root,owner.plan_path,self.digest,_lease=owner._native_lease)

    def retained_music_fixture(self):
        from tests.test_resolve_music_reconciliation import UnknownMusicPrefixTests
        from scripts.resolve_internal_transport import client_code_sha256
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        from scripts.resolve_production_actions import compile_production_action
        f=UnknownMusicPrefixTests('test_exact_prefix_is_diagnostic_only_and_does_not_change_original_bytes')
        f.setUp()
        try:
            f.make_normal()
            pieces={suffix:json.loads((f.journal/f'operation-0006.{suffix}.json').read_text())
                for suffix in ('prepared','dispatched','observed','unknown')}
            original_binding=copy.deepcopy(f.binding)
        finally:f.doCleanups()
        journal=self.child/('native-official-recovered-music-'+'7'*32);journal.mkdir(mode=0o700)
        context=self.states['child']['context']
        header={**original_binding,'job_id':self.child.name,'plan_path':str(self.child/'assembly-plan.json'),
            'plan_sha256':self.digest,'client_code_sha256':client_code_sha256()}
        self.put(journal/'binding.json',header)
        for suffix in ('prepared','dispatched'):
            row=pieces[suffix];row.update(header,expected_context=context)
            row['preflight']['context']=copy.deepcopy(context)
            _,_,row['template_sha256']=compile_production_action('timeline','music_append_soundtrack',row['params'],
                context,preflight=row['preflight'])
        pieces['observed']['snapshot']['context']=copy.deepcopy(context)
        for suffix,row in pieces.items():self.put(journal/f'operation-0006.{suffix}.json',row)
        self.put(self.child/'music-native-attempt.json',{'format':'montage-official-music-attempt-1',
            'job_id':self.child.name,'plan_sha256':self.digest,'journal_directory':str(journal),
            'output_directory':str(self.child/('music-apply-'+'7'*32)), 'input_binding_sha256':'a'*64,
            'automatic_retry_allowed':False,'audio_review':'audio_not_reviewed','final_film':False})
        active=self.root/'work'/ACTIVE_NATIVE_WRITE;session=self.root/'work'/OFFICIAL_NATIVE_SESSION
        self.put(active,{'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':self.child.name,
            'plan_sha256':self.digest,'operation_id':'operation-0006','journal_directory':str(journal),'expected_context':context})
        self.put(session,{'format':'montage-official-native-session-1','job_id':self.child.name,
            'plan_sha256':self.digest,'journal_directory':str(journal),'owner_pid':os.getpid()})
        self.put(journal/'unknown-client-close.json',{'format':'montage-official-unknown-client-close-1',
            'job_id':self.child.name,'plan_sha256':self.digest,'journal_directory':str(journal),
            'operation_outcome':'unknown','automatic_retry_allowed':False,'active_authority_sha256':self.sha(active),
            'session_authority_sha256':self.sha(session),'client':{'client_close_completed':True,'parent_exit_observed':True}})
        return journal,active,session

    async def test_retained_music_file_capability_reads_real_color_basis_without_native_write_authority(self):
        import asyncio,pickle
        from scripts.resolve_color_file_read import retained_music_read
        from scripts.resolve_internal_instance import _validate_native_lease
        journal,active,session=self.retained_music_fixture()
        before={str(p):p.read_bytes() for p in (active,session,journal/'operation-0006.unknown.json')}
        with self.assertRaises(ValueError):self.bind()
        with retained_music_read(self.root,self.child,self.digest) as cap:
            result=binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
            self.assertFalse(result['write_authorized']);self.assertFalse(result['visual_verified'])
            with self.assertRaises(ValueError):_validate_native_lease(cap,self.root,self.child.name,self.digest)
            with self.assertRaises(TypeError):pickle.dumps(cap)
            async def foreign():
                with self.assertRaises(ValueError):
                    binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
            await asyncio.create_task(foreign())
        with self.assertRaises(ValueError):
            binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
        for p,raw in before.items():self.assertEqual(Path(p).read_bytes(),raw)

    async def test_retained_capability_rejects_identical_authority_replacement_and_missing_ack(self):
        from scripts.resolve_color_file_read import retained_music_read,validate_file_read
        journal,active,session=self.retained_music_fixture()
        with self.assertRaisesRegex(ValueError,'changed'):
            with retained_music_read(self.root,self.child,self.digest) as cap:
                raw=active.read_bytes();replacement=active.with_suffix('.replacement');replacement.write_bytes(raw)
                replacement.chmod(0o600);replacement.replace(active)
                validate_file_read(cap,self.root,self.child.name,self.digest)
        observed=journal/'operation-0006.observed.json';row=json.loads(observed.read_text());row['value']['success']=False
        self.put(observed,row)
        with self.assertRaises(ValueError):
            with retained_music_read(self.root,self.child,self.digest):raise AssertionError('missing ACK borrowed evidence')

    async def test_navigation_scope_binds_ordinary_color_under_exact_host_session(self):
        from scripts.resolve_color_file_read import navigation_basis_read,validate_file_read
        from scripts.resolve_internal_instance import host_instance,OFFICIAL_NATIVE_SESSION
        from scripts.resolve_navigation_binding import prepare_navigation_binding
        from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
        journal=self.child/('native-official-navigation-'+'6'*32);journal.mkdir(mode=0o700)
        with host_instance(self.root) as host:
            with patch('scripts.resolve_official_mcp.OFFICIAL_BINARY',self.root/'unused'):
                # The navigation binder hashes its own imported binary below;
                # pin a local test executable instead of invoking the SDK.
                binary=self.root/'sdk-binary';binary.write_bytes(b'fixture')
                with patch('scripts.resolve_navigation_binding.OFFICIAL_BINARY',binary):
                    nav,proof=prepare_navigation_binding(self.root,self.child/'assembly-plan.json',self.digest,journal)
            self.assertIsInstance(proof,RecoveredTimelineBackend)
            self.put(journal/'binding.json',nav)
            with navigation_basis_read(self.root,self.child,self.digest,journal,proof,host) as cap:
                session=self.root/'work'/OFFICIAL_NATIVE_SESSION
                self.put(session,{'format':'montage-official-native-session-1','job_id':self.child.name,
                    'plan_sha256':self.digest,'journal_directory':str(journal),'owner_pid':os.getpid()})
                try:
                    validate_file_read(cap,self.root,self.child.name,self.digest)
                    with self.assertRaises(ValueError):self.bind()
                    result=binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
                    self.assertFalse(result['write_authorized'])
                    raw=session.read_bytes();other=session.with_suffix('.other');other.write_bytes(raw);other.chmod(0o600);other.replace(session)
                    with self.assertRaises(ValueError):validate_file_read(cap,self.root,self.child.name,self.digest)
                finally:session.unlink(missing_ok=True)

    async def test_retained_archive_may_coexist_only_with_exact_intent_pinned_original_pair(self):
        import shutil
        from scripts.resolve_color_file_read import retained_music_read,validate_file_read
        from scripts.resolve_pending_quarantine import _file_stamp
        journal,active,session=self.retained_music_fixture()
        publication=self.child/('native-official-music-reconciliation-'+'5'*32);publication.mkdir(mode=0o700)
        archive=publication/'authority';archive.mkdir(mode=0o700)
        for name,path in (('original-active-authority.json',active),('original-session-authority.json',session)):
            shutil.copy2(path,archive/name)
        self.put(self.child/'music-reconciliation-intent.json',{'job_id':self.child.name,'plan_sha256':self.digest,
            'journal_directory':str(publication),'original_claim_sha256':self.sha(self.child/'music-native-attempt.json'),
            'authority_sha256':{'active':self.sha(active),'session':self.sha(session)},
            'authority_stamps':{'active':list(_file_stamp(active)),'session':list(_file_stamp(session))}})
        with retained_music_read(self.root,self.child,self.digest,archive) as cap:
            validate_file_read(cap,self.root,self.child.name,self.digest)
            result=binding.bind_completed_color_child(self.root,str(self.child/'assembly-plan.json'),self.digest,_lease=cap)
            self.assertFalse(result['write_authorized'])
        raw=session.read_bytes();replica=session.with_suffix('.new');replica.write_bytes(raw);replica.chmod(0o600);replica.replace(session)
        with self.assertRaisesRegex(ValueError,'not the retained original'):
            with retained_music_read(self.root,self.child,self.digest,archive):raise AssertionError('foreign pair accepted')

    async def test_file_scope_final_sweep_rejects_late_unknown_in_closed_journal(self):
        from scripts import resolve_color_file_read as read
        journal,active,session=self.retained_music_fixture()
        with self.assertRaises(ValueError):
            with read.retained_music_read(self.root,self.child,self.digest) as cap:
                stamp=read._stamp;target=active.lstat().st_ino;seen=0
                def late(info):
                    nonlocal seen
                    result=stamp(info)
                    if info.st_ino==target:
                        seen+=1
                        if seen==3:self.put(journal/'operation-9999.unknown.json',{})
                    return result
                with patch.object(read,'_stamp',side_effect=late):read.validate_file_read(cap,self.root,self.child.name,self.digest)

    async def test_pending_normal_music_is_listed_for_recovery_without_inheriting_picture_or_export_approval(self):
        from scripts.macos_app_bridge import _list_openmontage_jobs
        journal,active,session=self.retained_music_fixture()
        result=_list_openmontage_jobs({'workspace_root':str(self.root)},self.root)
        job=next(row for row in result['jobs'] if row['job_id']==self.child.name)
        self.assertEqual(job['music_reconciliation_state'],'blocked') # incomplete synthetic prefix
        self.assertEqual(job['picture_check_status'],'pending')
        self.assertFalse(job['official_color_delivery'])
        with patch('scripts.resolve_music_reconciliation.verify_unknown_music_prefix',return_value={'fixture':'strict-prefix seam'}), \
             patch('scripts.resolve_color_lineage.bind_color_lineage',side_effect=AssertionError('unscoped ordinary readback')):
            result=_list_openmontage_jobs({'workspace_root':str(self.root)},self.root)
        job=next(row for row in result['jobs'] if row['job_id']==self.child.name)
        self.assertEqual(job['music_reconciliation_state'],'required')
        self.assertFalse(job['official_color_delivery']);self.assertEqual(job['picture_frames'],[])
        self.assertTrue(active.exists());self.assertTrue(session.exists())
