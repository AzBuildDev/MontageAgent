import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

from PIL import Image
from scripts import resolve_gallery_backend as gallery
from scripts import resolve_gallery_recovery as recovery
from scripts.resolve_production_actions import ACTION,compile_production_action
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
from tests import test_resolve_color_preparation_backend as preparation_fixture


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    fixture_name=preparation_fixture.PreparationTests.fixture_name
    attach=preparation_fixture.PreparationTests.attach
    def setUp(self):
        preparation_fixture.PreparationTests.setUp(self)
        self.backend=gallery.OfficialGalleryBackend(self.root,self.plan_path,self.digest,str(self.inspection))
        self.snapshot['view']={'page':'edit','timecode':'01:00:02:00'}
        self.snapshot['gallery']={'available':True,'albums':[{'index':0,'name':'Fixture album','still_count':0,'labels':[]}],'current_album_name':'Fixture album'}
        self.backend.context=self.backend.expected_context;self.backend.metadata=copy.deepcopy(self.snapshot)
        self.backend.original_view=copy.deepcopy(self.snapshot['view'])
        self.folder=self.job/('native-grade-exports-'+'c'*32)/'cut-5';self.folder.mkdir(parents=True)
        row=self.snapshot['structure']['tracks']['video']['tracks'][0]['items'][4];frame=row['start']+row['duration']//2
        self.params={'track_type':'video','track_index':1,'item_index':4,'timeline_item_id':row['timeline_item_id'],
            'media_pool_item_id':row['media_pool_item_id'],'record_frame':frame,
            'timecode':gallery.frame_timecode(frame,self.snapshot['inspection']['timeline_frame_rate']),
            'folder_path':str(self.folder),'prefix':'OriginalGrade','album_name':'Fixture album'}

    def make_files(self):
        dims=tuple(int(self.snapshot['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
        Image.new('RGB',dims,(20,40,60)).save(self.folder/'OriginalGrade.png')
        (self.folder/'OriginalGrade.drx').write_bytes(b'<?xml version="1.0"?><Gallery::GyStill><ListMgt::LmVersion><Value>fixture</Value></ListMgt::LmVersion></Gallery::GyStill>')

    def value(self):
        return {'success':True,'export_succeeded':True,'temporary_still_deleted':True,
            **{k:self.params[k] for k in ('timeline_item_id','timecode','folder_path','prefix','album_name')}}

    def test_native_type_tag_normalization_preserves_original_bytes_and_hash(self):
        self.make_files();path=self.folder/'OriginalGrade.drx';before=path.read_bytes();proof=gallery.native_drx_artifact(path)
        self.assertEqual(path.read_bytes(),before);self.assertEqual(proof['xml_root'],'Gallery::GyStill')
        for content in [b'<Gallery::Unknown/>',b'<Gallery__GyStill><Value/></Gallery__GyStill>',b'<!DOCTYPE x><Gallery::GyStill><Value/></Gallery::GyStill>']:
            path.write_bytes(content)
            with self.assertRaises(ValueError):gallery.native_drx_artifact(path)

    def test_export_requires_exact_files_and_unchanged_gallery_view(self):
        self.make_files();state=copy.deepcopy(self.snapshot);state['view']['page']='color'
        proof=self.backend._verify('gallery_stills','export_grade',self.params,self.value(),state,state)
        self.assertEqual({a['format'] for a in proof['artifacts']},{'drx','png'})
        after=copy.deepcopy(state);after['gallery']['albums'][0]['still_count']=1
        with self.assertRaisesRegex(ValueError,'postcondition'):self.backend._verify('gallery_stills','export_grade',self.params,self.value(),state,after)
        value=self.value();value['temporary_still_deleted']=False
        with self.assertRaises(ValueError):self.backend._verify('gallery_stills','export_grade',self.params,value,state,state)
        (self.folder/'unexpected.txt').write_text('extra')
        with self.assertRaisesRegex(ValueError,'exactly one DRX'):self.backend._verify('gallery_stills','export_grade',self.params,self.value(),state,state)

    async def test_empty_export_ack_uses_exact_gallery_readback_and_validated_artifacts(self):
        from scripts.resolve_official_mcp import OfficialProtocolError, tool_error_diagnostic
        from scripts.resolve_color_preparation_backend import OfficialColorPreparationBackend
        self.make_files()
        state=self.backend.metadata;state['view']['page']='color'
        error=OfficialProtocolError('empty export response',diagnostic=tool_error_diagnostic(''))
        with patch.object(OfficialColorPreparationBackend,'_script',new_callable=AsyncMock,side_effect=error) as dispatch, \
             patch.object(self.backend,'_snapshot',new_callable=AsyncMock,return_value=state) as snapshots, \
             patch.object(self.backend,'_check_anchors'):
            value,context,_=await self.backend._script('gallery_stills','export_grade',self.params,preflight=state)
            dispatch.assert_awaited_once()
            self.assertEqual(snapshots.await_count,2)
            self.assertEqual(context,self.backend.context)
            self.assertEqual(value['acknowledgement']['basis'],'gallery_artifacts_and_two_native_readbacks')
            self.backend._verify('gallery_stills','export_grade',self.params,value,state,state)
            changed=copy.deepcopy(state);changed['view']['timecode']='01:00:03:00'
            snapshots.side_effect=[changed,changed]
            with self.assertRaisesRegex(ValueError,'postcondition'):
                await self.backend._script('gallery_stills','export_grade',self.params,preflight=state)

    async def test_lost_restore_view_response_adopts_only_exact_verified_view(self):
        from scripts.resolve_official_mcp import OfficialProtocolError, tool_error_diagnostic
        from scripts.resolve_color_preparation_backend import OfficialColorPreparationBackend
        before=self.backend.metadata
        before['view']={'page':'color','timecode':'01:00:01:00'}
        wanted=self.backend.original_view
        after={**before,'view':wanted}
        error=OfficialProtocolError('empty SDK reply',diagnostic=tool_error_diagnostic(''))
        with patch.object(OfficialColorPreparationBackend,'_script',new_callable=AsyncMock,side_effect=error) as dispatch, \
             patch.object(self.backend,'_snapshot',new_callable=AsyncMock,return_value=after) as reads, \
             patch.object(self.backend,'_check_anchors'):
            value,_,_=await self.backend._script('resolve_control','open_page',wanted,preflight=before)
            dispatch.assert_awaited_once()
            self.assertEqual(reads.await_count,2)
            self.assertEqual(value['acknowledgement']['basis'],'two_exact_native_readbacks')
            self.backend._verify('resolve_control','open_page',wanted,value,before,after)
            reads.return_value={**after,'inventory':{'clips':[]}}
            with self.assertRaisesRegex(ValueError,'changed timecode or timeline state'):
                await self.backend._script('resolve_control','open_page',wanted,preflight=before)

    def test_export_rejects_nonempty_folder_before_dispatch(self):
        state=copy.deepcopy(self.snapshot);state['view']['page']='color';self.backend.metadata=state
        self.backend.intent=self.params;self.backend.output=self.folder
        self.backend._validate('gallery_stills','export_grade',self.params,state)
        (self.folder/'existing.drx').write_bytes(b'preserve')
        with self.assertRaisesRegex(ValueError,'owned and empty'):self.backend._validate('gallery_stills','export_grade',self.params,state)
        self.assertEqual((self.folder/'existing.drx').read_bytes(),b'preserve')

    async def test_gallery_snapshot_rejects_unknown_or_ambiguous_current_album(self):
        self.backend._script=AsyncMock(return_value=(copy.deepcopy(self.snapshot),self.backend.expected_context,'sha'))
        await self.backend._snapshot()
        self.backend._script.return_value[0]['gallery']['albums'][0]['still_count']=None
        with self.assertRaisesRegex(ValueError,'ambiguous or incomplete'):await self.backend._snapshot()

    def native_scope(self,*,export=False,delete_error=False):
        state={'tc':'01:00:02:00','deleted':[],'exported':[]};still=object()
        def delete(values):
            state['deleted'].extend(values)
            if delete_error:raise RuntimeError('delete failed')
            return True
        def exports(values,path,prefix,fmt):state['exported'].append((values,path,prefix,fmt));return export
        album=SimpleNamespace(ExportStills=exports,DeleteStills=delete)
        media=SimpleNamespace(GetUniqueId=lambda:self.params['media_pool_item_id'])
        row=self.snapshot['structure']['tracks']['video']['tracks'][0]['items'][4]
        item=SimpleNamespace(GetUniqueId=lambda:self.params['timeline_item_id'],GetMediaPoolItem=lambda:media,GetStart=lambda:row['start'],GetEnd=lambda:row['end'])
        def seek(tc):state['tc']=tc;return True
        scope={'data':self.params,'expected':self.backend.expected_context,'context':lambda:self.backend.expected_context,
            'preflight':{'view':{'timecode':'01:00:02:00'}},'locator':lambda:item,'integer':int,
            'resolve':SimpleNamespace(GetCurrentPage=lambda:'color'),'p':SimpleNamespace(GetGallery=lambda:SimpleNamespace(GetCurrentStillAlbum=lambda:album,GetAlbumName=lambda a:'Fixture album')),
            't':SimpleNamespace(SetCurrentTimecode=seek,GetCurrentTimecode=lambda:state['tc'],GetCurrentVideoItem=lambda:item,GrabStill=lambda:still)}
        return state,still,scope

    def test_native_export_deletes_only_the_created_still_and_restores_on_failure(self):
        state,still,scope=self.native_scope(export=False);exec(ACTION['gallery_stills','export_grade'].body,scope)
        self.assertEqual(state['deleted'],[still]);self.assertEqual(state['tc'],'01:00:02:00')
        self.assertFalse(scope['value']['export_succeeded']);self.assertTrue(scope['value']['temporary_still_deleted'])
        state,_,scope=self.native_scope(export=True,delete_error=True)
        with self.assertRaisesRegex(RuntimeError,'delete failed'):exec(ACTION['gallery_stills','export_grade'].body,scope)
        self.assertEqual(state['tc'],'01:00:02:00')

    def test_native_seek_requires_physical_roundtrip_and_actual_item(self):
        state,_,scope=self.native_scope()
        exec(ACTION['timeline_markers','seek_bound_frame'].body,scope)
        self.assertEqual(state['tc'],self.params['timecode'])
        self.assertEqual(scope['value']['timeline_item_id'],self.params['timeline_item_id'])
        for broken in ('seek','roundtrip','item','media'):
            _,_,scope=self.native_scope()
            if broken=='seek':scope['t'].SetCurrentTimecode=lambda tc:False
            elif broken=='roundtrip':scope['t'].GetCurrentTimecode=lambda:'00:00:00:00'
            elif broken=='item':scope['t'].GetCurrentVideoItem=lambda:SimpleNamespace(GetUniqueId=lambda:'foreign')
            else:scope['locator']=lambda:SimpleNamespace(GetUniqueId=lambda:self.params['timeline_item_id'],GetMediaPoolItem=lambda:SimpleNamespace(GetUniqueId=lambda:'foreign'))
            with self.assertRaises(ValueError):exec(ACTION['timeline_markers','seek_bound_frame'].body,scope)

    def test_seek_postcondition_allows_only_timecode_change(self):
        before=copy.deepcopy(self.snapshot);before['view']['page']='color'
        after=copy.deepcopy(before);after['view']['timecode']=self.params['timecode']
        value={'success':True,'timecode':self.params['timecode'],'timeline_item_id':self.params['timeline_item_id']}
        self.backend._verify('timeline_markers','seek_bound_frame',self.params,value,before,after)
        for changed in ('grade','gallery','item'):
            mutated=copy.deepcopy(after);ack=dict(value)
            if changed=='gallery':mutated['gallery']['albums'][0]['labels']=['foreign']
            elif changed=='grade':mutated['grades']={'foreign':True}
            else:ack['timeline_item_id']='foreign'
            with self.assertRaises(ValueError):self.backend._verify('timeline_markers','seek_bound_frame',self.params,ack,before,mutated)

    async def test_business_seek_dispatches_before_remembering_item(self):
        self.backend._write=AsyncMock(return_value={'success':True})
        result=await self.backend('timeline_markers','set_current_timecode',{'timecode':self.params['timecode']})
        self.assertEqual(result,{'success':True});self.assertEqual(self.backend.selected_item_index,4)
        self.assertEqual(self.backend._write.await_args.args[:2],('timeline_markers','seek_bound_frame'))
        self.assertEqual(self.backend._write.await_args.args[2]['timeline_item_id'],self.params['timeline_item_id'])
        self.backend.selected_item_index=None;self.backend._write.side_effect=ValueError('native rejected')
        with self.assertRaisesRegex(ValueError,'native rejected'):
            await self.backend('timeline_markers','set_current_timecode',{'timecode':self.params['timecode']})
        self.assertIsNone(self.backend.selected_item_index)

    async def test_business_seek_rejects_nonmiddle_and_ambiguous_targets(self):
        self.backend._write=AsyncMock()
        with self.assertRaises(ValueError):await self.backend('timeline_markers','set_current_timecode',{'timecode':'00:00:00:00'})
        rows=self.backend.metadata['structure']['tracks']['video']['tracks'][0]['items'];rows[0]=copy.deepcopy(rows[4])
        with self.assertRaises(ValueError):await self.backend('timeline_markers','set_current_timecode',{'timecode':self.params['timecode']})
        self.backend._write.assert_not_awaited()

    async def test_current_item_reads_native_and_rejects_external_move(self):
        self.backend.selected_item_index=4
        self.backend._script=AsyncMock(return_value=({'id':self.params['timeline_item_id']},self.backend.expected_context,'sha'))
        self.assertEqual(await self.backend('timeline_markers','get_current_video_item'),{'id':self.params['timeline_item_id']})
        self.backend._script.return_value=({'id':'foreign'},self.backend.expected_context,'sha')
        with self.assertRaisesRegex(ValueError,'no longer selects'):await self.backend('timeline_markers','get_current_video_item')

    async def test_callback_rejects_foreign_folder_and_unverified_seek(self):
        params={'folder_path':str(self.folder),'prefix':'OriginalGrade','format':'png','cleanup':False,'delete_after':True}
        self.backend._write=AsyncMock()
        with self.assertRaises(ValueError):await self.backend('gallery_stills','grab_and_export',params)
        self.backend.selected_item_index=4;self.backend.seek_intent={'timecode':self.params['timecode']}
        self.backend.metadata['view']['timecode']=self.params['timecode']
        for key,value in [('cleanup',True),('prefix','Other'),('folder_path',str(self.root))]:
            with self.assertRaises(ValueError):await self.backend('gallery_stills','grab_and_export',{**params,key:value})
        self.backend._write.assert_not_awaited()

    async def test_callback_returns_only_verified_artifact_paths(self):
        self.backend.selected_item_index=4;self.backend.seek_intent={'timecode':self.params['timecode']}
        self.backend.metadata['view']['timecode']=self.params['timecode']
        self.backend._write=AsyncMock(return_value={'success':True})
        artifact={'artifacts':[{'path':str(self.folder/'OriginalGrade.drx'),'size_bytes':12,'sha256':'hash'}]}
        with patch('scripts.resolve_task_backend._read',return_value={'artifact':artifact}):
            result=await self.backend('gallery_stills','grab_and_export',{'folder_path':str(self.folder),'prefix':'OriginalGrade','format':'png','cleanup':False,'delete_after':True})
        self.assertEqual(result,{'files':[{'path':str(self.folder/'OriginalGrade.drx'),'size':12}]})
        self.assertEqual(self.backend._write.await_args.args[:2],('gallery_stills','export_grade'))

    async def test_restoration_includes_playhead_when_original_page_is_color(self):
        self.backend.original_view['page']='color';self.backend.metadata['view']['page']='color'
        self.backend.metadata['view']['timecode']=self.params['timecode']
        self.backend._validate('resolve_control','open_page',dict(self.backend.original_view),self.backend.metadata)
        async def restore(tool,action,params):self.backend.metadata['view']=dict(params)
        self.backend._write=AsyncMock(side_effect=restore)
        await self.backend.restore_original_view()
        self.assertEqual(self.backend.metadata['view'],self.backend.original_view)
        self.assertEqual(self.backend._write.await_args.args[2],self.backend.original_view)
        self.backend.unknown=True
        with self.assertRaisesRegex(ValueError,'unknown'):await self.backend.restore_original_view()

    def retained(self):
        self.make_files();journal=self.job/('native-official-gallery-'+'d'*32);journal.mkdir()
        original=copy.deepcopy(self.snapshot);before=copy.deepcopy(original);before['view']['page']='color'
        binding={'backend':'blackmagic-official-stdio-v1','purpose':'export_grade','job_id':self.job.name,'plan_sha256':self.digest}
        _,_,sha=compile_production_action('gallery_stills','export_grade',self.params,self.backend.expected_context,preflight=before)
        prepared={**binding,'tool':'gallery_stills','action':'export_grade','params':self.params,'expected_context':self.backend.expected_context,'preflight':before,'template_sha256':sha}
        first={'tool':'resolve_control','action':'open_page','params':{'page':'color'},'preflight':original}
        records={'binding.json':binding,'operation-0001.prepared.json':first,'operation-0001.dispatched.json':first,
            'operation-0001.verified.json':{**first,'status':'verified','value':{'success':True,'page':'color'},'readback':before},
            'operation-0001.authority.json':{},'operation-0002.prepared.json':prepared,'operation-0002.dispatched.json':prepared,
            'operation-0002.observed.json':{'snapshot':before,'value':self.value()},'operation-0002.unknown.json':{'status':'unknown'}}
        for name,value in records.items():(journal/name).write_text(json.dumps(value))
        authority={'journal_directory':str(journal),'operation_id':'operation-0002','job_id':self.job.name,'plan_sha256':self.digest,'expected_context':self.backend.expected_context,'owner_pid':99999999}
        active=self.root/'work'/ACTIVE_NATIVE_WRITE;session=self.root/'work'/OFFICIAL_NATIVE_SESSION
        for path in (active,session):path.write_text(json.dumps(authority))
        return journal,original,before,active,session

    async def recover(self,original,before,*,bad_current=False,bad_restore=False):
        current=copy.deepcopy(before);restored=copy.deepcopy(original)
        if bad_current:current['gallery']['albums'][0]['labels']=['changed gallery']
        if bad_restore:restored['view']['timecode']='00:00:00:00'
        client=AsyncMock();client.__aenter__.return_value=client
        client._fixed_script.side_effect=[{'value':v,'context':self.backend.expected_context} for v in (current,before,{'success':True,'page':'edit'},restored)]
        with patch.object(recovery,'OfficialMCP',return_value=client),patch.object(recovery.os,'kill',side_effect=ProcessLookupError):
            return await recovery.reconcile_gallery_export(self.root,self.plan_path,self.digest,str(self.inspection))

    async def test_typed_recovery_preserves_original_unknown_and_never_replays_export(self):
        journal,original,before,active,session=self.retained();value=await self.recover(original,before)
        self.assertFalse(value['old_attempt_retry_allowed']);self.assertFalse(active.exists());self.assertFalse(session.exists())
        self.assertTrue((journal/'operation-0002.unknown.json').exists());self.assertFalse((journal/'operation-0002.verified.json').exists())

    async def test_changed_gallery_state_keeps_authority_and_does_not_restore(self):
        journal,original,before,active,session=self.retained();authority=(active.read_bytes(),session.read_bytes())
        with self.assertRaisesRegex(ValueError,'quiescent retained'):await self.recover(original,before,bad_current=True)
        self.assertEqual((active.read_bytes(),session.read_bytes()),authority)
        target=next(self.job.glob('native-official-gallery-recovery-*'));self.assertFalse((target/'restore.dispatched.json').exists())

    async def test_inexact_view_restoration_keeps_pending_authority(self):
        _,original,before,active,session=self.retained()
        with self.assertRaisesRegex(ValueError,'exact original'):await self.recover(original,before,bad_restore=True)
        self.assertTrue(active.exists());self.assertTrue(session.exists())

    async def test_unrelated_pending_authority_and_wrong_native_target_are_not_recoverable(self):
        journal,original,before,active,session=self.retained();obj=json.loads((journal/'operation-0002.prepared.json').read_text());obj['action']='safe_apply_drx';(journal/'operation-0002.prepared.json').write_text(json.dumps(obj))
        with patch.object(recovery,'OfficialMCP') as client,patch.object(recovery.os,'kill',side_effect=ProcessLookupError):
            with self.assertRaises(ValueError):await recovery.reconcile_gallery_export(self.root,self.plan_path,self.digest,str(self.inspection))
        client.assert_not_called();self.assertTrue(active.exists());self.assertTrue(session.exists())


if __name__=='__main__':unittest.main()
