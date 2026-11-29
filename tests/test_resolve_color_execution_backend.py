import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch
import zipfile

from scripts import resolve_color_execution_backend as execution
from scripts.resolve_production_actions import ACTION,compile_production_action,ProductionActionError
from scripts.resolve_task_backend import OFFICIAL
from scripts import resolve_internal_transport as transport
from tests import test_resolve_color_preparation_backend as preparation_fixture


class ColorExecutionContextTests(unittest.IsolatedAsyncioTestCase):
    fixture_name=preparation_fixture.PreparationTests.fixture_name
    attach=preparation_fixture.PreparationTests.attach

    def setUp(self):
        preparation_fixture.PreparationTests.setUp(self)
        self.snapshot['view']={'page':'edit','timecode':'01:00:02:00'}
        self.snapshot['gallery']={'available':True,'albums':[{'index':0,'name':'Fixture album','still_count':0,'labels':[]}],'current_album_name':'Fixture album'}
        required={**self.backend.anchors,**self.backend.inputs}
        template=self.root/'technical-source-color-fixture.drx';template.write_bytes(b'not a production DRX; technical checksum fixture only')
        self.prepared={'job_id':self.job.name,'plan_sha256':self.digest,'inspection_receipt_path':str(self.inspection),
            'grade_applied':False,'visual_verified':False,'cuts':[{'cut_index':i+1,'recipe':{
                'profile':'fixture','path':str(template),'sha256':self.sha(template)}} for i in range(len(self.backend.plan['shots']))]}
        self.prepared_path=self.job/'source-color-preparation-fixture.json';self.prepared_path.write_text(json.dumps(self.prepared))
        self.prepared_sha=self.sha(self.prepared_path)
        pointer=self.job/'source-color-preparation-current.json';pointer.write_text(json.dumps({'receipt_path':str(self.prepared_path),'receipt_sha256':self.prepared_sha}))
        self.preparation_journal=self.job/('native-official-color-preparation-'+'f'*32);self.preparation_journal.mkdir()
        binding={'format':'montage-official-timeline-1','backend':OFFICIAL,'purpose':'prepare_source_color',
            'job_id':self.job.name,'plan_sha256':self.digest}
        records={'binding.json':binding,'retired-authority.json':{'journal_directory':str(self.preparation_journal),'job_id':self.job.name,'plan_sha256':self.digest}}
        artifacts=[]
        for i in (1,2):
            name=f'operation-{i:04d}';xml=self.job/'live-source-clock-evidence'/('native-source-clock-'+str(i)*32+'.fcpxml');xml.parent.mkdir(exist_ok=True);xml.write_bytes(b'<fixture-clock/>')
            artifact={'path':str(xml),'sha256':self.sha(xml),'format':'fcpxml'};artifacts.append(artifact)
            prepared={**binding,'operation_id':name,'tool':'timeline','action':'export','params':{'path':str(xml),'format':'fcpxml'},'expected_context':self.backend.expected_context}
            observed={'value':{'success':True},'snapshot':self.snapshot}
            records.update({f'{name}.prepared.json':prepared,f'{name}.dispatched.json':prepared,
                f'{name}.observed.json':observed,f'{name}.verified.json':{**prepared,'status':'verified',**observed,'readback':self.snapshot,'artifact':artifact},
                f'{name}.authority.json':{'job_id':self.job.name,'plan_sha256':self.digest,'operation_id':name}})
        records['business-result.json']={'status':'source_color_preparation_verified','plan_sha256':self.digest,'native_operations':2,
            'preparation_receipt':{'path':str(self.prepared_path),'sha256':self.prepared_sha},'pointer_sha256':self.sha(pointer),
            'grade_applied':False,'visual_verified':False,'input_anchors':required,'artifacts':artifacts}
        for name,value in records.items():(self.preparation_journal/name).write_text(json.dumps(value))
        self.loader=patch('scripts.openmontage_source_color_execution.load_prepared',return_value=(copy.deepcopy(self.prepared),self.prepared_sha));self.loader.start();self.addCleanup(self.loader.stop)
        self.backend=self.new_backend();self.backend.metadata=copy.deepcopy(self.snapshot)
        self.backend.context=copy.deepcopy(self.backend.expected_context);self.backend.original_view=copy.deepcopy(self.snapshot['view'])
        self.backend.role_states={'parent':copy.deepcopy(self.snapshot)}

    @staticmethod
    def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()

    def new_backend(self):return execution.OfficialColorExecutionBackend(self.root,self.plan_path,self.digest,str(self.prepared_path))

    def source_state(self):
        after=copy.deepcopy(self.snapshot);after['context']['timeline_id']=self.backend.source_id
        after['structure']=copy.deepcopy(self.backend.source_baseline);after['view']['timecode']='01:00:00:00'
        source=after['structure']['tracks']['video']['tracks'][0]['items'][0]
        parent=self.snapshot['structure']['tracks']['video']['tracks'][0]['items'][0]
        after['inspection']['geometry']={source['timeline_item_id']:copy.deepcopy(self.snapshot['inspection']['geometry'][parent['timeline_item_id']])}
        report=copy.deepcopy(self.snapshot['grades'][parent['timeline_item_id']]);report['item'].update(id=source['timeline_item_id'],name=source['name'])
        after['grades']={source['timeline_item_id']:report}
        return after

    def selection(self,after):
        row=next(r for r in self.snapshot['timelines'] if r['id']==after['context']['timeline_id'])
        params={'index':row['index'],'timeline_id':row['id']}
        value={'success':True,'timeline_id':row['id'],'timecode':after['view']['timecode']}
        return params,value

    def test_preparation_requires_current_closed_complete_lineage(self):
        self.assertGreater(len(self.backend.inputs),len(self.backend.anchors))
        path=self.preparation_journal/'business-result.json';value=json.loads(path.read_text());value['input_anchors'].pop(next(iter(value['input_anchors'])));path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'input lineage'):self.new_backend()

    def test_unknown_preparation_or_failed_native_export_cannot_authorize_context(self):
        unknown=self.preparation_journal/'operation-0002.unknown.json';unknown.write_text('{}')
        with self.assertRaisesRegex(ValueError,'closed metadata-only'):self.new_backend()
        unknown.unlink();path=self.preparation_journal/'operation-0001.verified.json';v=json.loads(path.read_text());v['value']['success']=False;path.write_text(json.dumps(v))
        with self.assertRaisesRegex(ValueError,'native readbacks'):self.new_backend()

    def test_preparation_accepts_native_fcpxml_bundle_and_rejects_unrelated_member(self):
        verified=self.preparation_journal/'operation-0001.verified.json';value=json.loads(verified.read_text());path=Path(value['params']['path'])
        content=path.read_bytes();path.unlink();path.mkdir();(path/'Info.fcpxml').write_bytes(content)
        value['artifact']['path']=str(path/'Info.fcpxml');verified.write_text(json.dumps(value))
        result=self.preparation_journal/'business-result.json';outcome=json.loads(result.read_text());outcome['artifacts'][0]=value['artifact'];result.write_text(json.dumps(outcome))
        self.new_backend()
        value['artifact']['path']=str(path/'foreign.fcpxml');verified.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'native readbacks'):self.new_backend()

    def test_first_source_selection_uses_one_item_baseline_not_nine_item_parent(self):
        after=self.source_state();params,value=self.selection(after)
        self.assertEqual(len(after['grades']),1);self.assertEqual(len(self.snapshot['grades']),9)
        self.backend._verify('timeline','select_owned_timeline',params,value,self.snapshot,after)
        after['structure']=copy.deepcopy(self.snapshot['structure'])
        with self.assertRaisesRegex(ValueError,'source baseline'):self.backend._verify('timeline','select_owned_timeline',params,value,self.snapshot,after)

    def test_selection_rejects_wrong_project_gallery_and_media_properties(self):
        for kind in ('project','gallery','media'):
            after=self.source_state();params,value=self.selection(after)
            if kind=='project':after['context']['project_id']='foreign'
            elif kind=='gallery':after['gallery']['current_album_name']='foreign'
            else:next(iter(after['source_color']['media_properties'].values()))['Input Gamma']='changed'
            with self.assertRaises(ValueError):self.backend._verify('timeline','select_owned_timeline',params,value,self.snapshot,after)

    def test_source_navigation_checks_identity_and_state_without_requiring_playhead_equality(self):
        after=self.source_state();params,value=self.selection(after)
        value['timecode']='01:00:09:30'
        after['view']['timecode']='01:00:09:29'
        self.backend._verify('timeline','select_owned_color_source',params,value,self.snapshot,after)
        with self.assertRaises(ValueError):
            self.backend._verify('timeline','select_owned_timeline',params,value,self.snapshot,after)
        after['gallery']['current_album_name']='foreign'
        with self.assertRaises(ValueError):
            self.backend._verify('timeline','select_owned_color_source',params,value,self.snapshot,after)

    async def test_source_snapshot_accepts_only_the_final_frame_after_a_delayed_color_clamp(self):
        from scripts.resolve_capture_backend import frame_timecode

        source = self.source_state()
        end = source['structure']['end_frame']
        fps = source['inspection']['timeline_frame_rate']
        source['view'] = {'page':'color','timecode':frame_timecode(end,fps)}
        settled = {**source,'view':{'page':'color','timecode':frame_timecode(end-1,fps)}}
        with patch.object(execution.OfficialGalleryBackend,'_snapshot',new_callable=AsyncMock) as read:
            read.side_effect = [source, source, settled]
            self.assertEqual(await self.backend._snapshot(expected=source['context']), settled)
            self.assertEqual(read.await_count,3)
            drift = {**settled,'view':{'page':'color','timecode':frame_timecode(end-2,fps)}}
            read.side_effect = [source, drift]
            with self.assertRaisesRegex(ValueError,'beyond its exclusive-end'):
                await self.backend._snapshot(expected=source['context'])
            read.side_effect = [source, {**settled,'gallery':{}}]
            with self.assertRaisesRegex(ValueError,'beyond its exclusive-end'):
                await self.backend._snapshot(expected=source['context'])

    def test_parent_return_requires_independent_grade_and_layout_state(self):
        before=self.source_state();after=copy.deepcopy(self.snapshot);params,value=self.selection(after)
        self.backend._verify('timeline','select_owned_timeline',params,value,before,after)
        next(iter(after['grades'].values()))['item']['versions']['current']['versionName']='unexpected'
        with self.assertRaisesRegex(ValueError,'independent saved state'):self.backend._verify('timeline','select_owned_timeline',params,value,before,after)

    def test_selection_rejects_changed_index_same_role_and_unregistered_timeline(self):
        after=self.source_state();params,_=self.selection(after);self.backend.selection_intent=params
        self.backend._validate('timeline','select_owned_timeline',params,self.snapshot)
        for changed in ({**params,'index':999},{**params,'timeline_id':self.backend.parent_id}):
            self.backend.selection_intent=changed
            with self.assertRaises(ValueError):self.backend._validate('timeline','select_owned_timeline',changed,self.snapshot)

    def test_original_attachment_still_rejects_source_and_external_grade_change(self):
        with self.assertRaises(ValueError):self.attach()._assert_live(self.source_state())
        changed=copy.deepcopy(self.snapshot);next(iter(changed['grades'].values()))['item']['node_graph']['nodes'][0]['label']='external'
        with self.assertRaisesRegex(ValueError,'outside a verified operation'):self.backend._assert_live(changed)

    def test_recipe_and_native_verifier_edits_change_execution_authority_pin(self):
        code=self.root/'technical-code-runtime'
        for name in transport.CLIENT_CODE_FILES:
            path=code/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'technical code fixture')
        critical=('scripts/resolve_color_execution_backend.py','scripts/openmontage_source_color_execution.py',
            'scripts/source_color_registry.py','scripts/source_color_native_verify.mjs')
        with patch.object(transport,'__file__',str(code/'scripts/resolve_internal_transport.py')):
            before=transport.client_code_sha256()
            for name in critical:
                self.assertIn(name,transport.CLIENT_CODE_FILES);path=code/name
                path.write_bytes(b'changed technical code fixture')
                self.assertNotEqual(transport.client_code_sha256(),before)
                path.write_bytes(b'technical code fixture');self.assertEqual(transport.client_code_sha256(),before)

    async def test_business_source_selection_dispatches_explicit_id_and_parent_playhead(self):
        self.backend._write=AsyncMock(return_value={'success':True})
        source=self.source_state();params,_=self.selection(source)
        await self.backend('timeline','set_current',{'index':params['index']})
        self.assertEqual(self.backend._write.await_args.args,('timeline','select_owned_color_source',params))
        self.backend.metadata=source;self.backend.context=source['context'];self.backend.expected_context=source['context'];self.backend.role_states['source']=source
        parent=next(r for r in self.snapshot['timelines'] if r['id']==self.backend.parent_id)
        await self.backend('timeline','set_current',{'index':parent['index']})
        self.assertEqual(self.backend._write.await_args.args[2]['timecode'],self.snapshot['view']['timecode'])

    async def test_first_source_selection_ignores_inherited_out_of_range_playhead(self):
        self.backend._write=AsyncMock(return_value={'success':True})
        self.backend.metadata['view']['timecode']='01:00:29:59'
        row=next(r for r in self.snapshot['timelines'] if r['id']==self.backend.source_id)
        await self.backend('timeline','set_current',{'index':row['index']})
        self.assertEqual(self.backend._write.await_args.args,
            ('timeline','select_owned_color_source',{'index':row['index'],'timeline_id':row['id']}))

    async def test_known_source_selection_does_not_seek(self):
        self.backend._write=AsyncMock(return_value={'success':True})
        source=self.source_state();source['view']['timecode']='01:00:02:00'
        self.backend.role_states['source']=source
        row=next(r for r in self.snapshot['timelines'] if r['id']==self.backend.source_id)
        await self.backend('timeline','set_current',{'index':row['index']})
        self.assertEqual(self.backend._write.await_args.args,
            ('timeline','select_owned_color_source',{'index':row['index'],'timeline_id':row['id']}))

    async def test_first_source_rejects_invalid_baseline_timecode_before_write(self):
        self.backend._write=AsyncMock()
        row=next(r for r in self.snapshot['timelines'] if r['id']==self.backend.source_id)
        for value in (None,'', 'invalid', '01:00:00'):
            self.backend.source_baseline['start_timecode']=value
            with self.assertRaises((ValueError,ProductionActionError)):
                await self.backend('timeline','set_current',{'index':row['index']})
        self.backend._write.assert_not_awaited()

    async def test_verified_selection_updates_context_and_clears_old_gallery_target(self):
        after=self.source_state();self.backend.selected_item_index=4;self.backend.seek_intent={'old':True}
        async def write(*args,**kwargs):
            self.backend.metadata=after;self.backend.context=after['context'];return {'success':True}
        with patch.object(execution.OfficialGalleryBackend,'_write',side_effect=write):
            await self.backend._write('timeline','select_owned_timeline',{})
        self.assertEqual(self.backend.expected_context,after['context']);self.assertIn('source',self.backend.role_states)
        self.assertIsNone(self.backend.selected_item_index);self.assertIsNone(self.backend.seek_intent)

    async def test_same_context_verified_seek_keeps_intent_for_following_export_callback(self):
        self.backend.metadata['view']['page']='color';self.backend.role_states['parent']=copy.deepcopy(self.backend.metadata)
        row=self.backend.metadata['structure']['tracks']['video']['tracks'][0]['items'][4]
        from scripts.resolve_capture_backend import frame_timecode
        timecode=frame_timecode(row['start']+row['duration']//2,self.backend.metadata['inspection']['timeline_frame_rate'])
        async def write(*args,**kwargs):
            self.backend.metadata['view']['timecode']=timecode;return {'success':True}
        with patch.object(execution.OfficialGalleryBackend,'_write',side_effect=write):
            await self.backend('timeline_markers','set_current_timecode',{'timecode':timecode})
        self.assertEqual(self.backend.selected_item_index,4);self.assertEqual(self.backend.seek_intent['timecode'],timecode)

    def backup(self):
        self.backend.directory.mkdir();path=self.backend.directory/'RecoveryProject.drp'
        params={'name':self.snapshot['project']['name'],'path':str(path),'expected_project_id':self.backend.owned_project_id}
        value={'success':True,'project_id':self.backend.owned_project_id,'with_stills_and_luts':True}
        self.backend.backup_intent=params
        return path,params,value

    def make_drp(self,path,project=None):
        with zipfile.ZipFile(path,'w') as archive:archive.writestr('project.xml',f'<SM_Project DbId="{project or self.backend.owned_project_id}"><Name>fixture</Name></SM_Project>')

    def test_full_backup_has_exact_own_path_project_crc_and_unchanged_state(self):
        path,params,value=self.backup();self.backend._validate('project_manager','export_recovery_project',params,self.snapshot)
        self.make_drp(path);proof=self.backend._verify('project_manager','export_recovery_project',params,value,self.snapshot,self.snapshot)
        self.assertTrue(proof['with_stills_and_luts']);self.assertTrue(proof['crc_verified'])
        alias=path.with_name('hardlink.drp');os.link(path,alias)
        with self.assertRaisesRegex(ValueError,'original local artifact'):self.backend._verify('project_manager','export_recovery_project',params,value,self.snapshot,self.snapshot)
        alias.unlink()
        with self.assertRaisesRegex(ValueError,'new and owned'):self.backend._validate('project_manager','export_recovery_project',params,self.snapshot)
        after=copy.deepcopy(self.snapshot);after['view']['timecode']='00:00:00:00'
        with self.assertRaises(ValueError):self.backend._verify('project_manager','export_recovery_project',params,value,self.snapshot,after)
        self.make_drp(path,'foreign')
        with self.assertRaisesRegex(ValueError,'identity differs'):self.backend._verify('project_manager','export_recovery_project',params,value,self.snapshot,self.snapshot)

    def test_plain_export_cannot_acquire_full_backup_authority(self):
        with self.assertRaises(ValueError):compile_production_action('project_manager','export_project',{'name':'fixture','path':'/tmp/a.drp','with_stills_and_luts':True},self.backend.context,preflight={})
        calls=[];scope={'data':{'name':'fixture','path':'/tmp/a.drp','expected_project_id':'project'},
            'p':SimpleNamespace(GetName=lambda:'fixture',GetUniqueId=lambda:'project'),
            'manager':SimpleNamespace(ExportProject=lambda *args:calls.append(args) or True)}
        exec(ACTION['project_manager','export_recovery_project'].body,scope)
        self.assertEqual(calls,[('fixture','/tmp/a.drp',True)])
        self.assertIs(scope['value']['with_stills_and_luts'],True)
        scope['manager'].ExportProject=lambda *args:calls.append(args) or False
        with self.assertRaisesRegex(ValueError,'export failed'):exec(ACTION['project_manager','export_recovery_project'].body,scope)
        self.assertEqual(calls, [('fixture','/tmp/a.drp',True)]*2)
        scope['data']['expected_project_id']='foreign'
        with self.assertRaisesRegex(ValueError,'exact current project'):exec(ACTION['project_manager','export_recovery_project'].body,scope)
        self.assertEqual(len(calls),2)

    def test_explicit_source_timecode_does_not_read_inactive_playhead(self):
        state={'selected':False,'timecode':'01:00:29:59','seeks':[]}
        def get_timecode():
            if not state['selected']:raise RuntimeError('inactive timeline playhead is unavailable')
            return state['timecode']
        def seek(timecode):
            state['seeks'].append(timecode);state['timecode']=timecode;return True
        target=SimpleNamespace(GetUniqueId=lambda:'source',GetCurrentTimecode=get_timecode,SetCurrentTimecode=seek)
        def select(timeline):
            self.assertIs(timeline,target);state['selected']=True;return True
        manager=SimpleNamespace(GetTimelineByIndex=lambda i:target,SetCurrentTimeline=select,GetCurrentTimeline=lambda:target)
        scope={'data':{'index':1,'timeline_id':'source','timecode':'01:00:00:00'},'p':manager}
        exec(ACTION['timeline','select_owned_timeline'].body,scope)
        self.assertEqual(state['seeks'],['01:00:00:00'])
        self.assertEqual(scope['value'],{'success':True,'timeline_id':'source','timecode':'01:00:00:00'})

    def test_native_selection_checks_identity_before_sdk_write_and_actual_playhead(self):
        state={'calls':[],'tc':'01:00:00:00'}
        target=SimpleNamespace(GetUniqueId=lambda:'source',GetCurrentTimecode=lambda:state['tc'],SetCurrentTimecode=lambda tc:state.update(tc=tc) or True)
        manager=SimpleNamespace(GetTimelineByIndex=lambda i:target,SetCurrentTimeline=lambda t:state['calls'].append(t) or True,GetCurrentTimeline=lambda:target)
        scope={'data':{'index':1,'timeline_id':'foreign'},'p':manager}
        with self.assertRaises(ValueError):exec(ACTION['timeline','select_owned_timeline'].body,scope)
        self.assertEqual(state['calls'],[])
        scope['data']={'index':1,'timeline_id':'source','timecode':'01:00:02:00'};exec(ACTION['timeline','select_owned_timeline'].body,scope)
        self.assertEqual(state['tc'],'01:00:02:00');self.assertEqual(scope['value']['timeline_id'],'source')
        state['tc']='01:00:29:59'
        scope['data']={'index':1,'timeline_id':'source','timecode':'01:00:00:00'}
        exec(ACTION['timeline','select_owned_timeline'].body,scope)
        self.assertEqual(state['tc'],'01:00:00:00')
        self.assertEqual(scope['value']['timecode'],'01:00:00:00')
        # A never-read inactive Source may have no playhead getter value.
        # Preserve that uncertainty until selection; never write None as TC.
        count={'reads':0}
        def unknown_before_selection():
            count['reads']+=1
            return None if count['reads']==1 else state['tc']
        target.GetCurrentTimecode=unknown_before_selection
        target.SetCurrentTimecode=lambda tc:(_ for _ in ()).throw(AssertionError('must not synthesize an unknown playhead'))
        scope['data']={'index':1,'timeline_id':'source'};exec(ACTION['timeline','select_owned_timeline'].body,scope)
        self.assertEqual(scope['value']['timecode'],state['tc'])
        manager.GetCurrentTimeline=lambda:SimpleNamespace(GetUniqueId=lambda:'foreign')
        with self.assertRaisesRegex(ValueError,'did not roundtrip'):exec(ACTION['timeline','select_owned_timeline'].body,scope)

    async def test_unknown_context_and_sibling_backup_cannot_dispatch(self):
        self.backend._write=AsyncMock()
        with self.assertRaises(ValueError):await self.backend('project_manager','export_project',{'name':self.snapshot['project']['name'],'path':str(self.job.parent/'sibling/BeforeTechnicalColor.drp'),'with_stills_and_luts':True})
        self.backend.unknown=True
        with self.assertRaises(ValueError):await self.backend('timeline','set_current',{'index':1})
        self.backend._write.assert_not_awaited()

    def test_claim_requires_matching_current_started_operation_and_preparation(self):
        child=self.job.parent/('openmontage-app-'+'a'*32);child.mkdir();self.backend.claimed_child=child
        claim={'child_job_id':child.name,'prepared_sha256':self.prepared_sha};(self.job/'source-color-execution-claim.json').write_text(json.dumps(claim))
        operation=child/'source-color-operation.json';value={'format':'openmontage-source-color-execution-1','status':'started','parent_job_id':self.job.name,
            'plan_sha256':self.digest,'receipt_path':str(operation),'prepared_receipt_path':str(self.prepared_path),'prepared_sha256':self.prepared_sha,'visual_verified':False,'grade_applied':False,'applied':[]}
        def publish():
            operation.write_text(json.dumps(value));(self.job/'source-color-execution-current.json').write_text(json.dumps({'receipt_path':str(operation),'receipt_sha256':self.sha(operation)}))
        publish();self.backend._check_claim(require_pristine=True)
        value['grade_applied']=True;publish()
        with self.assertRaisesRegex(ValueError,'precede child duplication'):self.backend._check_claim(require_pristine=True)
        value['status']='failed_requires_inspection';publish()
        with self.assertRaisesRegex(ValueError,'started child'):self.backend._check_claim()


if __name__=='__main__':unittest.main()
