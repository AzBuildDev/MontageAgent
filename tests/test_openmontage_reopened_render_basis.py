"""Exact-clock recovery rejects real edits despite noisy integer SDK getters."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from scripts import openmontage_native_history as native
from scripts import openmontage_preview as preview
from scripts.openmontage_effects import _parse_sequence
from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY


def candidate(start=30):
    return {'candidate_id': 'preview-cut-1', 'timeline_item_id': 'working-item', 'media_pool_item_id': 'media',
        'track_index': 1, 'item_index': 0, 'record_start_frame': 100, 'record_end_frame': 220,
        'source_start_frame': start, 'source_end_frame': start+120,
        'source_clock': {'format': SOURCE_CLOCK_POLICY['format'], 'source_start': '30', 'source_end': '150',
            'source_rate': '60000/1001', 'timeline_rate': '60000/1001', 'requested_source_end': 150,
            'native_getter_projection': {'timeline_item_id': 'working-item', 'source_start': start,
                'source_end': start+120, 'right_offset': 30}},
        'frames': [{'index': i+1, 'record_frame': 100+off, 'expected_source_frame': start+off,
            'source_time_seconds': (start+off)/59.94} for i,off in enumerate((0,60,119))]}


def original(start=30):
    return {'id': 'original', 'start_frame': 100, 'end_frame': 220, 'markers': {},
        'tracks': {'video': {'tracks': [{'index': 1, 'items': [{'timeline_item_id': 'original-item',
            'media_pool_item_id': 'media', 'file_path': '/synthetic.mov', 'file_exists': True,
            'source_start': start, 'source_end': start+120, 'start': 100, 'end': 220, 'duration': 120}]}]},
        'audio': {'tracks': []}}}


class ReopenedBasisPureTests(unittest.TestCase):
    def test_only_paired_getters_and_their_derived_frames_are_removed(self):
        self.assertTrue(native.exact_candidate_projections_match([candidate()], [candidate(29)]))
        self.assertEqual(candidate()['source_clock']['native_getter_projection']['source_start'], 30)
        changes = [lambda c:c['source_clock'].__setitem__('source_start','29'),
            lambda c:c['source_clock'].__setitem__('source_end','149'),
            lambda c:c['source_clock'].__setitem__('source_rate','60'),
            lambda c:c.__setitem__('media_pool_item_id','different'),
            lambda c:c.__setitem__('record_end_frame',219),
            lambda c:c.__setitem__('timeline_item_id','different'),
            lambda c:c['frames'][1].__setitem__('record_frame',161),
            lambda c:c['frames'][0].__setitem__('expected_source_frame',30),
            lambda c:c['frames'][0].__setitem__('source_time_seconds',float('nan')),
            lambda c:c['source_clock']['native_getter_projection'].__setitem__('right_offset',31),
            lambda c:c.pop('source_clock')]
        for change in changes:
            c=candidate(29);change(c)
            with self.subTest(change=change):self.assertFalse(native.exact_candidate_projections_match([candidate()],[c]))
        self.assertFalse(native.exact_candidate_projections_match([candidate()],[candidate(28)]))
        c=candidate(29);c['source_end_frame']=150
        self.assertFalse(native.exact_candidate_projections_match([candidate()],[c]))
        self.assertFalse(native.exact_candidate_projections_match([],[]))

    def test_original_snapshot_eligibility_keeps_audio_markers_identity_and_files(self):
        self.assertTrue(native.original_getter_projection_only(original(),original(29)))
        for change in [lambda o:o.__setitem__('markers',{'1':'new'}),
            lambda o:o['tracks']['audio'].__setitem__('tracks',[{'items':[{'id':'new'}]}]),
            lambda o:o['tracks']['video']['tracks'][0]['items'][0].__setitem__('file_path','/other.mov'),
            lambda o:o['tracks']['video']['tracks'][0]['items'][0].__setitem__('source_end',150),
            lambda o:o['tracks']['video']['tracks'][0]['items'][0].__setitem__('start',101)]:
            o=original(29);change(o);self.assertFalse(native.original_getter_projection_only(original(),o))

    def test_original_native_content_ignores_only_thumbnail_identity_and_save_time(self):
        xml='<Sm2SequenceContainer DbId="sequence"><DbSavedTime>1</DbSavedTime><VideoTrackVec><Element><Sm2TiTrack><Items><Element><Sm2TiVideoClip DbId="item"><In>30</In><pLmVerTable>grade</pLmVerTable><Thumbnail><BtThumnail DbId="cache"><FieldsBlob>pixels</FieldsBlob></BtThumnail></Thumbnail></Sm2TiVideoClip></Element></Items></Sm2TiTrack></Element></VideoTrackVec></Sm2SequenceContainer>'
        before=_parse_sequence(xml.encode())
        cache=_parse_sequence(xml.replace('>1<','>2<').replace('DbId="cache"','DbId="new"').encode())
        self.assertEqual(native.original_native_content(before),native.original_native_content(cache))
        for old,new in [('>30<','>29<'),('>grade<','>changed-grade<'),('>pixels<','>changed-pixels<'),('DbId="item"','DbId="other"')]:
            self.assertNotEqual(native.original_native_content(before),native.original_native_content(_parse_sequence(xml.replace(old,new).encode())))


class ReopenedBasisNativeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.job=Path(temp.name).resolve()/'openmontage-app-test';self.output=self.job/'final-test';self.output.mkdir(parents=True)
        self.receipt={'project':{'id':'project','name':'Synthetic'},'source_clock_validation':{'policy':deepcopy(SOURCE_CLOCK_POLICY)},
            'shots':[{'source_path':'/synthetic.mov'}]}
        item={'id':'working-item','name':'Synthetic','start':100,'end':220,'duration':120}
        self.before={'project':self.receipt['project'],'current':{'id':'working','start_frame':100,'end_frame':220},
            'candidates':[candidate()], 'geometry':[{'transform':{'RotationAngle':0},'crop':{}}],
            'video_probes':[{'item':item,'media':{'id':'media'}}], 'grades':[{'item':'public-graph'}],
            'audio':[], 'audio_sources':[], 'original':original(), 'project_settings':{},
            'timeline_settings':{'timelineFrameRate':'59.94'}}
        self.after=deepcopy(self.before);self.after.update(candidates=[candidate(29)],original=original(29))
        self.basis={k:deepcopy(self.before[k])for k in ('current','candidates','geometry','audio','original')}
        self.fresh=tuple(self.after[k]for k in ('current','candidates','geometry'))
        self.change_original=False;self.change_grade=False;self.calls=[]
        self.previous=self.output/'NativeProject.drp';self.archive(self.previous)
        sequence=native.bind_native_sequence(self.previous,self.receipt,self.before)
        self.checkpoint=self.output/'native-checkpoint.json'
        self.saved={'format':'openmontage-native-history-checkpoint-1','status':'native_export_verified_pending_recovery',
            'job_id':self.job.name,'plan_sha256':'sha','native_grade_effect_parameters_unchanged':True,
            'native_state':self.before,'project_export':str(self.previous),'export_size':self.previous.stat().st_size,
            'export_mtime_ns':self.previous.stat().st_mtime_ns,'sequence':sequence}
        self.checkpoint.write_text(json.dumps(self.saved));self.value={'render_basis':self.basis,'native_checkpoint_path':str(self.checkpoint),'output_path':str(self.output/'Film.mp4'),'audio_mode':'silent_picture'}

    def archive(self,path):
        with ZipFile(path,'w')as z:
            for name,identity in [('working','working-item'),('original','original-item')]:
                origin=29 if name=='original'and self.change_original else 30
                grade='different'if name=='working'and self.change_grade else 'opaque-grade'
                z.writestr(f'SeqContainer/{name}.xml',f'<Sm2SequenceContainer DbId="{name}"><VideoTrackVec><Element><Sm2TiTrack><Items><Element><Sm2TiVideoClip DbId="{identity}"><Start>100</Start><Duration>120</Duration><In>{origin}</In><MediaFilePath>/synthetic.mov</MediaFilePath><pLmVerTable>{grade}</pLmVerTable></Sm2TiVideoClip></Element></Items></Sm2TiTrack></Element></VideoTrackVec></Sm2SequenceContainer>')

    async def call(self,t,a,p=None):
        self.calls.append((t,a,p))
        if a=='export_project':self.archive(Path(p['path']));return{'success':True}
        if a=='get_track_enabled':return{'enabled':True}
        raise AssertionError('unexpected mutation: '+a)

    async def verify(self):
        with patch.object(native,'read_native_state',new=AsyncMock(side_effect=[self.after,self.after])):
            return await native.verify_reopened_render_basis(self.call,self.job,self.receipt,'sha',self.value,self.fresh,self.after['original'])

    async def test_actual_archive_proof_preserves_old_evidence_and_transfers_no_approval(self):
        old=self.previous.read_bytes(),self.checkpoint.read_bytes()
        result=await self.verify()
        self.assertEqual(result['status'],'exact_clocks_and_native_original_verified')
        self.assertFalse(result['approvals_transferred']);self.assertFalse(result['final_film'])
        self.assertEqual(old,(self.previous.read_bytes(),self.checkpoint.read_bytes()))
        self.assertEqual([a for _,a,_ in self.calls],['export_project'])

    async def test_real_original_trim_and_opaque_grade_changes_fail_despite_same_sdk_graph(self):
        for field in ['change_original','change_grade']:
            setattr(self,field,True)
            with self.assertRaisesRegex(ValueError,'native grades or original'):
                await self.verify()
            setattr(self,field,False)
        failures=list(self.output.glob('basis-reinspection-*/native-basis-proof.json'))
        self.assertEqual(len(failures),2)
        self.assertTrue(all(json.loads(p.read_text())['status']=='failed_requires_inspection'for p in failures))

    async def test_shared_library_album_refresh_requires_unchanged_native_grade_content(self):
        self.before['grades'][0]['gallery']={'power_grade_albums':[{'name':'Shared stills'}],
            'still_albums':[{'name':'Project stills'}]}
        self.after['grades'][0]['gallery']={'power_grade_albums':[],
            'still_albums':[{'name':'Project stills'}]}
        self.checkpoint.write_text(json.dumps(self.saved))
        self.assertEqual((await self.verify())['status'],'exact_clocks_and_native_original_verified')
        self.change_grade=True
        with self.assertRaisesRegex(ValueError,'native grades or original'):
            await self.verify()
        self.change_grade=False
        self.after['grades'][0]['gallery']['still_albums']=[]
        before_exports=len(self.calls)
        with self.assertRaisesRegex(ValueError,'native state changed'):
            await self.verify()
        self.assertEqual(len(self.calls),before_exports)

    async def test_unbound_checkpoint_or_changed_exact_clock_cannot_export(self):
        self.after['candidates'][0]['source_clock']['source_start']='29'
        with self.assertRaisesRegex(ValueError,'picture, audio'):
            await self.verify()
        self.after['candidates']=[candidate(29)];self.fresh=tuple(self.after[k]for k in ('current','candidates','geometry'))
        self.saved['plan_sha256']='other';self.checkpoint.write_text(json.dumps(self.saved))
        with self.assertRaisesRegex(ValueError,'saved native checkpoint'):
            await self.verify()
        self.assertEqual(self.calls,[])

    async def test_final_verifier_uses_proof_only_when_snapshots_differ(self):
        with (patch.object(preview,'inspect_live',new=AsyncMock(return_value=self.fresh)),
              patch('scripts.openmontage_audio.source_snapshot',new=AsyncMock(return_value=self.after['original'])),
              patch.object(preview,'final_audio_binding',new=AsyncMock(return_value=[])),
              patch.object(native,'verify_reopened_render_basis',new=AsyncMock(return_value={'receipt_path':'proof'}))as proof):
            await preview.verify_render_basis(self.call,self.job,self.receipt,'sha',self.value)
        self.assertEqual(proof.await_count,1);self.assertEqual(self.value['native_basis_reinspection'],{'receipt_path':'proof'})
        fresh=tuple(self.before[k]for k in ('current','candidates','geometry'))
        with (patch.object(preview,'inspect_live',new=AsyncMock(return_value=fresh)),
              patch('scripts.openmontage_audio.source_snapshot',new=AsyncMock(return_value=self.before['original'])),
              patch.object(preview,'final_audio_binding',new=AsyncMock(return_value=[])),
              patch.object(native,'verify_reopened_render_basis',new=AsyncMock(side_effect=AssertionError('unexpected export')))):
            await preview.verify_render_basis(self.call,self.job,self.receipt,'sha',self.value)
