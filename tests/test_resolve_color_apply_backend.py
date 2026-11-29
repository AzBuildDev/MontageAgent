import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

from scripts import resolve_color_apply_backend as apply
from scripts.resolve_production_actions import ACTION,compile_production_action
from scripts.resolve_official_mcp import OfficialProtocolError, tool_error_diagnostic
from scripts.resolve_task_backend import PIN
from scripts.resolve_internal_transport import execute_business_with_call,InternalTransportError
from tests import test_resolve_color_execution_backend as context_fixture
from tests.test_resolve_color_preparation_backend import graph


class ColorApplyTests(unittest.IsolatedAsyncioTestCase):
    fixture_name=context_fixture.ColorExecutionContextTests.fixture_name
    attach=context_fixture.ColorExecutionContextTests.attach
    new_backend=context_fixture.ColorExecutionContextTests.new_backend
    sha=staticmethod(context_fixture.ColorExecutionContextTests.sha)

    def setUp(self):
        context_fixture.ColorExecutionContextTests.setUp(self)
        self.backend=apply.OfficialColorApplyBackend(self.root,self.plan_path,self.digest,str(self.prepared_path))
        self.backend.metadata=copy.deepcopy(self.snapshot);self.backend.context=copy.deepcopy(self.backend.expected_context)
        self.backend.original_view=copy.deepcopy(self.snapshot['view']);self.backend.role_states={'parent':copy.deepcopy(self.snapshot)}
        self.backend.timeline_rows=copy.deepcopy(self.snapshot['timelines'])
        self.child=self.job.parent/('openmontage-app-'+'a'*32);self.child.mkdir();self.backend.claimed_child=self.child
        (self.job/'source-color-execution-claim.json').write_text(json.dumps({'child_job_id':self.child.name,'prepared_sha256':self.prepared_sha}))
        self.operation=self.child/'source-color-operation.json'
        self.operation_value={'format':'openmontage-source-color-execution-1','status':'started','parent_job_id':self.job.name,
            'plan_sha256':self.digest,'receipt_path':str(self.operation),'prepared_receipt_path':str(self.prepared_path),
            'prepared_sha256':self.prepared_sha,'visual_verified':False,'grade_applied':False,'applied':[]}
        self.publish_operation()

    def publish_operation(self):
        self.operation.write_text(json.dumps(self.operation_value))
        (self.job/'source-color-execution-current.json').write_text(json.dumps({'receipt_path':str(self.operation),'receipt_sha256':self.sha(self.operation)}))

    def duplicate(self):
        before=copy.deepcopy(self.snapshot);after=copy.deepcopy(before);structure=copy.deepcopy(before['structure'])
        name='OpenMontage Technical Color '+self.child.name[-12:];structure.update(id='owned-color-child',name=name)
        for group in structure['tracks'].values():
            for track in group['tracks']:
                for row in track['items']:row['timeline_item_id']='child-'+row['timeline_item_id']
        target={'id':structure['id'],'name':name,'index':len(before['timelines'])+1};after['timelines'].append(target)
        params={'name':name,'timeline_id':self.backend.parent_id}
        value={'success':True,'id':target['id'],'name':name,'original_id':self.backend.parent_id,
            'source_before':before['structure'],'source_after':before['structure'],'child_structure':structure}
        return before,after,params,value

    async def test_official_apply_refuses_pending_authority_before_mcp_or_journal(self):
        params={'plan_path':self.plan_path,'plan_sha256':self.digest,'prepared_receipt_path':str(self.prepared_path)}
        for name in ('.resolve-active-native-write.json', '.resolve-official-native-session.json'):
            marker=self.root/'work'/name;marker.write_text('{"retained":true}')
            before=set(self.job.glob('native-official-color-execution-*'))
            with patch('scripts.resolve_production_backend.OfficialMCP') as client:
                with self.assertRaisesRegex(ValueError,'待核对'):
                    await apply.apply_official_source_color(self.root,params)
                client.assert_not_called()
            self.assertEqual(set(self.job.glob('native-official-color-execution-*')),before)
            self.assertEqual(marker.read_text(),'{"retained":true}')
            marker.unlink()

    def register_child(self):
        before,after,_,value=self.duplicate();state=copy.deepcopy(after);state['context']['timeline_id']=value['id'];state['structure']=value['child_structure']
        mapping={old['timeline_item_id']:new['timeline_item_id'] for old,new in zip(apply._video_rows(before),apply._video_rows(state))}
        state['inspection']['geometry']={mapping[k]:copy.deepcopy(v) for k,v in before['inspection']['geometry'].items()}
        state['grades']={mapping[k]:copy.deepcopy(v) for k,v in before['grades'].items()}
        for key,value in state['grades'].items():value['item']['id']=key
        state['view']['page']='color';state['settings']['nodeStackLayers']='1'
        self.backend.role_ids['child']=state['structure']['id'];self.backend.work_id=state['structure']['id']
        self.backend.timeline_rows=after['timelines'];self.backend.role_states['parent']=after;self.backend.role_states['child']=state
        self.backend.metadata=copy.deepcopy(state);self.backend.context=copy.deepcopy(state['context']);self.backend.expected_context=copy.deepcopy(state['context'])
        self.backend.backup_verified=True
        return state

    def ledger(self,role,stage,indices=None):
        for i in range(len(self.backend.plan['shots'])) if indices is None else indices:
            folder=self.child/f'{stage}-grade-{i+1}';folder.mkdir(exist_ok=True);path=folder/'OriginalGrade.drx';path.write_bytes(b'technical fixture DRX')
            self.backend.exports[role,stage,i]={'drx':str(path),'png':str(folder/'OriginalGrade.png'),'operation':i+1}

    def version(self,index=0):
        locator={'track_type':'video','track_index':1,'item_index':index}
        params={**self.backend._grade_params(locator),'name':self.backend._version_name()}
        after=copy.deepcopy(self.backend.metadata);item=after['grades'][params['timeline_item_id']]['item']
        item['versions']['local'].append(params['name']);item['versions']['current']={'versionName':params['name'],'versionType':0}
        value={'success':True,'timeline_item_id':params['timeline_item_id'],'version':item['versions']['current']}
        return params,value,after

    async def test_empty_version_reply_requires_two_exact_readbacks_and_does_not_dispatch_again(self):
        before=self.register_child()
        params,_,after=self.version()
        fault=OfficialProtocolError('empty native error',diagnostic=tool_error_diagnostic(''))
        foreign=copy.deepcopy(after)
        other=next(key for key in foreign['grades'] if key!=params['timeline_item_id'])
        foreign['grades'][other]['item']['node_graph']['nodes'][0]['label']='unrelated change'
        for states in ((after,after),(after,before),(before,before),(foreign,foreign)):
            with self.subTest(readbacks=tuple(s==after for s in states)):
                snapshots=AsyncMock(side_effect=states)
                with patch.object(apply.OfficialColorExecutionBackend,'_script',new_callable=AsyncMock,side_effect=fault) as dispatch, \
                     patch.object(self.backend,'_snapshot',snapshots):
                    if states==(after,after):
                        value,context,_=await self.backend._script('timeline_item_color','add_bound_local_version',params,preflight=before)
                        self.assertEqual(context,before['context'])
                        self.assertEqual(value['acknowledgement']['basis'],'two_exact_native_readbacks')
                        changed=copy.deepcopy(after)
                        changed['view']['timecode']='01:00:09:09'
                        with self.assertRaisesRegex(ValueError,'changed after independent readback'):
                            self.backend._verify('timeline_item_color','add_bound_local_version',params,value,before,changed)
                    else:
                        with self.assertRaises(ValueError):
                            await self.backend._script('timeline_item_color','add_bound_local_version',params,preflight=before)
                dispatch.assert_awaited_once()
                self.assertEqual(snapshots.await_count,2)

    def test_duplicate_preserves_nine_item_parent_and_requires_new_ids(self):
        before,after,params,value=self.duplicate()
        artifact=self.backend._verify('timeline','duplicate_color_child',params,value,before,after)
        self.assertEqual(artifact['timeline']['id'],'owned-color-child')
        row=value['child_structure']['tracks']['video']['tracks'][0]['items'][0]
        row['timeline_item_id']=apply._video_rows(before)[0]['timeline_item_id']
        with self.assertRaisesRegex(ValueError,'new child identity'):self.backend._verify('timeline','duplicate_color_child',params,value,before,after)

    async def test_empty_duplicate_reply_adopts_only_two_exact_observations_without_replay(self):
        before, after, params, value = self.duplicate()
        self.backend.metadata = before
        context = before['context']
        observe = {k:v for k,v in value.items() if k not in {'success','source_before'}}
        fault = OfficialProtocolError('empty native error',diagnostic=tool_error_diagnostic(''))
        changed = {**observe,'child_structure':{**observe['child_structure'],'end_frame':123}}
        for read_values, accepted in (((observe,observe),True),((observe,changed),False),((changed,changed),False)):
            replies = [fault, *((result,context,'read-template') for result in read_values)]
            with self.subTest(accepted=accepted), \
                 patch.object(apply.OfficialColorExecutionBackend,'_script',new_callable=AsyncMock,side_effect=replies) as sdk, \
                 patch.object(self.backend,'_snapshot',new_callable=AsyncMock,side_effect=[after,after]):
                if accepted:
                    verified, observed_context, _ = await self.backend._script('timeline','duplicate_color_child',params,preflight=before)
                    self.assertEqual(observed_context,context)
                    self.assertEqual(verified['id'],value['id'])
                    self.assertEqual(verified['acknowledgement']['basis'],'two_exact_native_readbacks')
                else:
                    with self.assertRaises(ValueError):
                        await self.backend._script('timeline','duplicate_color_child',params,preflight=before)
                self.assertEqual([c.args[1] for c in sdk.await_args_list],
                                 ['duplicate_color_child','observe_color_duplicate','observe_color_duplicate'])
    def test_duplicate_rejects_source_one_item_wrong_range_parent_grade_and_extra_timeline(self):
        for case in ('source','range','parent_grade','extra'):
            before,after,params,value=self.duplicate()
            if case=='source':value['child_structure']['tracks']=copy.deepcopy(self.backend.source_baseline['tracks'])
            elif case=='range':value['child_structure']['tracks']['video']['tracks'][0]['items'][0]['end']+=1
            elif case=='parent_grade':next(iter(after['grades'].values()))['item']['node_graph']['nodes'][0]['label']='changed'
            else:after['timelines'].append({'id':'foreign','index':4,'name':'foreign'})
            with self.assertRaises(ValueError):self.backend._verify('timeline','duplicate_color_child',params,value,before,after)

    def test_registered_child_state_rejects_unexpected_project_or_timeline(self):
        state=self.register_child();self.backend._assert_live(state)
        state['timelines'].append({'id':'foreign','index':4,'name':'foreign'})
        with self.assertRaisesRegex(ValueError,'inventory changed'):self.backend._assert_live(state)

    def test_role_selection_allows_parent_child_but_not_source_child(self):
        state=self.register_child();target=next(r for r in state['timelines'] if r['id']==self.backend.parent_id)
        params={'index':target['index'],'timeline_id':target['id']};self.backend.selection_intent=params
        self.backend._validate('timeline','select_owned_timeline',params,state)
        source=next(r for r in state['timelines'] if r['id']==self.backend.source_id);params={'index':source['index'],'timeline_id':source['id']};self.backend.selection_intent=params
        with self.assertRaisesRegex(ValueError,'role transition'):self.backend._validate('timeline','select_owned_timeline',params,state)

    def test_local_version_changes_only_selected_local_version_inventory(self):
        before=self.register_child();params,value,after=self.version()
        self.backend._verify('timeline_item_color','add_bound_local_version',params,value,before,after)
        for case in ('remote','boolean','other','graph','different item'):
            changed=copy.deepcopy(after)
            target=copy.deepcopy(params)
            if case in ('remote','boolean'):
                changed['grades'][params['timeline_item_id']]['item']['versions']['current']['versionType']=1 if case=='remote' else False
            elif case=='other':changed['view']['timecode']='00:00:00:00'
            elif case=='different item':target['item_index']=1
            else:changed['grades'][params['timeline_item_id']]['item']['node_graph']=graph(3)
            with self.assertRaises(ValueError):self.backend._verify('timeline_item_color','add_bound_local_version',target,value,before,changed)

    def test_apply_postcondition_rejects_other_grade_group_geometry_and_wrong_version(self):
        self.register_child();_,_,before=self.version();self.backend.metadata=before
        params={**self.backend._grade_params({'track_type':'video','track_index':1,'item_index':0}),'path':str(self.child/'fixture.approved.drx'),'expected_nodes':3}
        after=copy.deepcopy(before);after['grades'][params['timeline_item_id']]['item']['node_graph']=graph(3)
        value={'success':True,'timeline_item_id':params['timeline_item_id'],'version':params['expected_version'],'path':params['path'],'source':'item'}
        self.backend._verify('timeline_item_color','apply_bound_drx',params,value,before,after)
        for case in ('other','group','geometry','version'):
            changed=copy.deepcopy(after)
            if case=='other':changed['grades'][apply._video_rows(changed)[1]['timeline_item_id']]['item']['node_graph']=graph(3)
            elif case=='group':changed['grades'][params['timeline_item_id']]['color_groups']['count']=1
            elif case=='geometry':changed['inspection']['geometry'][params['timeline_item_id']]['transform']['Pan']=42
            else:changed['grades'][params['timeline_item_id']]['item']['versions']['current']['versionName']='foreign'
            with self.assertRaises(ValueError):self.backend._verify('timeline_item_color','apply_bound_drx',params,value,before,changed)

    def test_apply_validation_requires_child_created_version_and_exact_template(self):
        self.register_child();_,_,state=self.version();self.backend.metadata=state;self.backend.role_states['child']=copy.deepcopy(state)
        params={**self.backend._grade_params({'track_type':'video','track_index':1,'item_index':0}),'path':str(self.child/'fixture.approved.drx'),'expected_nodes':3}
        self.backend.templates[0]={'path':params['path'],'sha256':'unused','nodes':3};self.backend.grade_intent=params
        with self.assertRaises(ValueError):self.backend._validate('timeline_item_color','apply_bound_drx',params,state)
        self.backend.versions.add(0);self.backend._validate('timeline_item_color','apply_bound_drx',params,state)
        self.backend.applied.add(0)
        with self.assertRaises(ValueError):self.backend._validate('timeline_item_color','apply_bound_drx',params,state)
        self.backend.applied.clear();state['settings']['nodeStackLayers']='2';self.backend.role_states['child']=copy.deepcopy(state)
        with self.assertRaisesRegex(ValueError,'node layer'):self.backend._validate('timeline_item_color','apply_bound_drx',params,state)

    def test_claimed_stage_folder_cannot_cross_role_index_or_repeat(self):
        self.register_child();self.backend.selected_item_index=0
        folder=self.child/'duplicate-grade-1';folder.mkdir();self.backend._check_output_folder(folder)
        self.assertEqual(self.backend.export_key,('child','duplicate',0))
        self.backend.exports['child','duplicate',0]={}
        with self.assertRaises(ValueError):self.backend._check_output_folder(folder)
        for name in ('original-grade-1','duplicate-grade-2','foreign'):
            folder=self.child/name;folder.mkdir()
            with self.assertRaises(ValueError):self.backend._check_output_folder(folder)

    def test_pinned_template_change_or_mutable_preparation_cache_blocks_next_action(self):
        path=self.child/'fixture.approved.drx';path.write_bytes(b'one');path.chmod(0o400);self.backend._pin_file(path,readonly=True)
        self.backend._check_anchors();path.chmod(0o600);path.write_bytes(b'two')
        with self.assertRaisesRegex(ValueError,'artifact changed'):self.backend._check_anchors()
        self.backend.execution_files.clear();self.backend.prepared['grade_applied']=True
        with self.assertRaisesRegex(ValueError,'cached color preparation'):self.backend._check_anchors()

    async def test_pin_templates_checks_all_neutral_originals_and_readonly_recipe_hash(self):
        self.ledger('parent','original');source=Path(self.backend.prepared['cuts'][0]['recipe']['path'])
        path=self.child/'fixture.approved.drx';path.write_bytes(source.read_bytes());path.chmod(0o400)
        with patch('scripts.openmontage_source_color_execution.verify_native',return_value={'neutral_native_body_verified':True,'nodes':1}) as verifier:
            await self.backend._pin_templates()
        self.assertEqual(len(self.backend.templates),9);self.assertEqual(verifier.call_count,18)
        path.chmod(0o600);path.write_bytes(b'altered')
        with self.assertRaises(ValueError):await self.backend._pin_templates()

    async def test_technical_baseline_uses_exact_neutral_export_and_rejects_an_alternate_template(self):
        from scripts.source_color_registry import TECHNICAL_LOOK, TARGET_PIPELINE, technical_source_recipe
        self.ledger('parent','original')
        self.backend.prepared['look'] = TECHNICAL_LOOK
        self.backend.prepared['cuts'][0]['recipe'] = technical_source_recipe('tagged_rec709', target_pipeline=TARGET_PIPELINE)
        original = Path(self.backend.exports['parent','original',0]['drx'])
        self.backend.execution_files[str(original)] = {'sha256': self.sha(original)}
        neutral = self.child/'1.approved.drx'
        neutral.write_bytes(original.read_bytes()); neutral.chmod(0o400)
        log = self.child/'fixture.approved.drx'
        log.write_bytes(Path(self.backend.prepared['cuts'][1]['recipe']['path']).read_bytes()); log.chmod(0o400)
        with patch.object(self.backend, '_check_claim'), \
             patch('scripts.openmontage_source_color_execution.verify_native', return_value={'nodes':1}):
            await self.backend._pin_templates()
            self.assertEqual(self.backend.templates[0]['sha256'], self.sha(original))
            self.backend.execution_files.pop(str(neutral))
            neutral.chmod(0o600); neutral.write_bytes(b'another neutral grade'); neutral.chmod(0o400)
            with self.assertRaisesRegex(ValueError, 'original neutral grade'):
                await self.backend._pin_templates()

    async def test_unknown_outcome_blocks_grade_save_and_cleanup_callbacks(self):
        self.register_child();self.backend.unknown=True;self.backend._write=AsyncMock()
        for tool,action,params in [('project_manager','save',None),('timeline_item_color','add_version',{}),('resolve_control','open_page',{'page':'edit'})]:
            with self.assertRaises(ValueError):await self.backend(tool,action,params)
        self.backend._write.assert_not_awaited()

    async def test_version_alias_rejects_remote_bool_and_unregistered_export_before_dispatch(self):
        self.register_child();self.backend._write=AsyncMock()
        params={'track_type':'video','track_index':1,'item_index':0,'name':self.backend._version_name(),'type':0}
        for value in (1,True):
            with self.assertRaises(ValueError):await self.backend('timeline_item_color','add_version',{**params,'type':value})
        with self.assertRaises(ValueError):await self.backend('timeline_item_color','add_version',params)
        self.backend._write.assert_not_awaited()

    async def test_apply_alias_rejects_group_mode_token_and_arbitrary_fields(self):
        self.register_child();self.backend._write=AsyncMock()
        params={'track_type':'video','track_index':1,'item_index':0,'path':str(self.child/'fixture.approved.drx'),
            'source':'item','grade_mode':0,'require_temp_path':False}
        for extra in ({'source':'timeline'},{'grade_mode':1},{'confirm_token':'unrelated'}):
            with self.assertRaises(ValueError):await self.backend('timeline_item_color','safe_apply_drx',{**params,**extra})
        self.backend._write.assert_not_awaited()

    async def test_capture_scope_requires_final_grade_readback_and_owned_preview(self):
        self.register_child()
        with self.assertRaises(ValueError):self.backend._capture_job()
        self.ledger('child','final');self.assertEqual(self.backend._capture_job(),self.child)
        self.backend.metadata=copy.deepcopy(self.backend.role_states['parent']);self.backend.context=self.backend.metadata['context']
        with self.assertRaises(ValueError):self.backend._capture_job()

    async def test_partial_publication_and_untrusted_guard_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'verified preparation'):await self.backend.verify_publication({})
        params={'plan_path':self.plan_path,'plan_sha256':self.digest}
        with self.assertRaises(InternalTransportError):await execute_business_with_call(AsyncMock(),self.root,'inspect_live',params,source_color_publication_guard=AsyncMock())

    async def test_trusted_guard_is_forwarded_only_as_host_keyword_not_request_data(self):
        guard=AsyncMock();params={'plan_path':self.plan_path,'plan_sha256':self.digest,'prepared_receipt_path':str(self.prepared_path)}
        with patch('scripts.openmontage_source_color_execution.execute_source_color_with_call',new_callable=AsyncMock,return_value={'fixture':'ok'}) as execute:
            result=await execute_business_with_call(AsyncMock(),self.root,'apply_source_color',params,source_color_publication_guard=guard)
            self.assertEqual(result,{'fixture':'ok'});self.assertIs(execute.await_args.kwargs['before_publish'],guard)
            with self.assertRaises(InternalTransportError):await execute_business_with_call(AsyncMock(),self.root,'apply_source_color',{**params,'source_color_publication_guard':'untrusted'})
            self.assertEqual(execute.await_count,1)

    async def test_complete_publication_binds_official_child_and_rejects_later_plan_or_prepared_proof_tampering(self):
        state=self.register_child();self.backend.directory.mkdir();n=len(self.backend.plan['shots'])
        from scripts.resolve_internal_transport import client_code_sha256
        self.backend.binding={'client_code_sha256':client_code_sha256()}
        source=context_fixture.ColorExecutionContextTests.source_state(self);source['timelines']=copy.deepcopy(self.backend.timeline_rows)
        self.backend.role_states['source']=source
        for role,stage in [('parent','original'),('child','duplicate'),('child','applied'),('child','final'),('parent','parent'),('child','captured')]:self.ledger(role,stage)
        self.backend.applied=set(range(n));self.backend.versions=set(range(n))
        for row in apply._video_rows(state):
            versions=state['grades'][row['timeline_item_id']]['item']['versions']
            versions['local'].append(self.backend._version_name());versions['current']={'versionName':self.backend._version_name(),'versionType':0}
        self.backend.metadata=copy.deepcopy(state);self.backend.role_states['child']=copy.deepcopy(state)
        preview=self.child/('preview-'+'b'*32);frames=preview/'frames';frames.mkdir(parents=True)
        # Technical fixture only. Native capture dimensions/identity are tested
        # by the capture adapter; no visual or production acceptance is implied.
        from PIL import Image
        import io
        dims=tuple(int(state['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
        stream=io.BytesIO();Image.new('RGB',dims,(20,30,40)).save(stream,format='PNG');png=stream.getvalue()
        backup=self.child/'BeforeTechnicalColor.drp'
        import zipfile
        with zipfile.ZipFile(backup,'w') as archive:archive.writestr('project.xml',f'<SM_Project DbId="{self.backend.owned_project_id}"/>')
        self.backend._pin_file(backup)
        template=self.child/'fixture.approved.drx';template.write_bytes(Path(self.backend.prepared['cuts'][0]['recipe']['path']).read_bytes());template.chmod(0o400)
        digest=self.backend._pin_file(template,readonly=True)
        self.backend.templates={i:{'path':str(template),'sha256':digest,'nodes':1} for i in range(n)}
        for entry in self.backend.exports.values():
            Path(entry['png']).write_bytes(png);self.backend._pin_file(entry['png'],image=True);self.backend._pin_file(entry['drx'])
        for i,row in enumerate(apply._video_rows(state)):
            self.backend.captured_candidates.append({'timeline_item_id':row['timeline_item_id'],'item_index':i})
            for index,offset in enumerate((0,row['duration']//2,row['duration']-1),1):
                path=frames/f'preview-cut-{i+1}-raw-frame-{index:02d}.png';path.write_bytes(png);self.backend._pin_file(path,image=True)
                self.backend.captured_frames.append({'path':str(path),'cut_index':i+1,'record_frame':row['start']+offset})
        self.backend.capture_receipts=[{'technical_fixture_only':True}]
        (preview/'capture-1.json').write_text(json.dumps(self.backend.capture_receipts[0]))
        child_row=next(r for r in self.backend.timeline_rows if r['id']==self.backend.role_ids['child']);parent_row=next(r for r in self.backend.timeline_rows if r['id']==self.backend.parent_id)
        variant=copy.deepcopy(self.backend.receipt);variant.update(source_timeline=parent_row,working_timeline=child_row,project_export=str(self.child/'BeforeTechnicalColor.drp'))
        variant['source_color_variant']={'parent_job_id':self.job.name,'operation_receipt_path':str(self.operation),'pipeline':{},'grade_readback':[]}
        operation={**self.operation_value,'status':'source_color_applied_pending_picture_review','grade_applied':True,'canonical_job_created':True,
            'working_timeline':child_row,'child_plan_path':str(self.child/'assembly-plan.json'),'after_frames':copy.deepcopy(self.backend.captured_frames)}
        operation['applied']=[{'cut_index':i+1,'timeline_item_id':row['timeline_item_id'],'grade_version':self.backend._version_name(),
            'status':'native_readback_verified','recipe':self.backend.prepared['cuts'][i]['recipe'],
            'native_export':self.backend.exports['child','applied',i]['drx'],'proof':{'template_sha256':digest}}
            for i,row in enumerate(apply._video_rows(state))]
        operation['parent_grade_readback']=[{'cut_index':i+1,'original_export':self.backend.exports['parent','original',i]['drx'],
            'parent_export':self.backend.exports['parent','parent',i]['drx'],
            'original_sha256':self.backend.execution_files[self.backend.exports['parent','original',i]['drx']]['sha256'],
            'parent_sha256':self.backend.execution_files[self.backend.exports['parent','parent',i]['drx']]['sha256'],
            'canonical_grade_sha256':'c'*64} for i in range(n)]
        capture={'job_id':self.child.name,'plan_sha256':self.digest,'frames':copy.deepcopy(self.backend.captured_frames),
            'operation':'frames','status':'frames_ready_for_review','picture_preview':None,
            'review_candidates':copy.deepcopy(self.backend.captured_candidates),'picture_verification':'pending','final_film':False,
            'review_timeline':{k:state['structure'][k] for k in ('id','name','start_frame','end_frame','start_timecode')},
            'review_geometry':[state['inspection']['geometry'][r['timeline_item_id']] for r in apply._video_rows(state)],'frame_capture_receipt':str(preview/'operation.json')}
        (preview/'operation.json').write_text(json.dumps(capture));(self.child/'preview-current.json').write_text(json.dumps(capture))
        async def restore():
            self.backend.metadata['view']=copy.deepcopy(self.backend.original_view);self.backend.role_states['child']=copy.deepcopy(self.backend.metadata)
        self.backend.restore_original_view=AsyncMock(side_effect=restore)
        self.backend._snapshot=AsyncMock(side_effect=lambda:copy.deepcopy(self.backend.metadata))
        # Adversarial publication evidence: every stage must name its own exact
        # export, and a DCI proof cannot reuse a basis from another stage.
        original_look=self.backend.prepared.get('look')
        self.backend.prepared['look']='natural_sdr'
        for stage, key in [('applied','applied'),('final','final_grade_readback'),('captured','captured_grade_readback')]:
            rows=[]
            for i,row in enumerate(apply._video_rows(state)):
                export=self.backend.exports['child',stage,i]['drx']
                proof={'template_sha256':digest,'native_export_sha256':self.backend.execution_files[export]['sha256'],
                       'native_readback_verified':True,'native_comparison':'strict'}
                if stage=='applied':
                    operation['applied'][i]['proof']=proof
                else:
                    rows.append({'cut_index':i+1,'timeline_item_id':row['timeline_item_id'],
                                 'native_export':export,'proof':proof})
            if stage!='applied': operation[key]=rows
        with patch.object(self.backend,'_check_anchors'):
            for missing in ('final_grade_readback','captured_grade_readback'):
                bad=copy.deepcopy(operation);bad.pop(missing)
                with self.assertRaisesRegex(ValueError,'all three stage'):
                    await self.backend.before_publish(self.child,variant,self.backend.plan,bad,capture)
            bad=copy.deepcopy(operation);bad['final_grade_readback'][0]['proof']['native_export_sha256']='0'*64
            with self.assertRaisesRegex(ValueError,'does not bind'):
                await self.backend.before_publish(self.child,variant,self.backend.plan,bad,capture)
            bad=copy.deepcopy(operation);bad['final_grade_readback'][0]['proof']['native_comparison']='registered_dci'
            self.backend.dci_basis_records=[{'cut_index':1,'timeline_item_id':apply._video_rows(state)[0]['timeline_item_id'],
                'stage':'applied','native_export':self.backend.exports['child','applied',0]['drx'],
                'native_export_sha256':operation['applied'][0]['proof']['native_export_sha256']}]
            with self.assertRaisesRegex(ValueError,'exactly one bound native basis'):
                await self.backend.before_publish(self.child,variant,self.backend.plan,bad,capture)
            self.backend.dci_basis_records=[]
            for stage,key in [('applied','applied'),('final','final_grade_readback'),('captured','captured_grade_readback')]:
                for i,entry in enumerate(operation[key]):
                    export=entry['native_export']; export_sha=entry['proof']['native_export_sha256']
                    entry['proof']['native_comparison']='registered_dci'
                    evidence={'stage':stage,'native_export':export,'native_export_sha256':export_sha,
                        'cut_index':i+1,'candidate':{'timeline_item_id':entry['timeline_item_id']},
                        'plan_sha256':self.backend.digest,'prepared_sha256':self.backend.prepared_sha}
                    path=self.child/f'test-basis-{stage}-{i}.json';path.write_text(json.dumps(evidence))
                    basis_sha=self.backend._pin_file(path)
                    self.backend.dci_basis_records.append({'path':str(path),'sha256':basis_sha,'cut_index':i+1,
                        'timeline_item_id':entry['timeline_item_id'],'stage':stage,'native_export':export,
                        'native_export_sha256':export_sha})
            bad=copy.deepcopy(operation);bad['child_plan_path']='incorrect'
            with self.assertRaisesRegex(ValueError,'color application receipt differs'):
                await self.backend.before_publish(self.child,variant,self.backend.plan,bad,capture)
            basis=Path(self.backend.dci_basis_records[-1]['path']);saved=basis.read_bytes();basis.write_bytes(saved+b' ')
            with self.assertRaisesRegex(ValueError,'basis evidence changed'):
                await self.backend.before_publish(self.child,variant,self.backend.plan,operation,capture)
            basis.write_bytes(saved)
            for record in self.backend.dci_basis_records:
                self.backend.execution_files.pop(record['path']); Path(record['path']).unlink()
        self.backend.dci_basis_records=[]
        if original_look is None: self.backend.prepared.pop('look')
        else: self.backend.prepared['look']=original_look
        await self.backend.before_publish(self.child,variant,self.backend.plan,operation,capture)
        self.assertTrue((self.child/PIN).exists())
        for name,value in [('assembly-plan.json',self.backend.plan),('resolve-receipt.json',variant),('source-color-operation.json',operation)]:
            (self.child/name).write_text(json.dumps(value))
        (self.job/'source-color-execution-current.json').write_text(json.dumps({'receipt_path':str(self.operation),'receipt_sha256':self.sha(self.operation)}))
        result={'source_color_execution_status':operation['status'],'source_color_child_plan_path':str(self.child/'assembly-plan.json'),'visual_verified':False}
        await self.backend.verify_publication(result);self.assertTrue((self.backend.directory/'publication.verified.json').exists())
        prepared=self.backend.directory/'publication.prepared.json';saved=prepared.read_bytes();prepared.write_text('{}')
        with self.assertRaises(ValueError):await self.backend.verify_publication(result)
        prepared.write_bytes(saved);plan=self.child/'assembly-plan.json';value=json.loads(plan.read_text());value['resolve_backend']='montage-legacy-v1';plan.write_text(json.dumps(value))
        with self.assertRaises(ValueError):await self.backend.verify_publication(result)

    async def test_missing_all_cut_evidence_prevents_child_marker_publication(self):
        self.register_child()
        with self.assertRaises(ValueError):await self.backend.before_publish(self.child,{},self.backend.plan,{}, {})
        self.assertFalse((self.child/PIN).exists());self.assertFalse((self.backend.directory/'publication.prepared.json').exists())

    def test_native_local_version_binds_item_media_and_current_then_selects_type_zero(self):
        version={'versionName':'Version 1','versionType':0};calls=[];names=['Version 1']
        def add(name,typ):
            calls.append((name,typ));names.append(name);version.update(versionName=name,versionType=typ);return True
        media=SimpleNamespace(GetUniqueId=lambda:'media')
        item=SimpleNamespace(GetUniqueId=lambda:'item',GetMediaPoolItem=lambda:media,GetCurrentVersion=lambda:version,
            GetVersionNameList=lambda typ:list(names),AddVersion=add)
        data={'track_type':'video','timeline_item_id':'item','media_pool_item_id':'media','name':'Local new','expected_version':dict(version)}
        scope={'data':data,'locator':lambda:item};exec(ACTION['timeline_item_color','add_bound_local_version'].body,scope)
        self.assertEqual(calls,[('Local new',0)]);self.assertEqual(scope['value']['version']['versionType'],0)
        data['expected_version']={'versionName':'foreign','versionType':0}
        with self.assertRaises(ValueError):exec(ACTION['timeline_item_color','add_bound_local_version'].body,scope)
        self.assertEqual(len(calls),1)

    def test_native_apply_uses_only_exact_item_graph_mode_zero_and_refuses_extra_layers(self):
        calls=[];version={'versionName':'Local new','versionType':0}
        item=SimpleNamespace(GetUniqueId=lambda:'item',GetMediaPoolItem=lambda:SimpleNamespace(GetUniqueId=lambda:'media'),
            GetCurrentVersion=lambda:dict(version),GetNodeGraph=lambda:SimpleNamespace(ApplyGradeFromDRX=lambda *args:calls.append(args) or True,GetNumNodes=lambda:3))
        data={'track_type':'video','timeline_item_id':'item','media_pool_item_id':'media','path':'/owned/approved.drx','expected_version':version,'expected_nodes':3}
        scope={'data':data,'locator':lambda:item,'p':SimpleNamespace(GetSetting=lambda key:'1'),'integer':int}
        exec(ACTION['timeline_item_color','apply_bound_drx'].body,scope);self.assertEqual(calls,[('/owned/approved.drx',0)])
        scope['p'].GetSetting=lambda key:'2'
        with self.assertRaises(ValueError):exec(ACTION['timeline_item_color','apply_bound_drx'].body,scope)
        self.assertEqual(len(calls),1)

    def test_bound_version_compile_rejects_scalar_bool_and_extra_keys(self):
        base={'track_type':'video','track_index':1,'item_index':0,'timeline_item_id':'item','media_pool_item_id':'media','path':'/owned/a.drx'}
        for version in ('foreign',{'versionName':'new','versionType':True},{'versionName':'new','versionType':0,'extra':'foreign'}):
            with self.assertRaises(ValueError):compile_production_action('timeline_item_color','apply_bound_drx',{**base,'expected_version':version},self.backend.context,preflight={})

    def test_native_duplicate_restores_parent_and_playhead_after_sdk_auto_selection(self):
        state={'tc':'01:00:18:14','current':None,'calls':[]}
        child=SimpleNamespace(GetUniqueId=lambda:'child',GetName=lambda:'Owned child')
        parent=SimpleNamespace(GetUniqueId=lambda:'parent',GetName=lambda:'Parent',GetCurrentTimecode=lambda:state['tc'])
        def duplicate(name):
            state['calls'].append(('duplicate',name));state.update(current=child,tc='01:00:00:00');return child
        def select(target):state['calls'].append(('select',target.GetUniqueId()));state['current']=target;return True
        parent.DuplicateTimeline=duplicate;parent.SetCurrentTimecode=lambda tc:state.update(tc=tc) or True
        state['current']=parent
        scope={'data':{'name':'Owned child','timeline_id':'parent'},'t':parent,
            'p':SimpleNamespace(SetCurrentTimeline=select,GetCurrentTimeline=lambda:state['current']),
            'timelines':lambda:[{'name':'Parent'}],'structure':lambda t:{'id':t.GetUniqueId(),'name':t.GetName()}}
        exec(ACTION['timeline','duplicate_color_child'].body,scope)
        self.assertIs(state['current'],parent);self.assertEqual(state['tc'],'01:00:18:14')
        self.assertEqual(state['calls'],[('duplicate','Owned child'),('select','parent')])
        self.assertEqual(scope['value']['source_before'],scope['value']['source_after'])

    def test_native_apply_polls_node_readback_without_repeating_the_write(self):
        from unittest.mock import Mock
        calls=[];counts=Mock(side_effect=[None,1,3]);version={'versionName':'Local new','versionType':0}
        graph=SimpleNamespace(ApplyGradeFromDRX=lambda *args:calls.append(args) or True,GetNumNodes=counts)
        item=SimpleNamespace(GetUniqueId=lambda:'item',GetMediaPoolItem=lambda:SimpleNamespace(GetUniqueId=lambda:'media'),
            GetCurrentVersion=lambda:dict(version),GetNodeGraph=lambda:graph)
        scope={'data':{'track_type':'video','timeline_item_id':'item','media_pool_item_id':'media','path':'/owned/approved.drx',
            'expected_version':version,'expected_nodes':3},'locator':lambda:item,'p':SimpleNamespace(GetSetting=lambda key:'1'),'integer':int}
        with patch('time.sleep') as sleep:exec(ACTION['timeline_item_color','apply_bound_drx'].body,scope)
        self.assertEqual(calls,[('/owned/approved.drx',0)]);self.assertEqual(counts.call_count,3);self.assertEqual(sleep.call_count,2)


if __name__=='__main__':unittest.main()
