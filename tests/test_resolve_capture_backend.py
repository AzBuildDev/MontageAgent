import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_capture_backend as capture
from scripts.resolve_production_actions import ACTION, compile_production_action
from tests import test_resolve_timeline_backend as attachment_fixture


class TimecodeTests(unittest.TestCase):
    def test_non_drop_fractional_native_index_is_nominal_timecode(self):
        self.assertEqual(capture.frame_timecode(216000,59.94),'01:00:00:00')
        self.assertEqual(capture.frame_timecode(216359,59.94),'01:00:05:59')
        self.assertEqual(capture.frame_timecode(86400,23.976),'01:00:00:00')

    def test_drop_frame_minute_tenth_minute_and_hour_boundaries(self):
        for frame,fps,wanted in [(1799,29.97,'00:00:59;29'),(1800,29.97,'00:01:00;02'),
            (17982,29.97,'00:10:00;00'),(107892,29.97,'01:00:00;00'),
            (3600,59.94,'00:01:00;04'),(35964,59.94,'00:10:00;00'),(215784,59.94,'01:00:00;00')]:
            with self.subTest(frame=frame):self.assertEqual(capture.frame_timecode(frame,fps,drop=True),wanted)

    def test_invalid_or_wrapping_timecodes_rejected(self):
        for frame,fps,drop in [(True,60,False),(-1,60,False),(1.5,60,False),(1,True,False),
            (1,24,True),(1,60,1),(24*3600*60,60,False)]:
            with self.subTest(frame=frame,fps=fps),self.assertRaises(ValueError):capture.frame_timecode(frame,fps,drop=drop)

    def test_color_intent_explicitly_moves_exclusive_end_to_last_valid_frame(self):
        snapshot={'structure':{'start_frame':216000,'end_frame':217799,'start_timecode':'01:00:00:00'},
                  'inspection':{'timeline_frame_rate':59.94},'view':{'page':'edit','timecode':'01:00:29:59'}}
        self.assertEqual(capture.color_page_intent(snapshot),{'page':'color','timecode':'01:00:29:58'})
        snapshot['view']['timecode']='01:00:05:00'
        self.assertEqual(capture.color_page_intent(snapshot),{'page':'color'})


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    attach=attachment_fixture.TimelineAttachmentTests.attach
    def setUp(self):
        attachment_fixture.TimelineAttachmentTests.setUp(self)
        self.backend=capture.OfficialCaptureBackend(self.root,self.plan_path,self.digest)
        self.snapshot['view']={'page':'edit','timecode':'01:00:02:00'}
        self.backend.metadata=copy.deepcopy(self.snapshot)
        self.backend.context=self.backend.expected_context
        self.backend.original_view=copy.deepcopy(self.snapshot['view'])
        self.folder=self.job/('preview-'+'a'*32)/'frames';self.folder.mkdir(parents=True)
        row=self.snapshot['structure']['tracks']['video']['tracks'][0]['items'][0]
        self.row=row
        media=next(v for v in self.backend.media.values() if v['id']==row['media_pool_item_id'])
        start,end=row['source_start'],row['native_source_end'];duration=row['duration']
        self.candidate={'candidate_id':'preview-cut-1','timeline_item_id':row['timeline_item_id'],
            'track_index':1,'item_index':0,'media_pool_item_id':row['media_pool_item_id'],
            'record_start_frame':row['start'],'record_end_frame':row['end'],
            'source_start_frame':start,'source_end_frame':end,'frames':[
                {'index':i,'record_frame':row['start']+offset,
                 'expected_source_frame':start+(2*offset*(end-start)+duration)//(2*duration),
                 'source_time_seconds':(start+(2*offset*(end-start)+duration)//(2*duration))/float(media['fps'])}
                for i,offset in enumerate((0,duration//2,duration-1),1)]}
        self.params={'timeline_id':self.backend.work_id,'candidates':[self.candidate],'output_directory':str(self.folder)}

    def test_candidate_triplet_binds_exact_current_media_and_record_range(self):
        values,_,_=self.backend._candidates(self.params)
        self.assertEqual(values,[self.candidate])
        for field in ['timeline_item_id','media_pool_item_id','record_end_frame']:
            bad=copy.deepcopy(self.params);bad['candidates'][0][field]='changed'
            with self.subTest(field=field),self.assertRaises(ValueError):self.backend._candidates(bad)

    async def test_color_at_exclusive_end_is_rejected_before_native_dispatch(self):
        snapshot=self.backend.metadata
        end=snapshot['structure']['end_frame'];fps=snapshot['inspection']['timeline_frame_rate']
        snapshot['view']={'page':'color','timecode':capture.frame_timecode(end,fps)}
        with patch.object(self.backend, '_write') as write:
            with self.assertRaisesRegex(ValueError, 'exclusive end'):
                await self.backend._capture(self.params)
            write.assert_not_called()

    async def test_empty_capture_ack_is_reconciled_only_with_matching_files_and_two_exact_reads(self):
        from PIL import Image
        from scripts.resolve_official_mcp import OfficialProtocolError, tool_error_diagnostic
        before = self.backend.metadata
        before['settings'].update(timelineResolutionWidth='8', timelineResolutionHeight='6')
        path = self.folder / 'fixture.png'
        settle = self.folder / '.fixture-settle.png'
        params = {'track_type':'video','track_index':1,'item_index':0,'timeline_item_id':self.row['timeline_item_id'],
            'media_pool_item_id':self.row['media_pool_item_id'],'record_frame':self.row['start'],
            'timecode':'01:00:00:00','path':str(path),'settle_path':str(settle)}
        Image.new('RGB',(8,6),'red').save(path)
        settle.write_bytes(path.read_bytes())
        fault = OfficialProtocolError('empty native capture response', diagnostic=tool_error_diagnostic(''))
        self.backend.client = SimpleNamespace(_fixed_script=AsyncMock(side_effect=fault))
        with patch.object(self.backend,'_check_anchors'), patch.object(self.backend, '_snapshot', new_callable=AsyncMock,
                                                                      return_value=before) as snapshots:
            value,context,_ = await self.backend._script('timeline','capture_frame',params,preflight=before)
            self.assertEqual(value['acknowledgement']['basis'],'matching_pngs_and_two_native_readbacks')
            self.assertEqual(context,self.backend.context)
            self.backend.client._fixed_script.assert_awaited_once()
            self.assertEqual(snapshots.await_count,2)
            self.backend._verify('timeline','capture_frame',params,value,before,before)
            Image.new('RGB',(8,6),'blue').save(settle)
            with self.assertRaisesRegex(ValueError,'files disagree'):
                await self.backend._script('timeline','capture_frame',params,preflight=before)
            settle.write_bytes(path.read_bytes())
            moved=copy.deepcopy(before);moved['view']['timecode']='01:00:03:00'
            snapshots.side_effect=[before,moved]
            with self.assertRaisesRegex(ValueError,'restore the exact native view'):
                await self.backend._script('timeline','capture_frame',params,preflight=before)

    def test_wrong_source_projection_boolean_and_changed_frame_positions_rejected(self):
        for field,value in [('record_frame',self.row['end']),('expected_source_frame',123456),('index',True)]:
            bad=copy.deepcopy(self.params);bad['candidates'][0]['frames'][0][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.backend._candidates(bad)

    def test_capture_directory_cannot_be_aliased_or_leave_current_preview(self):
        bad=copy.deepcopy(self.params);bad['output_directory']=str(self.root)
        with self.assertRaises(ValueError):self.backend._candidates(bad)
        alias=self.job/('preview-'+'b'*32);alias.symlink_to(self.folder.parent,target_is_directory=True)
        bad['output_directory']=str(alias/'frames')
        with self.assertRaises(ValueError):self.backend._candidates(bad)

    def test_page_postcondition_allows_only_page_change_not_playhead_or_geometry(self):
        after=copy.deepcopy(self.snapshot);after['view']['page']='color'
        self.backend._verify('resolve_control','open_page',{'page':'color'},{'success':True,'page':'color'},self.snapshot,after)
        after['view']['timecode']='01:00:03:00'
        with self.assertRaisesRegex(ValueError,'page switch changed'):
            self.backend._verify('resolve_control','open_page',{'page':'color'},{'success':True,'page':'color'},self.snapshot,after)

    def test_color_exclusive_end_clamp_is_allowed_but_other_seek_is_not(self):
        before=copy.deepcopy(self.snapshot);fps=before['inspection']['timeline_frame_rate'];end=before['structure']['end_frame']
        before['view']['timecode']=capture.frame_timecode(end,fps)
        after=copy.deepcopy(before);after['view']={'page':'color','timecode':capture.frame_timecode(end-1,fps)}
        self.backend._verify('resolve_control','open_page',{'page':'color'},{'success':True,'page':'color'},before,after)
        after['view']['timecode']=capture.frame_timecode(end-2,fps)
        with self.assertRaises(ValueError):self.backend._verify('resolve_control','open_page',{'page':'color'},{'success':True,'page':'color'},before,after)

    def test_png_dimensions_and_byte_integrity_are_locally_verified(self):
        from PIL import Image
        path=self.folder/'fixture.png';Image.new('RGB',(16,8),(20,30,40)).save(path)
        proof=capture.png_artifact(path,(16,8));self.assertEqual(proof['width'],16)
        with self.assertRaises(ValueError):capture.png_artifact(path,(32,8))
        path.write_bytes(path.read_bytes()[:40])
        with self.assertRaises(Exception):capture.png_artifact(path,(16,8))

    def native_scope(self,*,fail_export=False,fail_restore=False):
        state={'tc':'01:00:02:00','exports':[],'seeks':[]}
        media=SimpleNamespace(GetUniqueId=lambda:'media')
        item=SimpleNamespace(GetUniqueId=lambda:'item',GetMediaPoolItem=lambda:media,
            GetStart=lambda:216000,GetEnd=lambda:216360)
        def seek(tc):
            state['seeks'].append(tc)
            if fail_restore and tc=='01:00:02:00':return False
            state['tc']=tc;return True
        def export(path):
            state['exports'].append(path)
            return not fail_export or len(state['exports'])!=2
        data={'track_type':'video','track_index':1,'item_index':0,'timeline_item_id':'item',
            'media_pool_item_id':'media','record_frame':216000,'timecode':'01:00:00:00',
            'path':'/output.png','settle_path':'/settle.png'}
        return state,{'data':data,'preflight':{'view':{'timecode':'01:00:02:00'}},
            'expected':{'project_id':'p','timeline_id':'t'},'context':lambda:{'project_id':'p','timeline_id':'t'},
            'integer':int,'locator':lambda:item,'resolve':SimpleNamespace(GetCurrentPage=lambda:'color'),
            'p':SimpleNamespace(ExportCurrentFrameAsStill=export),'t':SimpleNamespace(SetCurrentTimecode=seek,
                GetCurrentTimecode=lambda:state['tc'],GetCurrentVideoItem=lambda:item)}

    def test_native_export_settles_reseeks_and_restores_exact_original_playhead(self):
        state,scope=self.native_scope();exec(ACTION['timeline','capture_frame'].body,scope)
        self.assertEqual(state['exports'],['/settle.png','/output.png'])
        self.assertEqual(state['seeks'],['01:00:00:00','01:00:00:00','01:00:02:00'])
        self.assertEqual(state['tc'],'01:00:02:00')

    def test_failed_export_still_restores_but_failed_restoration_is_not_success(self):
        state,scope=self.native_scope(fail_export=True)
        with self.assertRaisesRegex(ValueError,'frame export failed'):exec(ACTION['timeline','capture_frame'].body,scope)
        self.assertEqual(state['tc'],'01:00:02:00')
        _,scope=self.native_scope(fail_restore=True)
        with self.assertRaisesRegex(ValueError,'restoration failed'):exec(ACTION['timeline','capture_frame'].body,scope)

    def test_frame_intent_and_output_no_overwrite_are_checked_before_dispatch(self):
        self.backend._candidates(self.params)
        self.snapshot['view']['page']='color';self.backend.metadata=copy.deepcopy(self.snapshot)
        params={'track_type':'video','track_index':1,'item_index':0,'timeline_item_id':self.row['timeline_item_id'],
            'media_pool_item_id':self.row['media_pool_item_id'],'record_frame':self.row['start'],'timecode':'01:00:00:00',
            'path':str(self.folder/'out.png'),'settle_path':str(self.folder/'settle.png')}
        self.backend.frame_intent=params
        self.backend._validate('timeline','capture_frame',params,self.snapshot)
        Path(params['path']).write_bytes(b'old image')
        with self.assertRaises(ValueError):self.backend._validate('timeline','capture_frame',params,self.snapshot)
        self.assertEqual(Path(params['path']).read_bytes(),b'old image')

    def test_capture_templates_require_closed_fields_and_explicit_full_view(self):
        for params in [{'full':True,'view':1},{'full':False,'view':True}]:
            with self.assertRaises(ValueError):compile_production_action('production','snapshot',params,self.backend.context)

    async def test_recovery_cannot_adopt_an_unrelated_pending_authority(self):
        from scripts import resolve_capture_recovery as recovery
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
        unrelated=self.root/'unrelated';unrelated.mkdir()
        active=self.root/'work'/ACTIVE_NATIVE_WRITE;session=self.root/'work'/OFFICIAL_NATIVE_SESSION
        active.write_text(json.dumps({'journal_directory':str(unrelated),'job_id':'other','plan_sha256':'b'*64}))
        session.write_text('{}')
        before=(active.read_bytes(),session.read_bytes())
        with patch.object(recovery,'OfficialMCP') as client:
            with self.assertRaisesRegex(ValueError,'not the exact capture task'):
                await recovery.reconcile_color_end_clamp(self.root,self.plan_path,self.digest)
        client.assert_not_called()
        self.assertEqual((active.read_bytes(),session.read_bytes()),before)

    def retained_clamp(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        from scripts.resolve_task_backend import OFFICIAL
        journal=self.job/'native-official-capture-retained';journal.mkdir()
        before=copy.deepcopy(self.snapshot)
        fps=before['inspection']['timeline_frame_rate'];end=before['structure']['end_frame']
        before['view']={'page':'edit','timecode':capture.frame_timecode(end,fps)}
        after=copy.deepcopy(before);after['view']={'page':'color','timecode':capture.frame_timecode(end-1,fps)}
        binding={'purpose':'capture_picture','backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':self.digest}
        prepared={**binding,'tool':'resolve_control','action':'open_page','params':{'page':'color'},
            'expected_context':self.backend.expected_context,'preflight':before}
        xml=self.job/'live-source-clock-evidence/recovery-fixture.fcpxml';xml.parent.mkdir(exist_ok=True);xml.write_bytes(b'<clock/>')
        records={'binding.json':binding,'operation-0002.prepared.json':prepared,
            'operation-0002.dispatched.json':prepared,'operation-0002.observed.json':{'value':{'success':True,'page':'color'},'snapshot':after},
            'operation-0002.unknown.json':{'status':'unknown'},'operation-0001.dispatched.json':{},
            'operation-0001.authority.json':{},'operation-0001.verified.json':{'status':'verified','tool':'timeline','action':'export',
                'artifact':{'format':'fcpxml','path':str(xml),'sha256':capture._sha(xml)}}}
        for name,value in records.items():(journal/name).write_text(json.dumps(value))
        authority={'journal_directory':str(journal),'job_id':self.job.name,'plan_sha256':self.digest,
            'expected_context':self.backend.expected_context,'operation_id':'operation-0002','owner_pid':99999999}
        active=self.root/'work'/ACTIVE_NATIVE_WRITE;session=self.root/'work'/OFFICIAL_NATIVE_SESSION
        for path in (active,session):path.write_text(json.dumps(authority))
        return journal,before,after,active,session,xml

    async def recovery_run(self,before,after,*,bad_current=False,bad_restore=False):
        from scripts import resolve_capture_recovery as recovery
        from unittest.mock import AsyncMock
        current=copy.deepcopy(after);restored=copy.deepcopy(before)
        if bad_current:current['structure']['end_frame']+=1
        if bad_restore:restored['view']['timecode']='00:00:00:00'
        client=AsyncMock()
        client._fixed_script.side_effect=[{'value':v,'context':self.backend.expected_context} for v in
            (current,after,{'success':True,'page':'edit'},restored)]
        client.__aenter__.return_value=client
        with patch.object(recovery,'OfficialMCP',return_value=client),patch.object(recovery.os,'kill',side_effect=ProcessLookupError):
            return await recovery.reconcile_color_end_clamp(self.root,self.plan_path,self.digest)

    async def test_exact_clamp_recovery_restores_view_but_keeps_original_unknown_quarantined(self):
        journal,before,after,active,session,_=self.retained_clamp()
        original=(journal/'operation-0002.unknown.json').read_bytes()
        value=await self.recovery_run(before,after)
        self.assertFalse(value['original_attempt_retry_allowed'])
        self.assertFalse(active.exists());self.assertFalse(session.exists())
        self.assertEqual((journal/'operation-0002.unknown.json').read_bytes(),original)
        self.assertFalse((journal/'operation-0002.verified.json').exists())
        self.assertTrue((journal/'operation-0002.reconciled-authority.json').exists())

    async def test_changed_current_snapshot_keeps_pending_authority_without_restoring(self):
        journal,before,after,active,session,_=self.retained_clamp()
        authority=(active.read_bytes(),session.read_bytes())
        with self.assertRaisesRegex(ValueError,'quiescent'):
            await self.recovery_run(before,after,bad_current=True)
        self.assertEqual((active.read_bytes(),session.read_bytes()),authority)
        self.assertFalse((journal/'view-only-reconciliation.json').exists())
        recovery=next(self.job.glob('native-official-view-recovery-*'))
        self.assertFalse((recovery/'restore.dispatched.json').exists())

    async def test_inexact_restoration_keeps_authority_and_original_failed_records(self):
        journal,before,after,active,session,_=self.retained_clamp()
        with self.assertRaisesRegex(ValueError,'exact original'):
            await self.recovery_run(before,after,bad_restore=True)
        self.assertTrue(active.exists());self.assertTrue(session.exists())
        self.assertTrue((journal/'operation-0002.unknown.json').exists())

    async def test_changed_clock_artifact_prevents_recovery_client_or_claim(self):
        from scripts import resolve_capture_recovery as recovery
        journal,before,after,active,session,xml=self.retained_clamp();xml.write_bytes(b'tampered')
        with patch.object(recovery,'OfficialMCP') as client,patch.object(recovery.os,'kill',side_effect=ProcessLookupError):
            with self.assertRaisesRegex(ValueError,'clock artifact changed'):
                await recovery.reconcile_color_end_clamp(self.root,self.plan_path,self.digest)
        client.assert_not_called();self.assertFalse((journal/'view-recovery-claim.json').exists())
        self.assertTrue(active.exists());self.assertTrue(session.exists())


if __name__=='__main__':unittest.main()
