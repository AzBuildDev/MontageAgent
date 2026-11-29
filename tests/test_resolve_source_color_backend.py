import ast
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

from scripts import resolve_source_color_backend as color
from scripts.resolve_production_actions import HELPERS,compile_production_action
from tests import test_resolve_timeline_backend as attachment_fixture


class SourceColorTests(unittest.IsolatedAsyncioTestCase):
    attach=attachment_fixture.TimelineAttachmentTests.attach
    def setUp(self):
        attachment_fixture.TimelineAttachmentTests.setUp(self)
        self.backend=color.OfficialSourceColorBackend(self.root,self.plan_path,self.digest)
        self.snapshot['source_color']={'timeline_settings':{'useCustomSettings':'0'},'media_properties':{
            m['id']:{'File Path':path,'Input Color Space':'fixture space','Input Gamma':'fixture gamma'}
            for path,m in self.backend.media.items()}}
        self.backend.metadata=copy.deepcopy(self.snapshot);self.backend.context=self.backend.expected_context
        self.backend._script=AsyncMock(return_value=(copy.deepcopy(self.snapshot),self.backend.expected_context,'fixed-template-sha'))

    async def test_snapshot_binds_all_source_paths_and_requests_native_color_fields_once(self):
        value=await self.backend._snapshot()
        self.assertEqual(len(value['source_color']['media_properties']),9)
        self.assertEqual(self.backend._script.await_args.args,('production','snapshot',{'full':True,'inspection':True,'source_color':True}))

    async def test_dci_observation_binds_native_ids_snapshot_and_geometry(self):
        row = self.backend.metadata['structure']['tracks']['video']['tracks'][0]['items'][0]
        params = {'track_type':'video', 'track_index':1, 'item_index':0, 'timeline_item_id':row['timeline_item_id'],
                  'media_pool_item_id':row['media_pool_item_id'], 'path':row['file_path']}
        self.backend.lease = object(); self.backend.client = object()
        self.backend._check_anchors = MagicMock(); self.backend._assert_live = MagicMock()
        self.backend._snapshot = AsyncMock(return_value=copy.deepcopy(self.backend.metadata))
        geometry = self.backend.metadata['inspection']['geometry'][row['timeline_item_id']]
        setting_keys = ('timelineResolutionWidth','timelineResolutionHeight','colorScienceMode','colorSpaceTimeline',
                        'colorSpaceOutput','separateColorSpaceAndGamma','isAutoColorManage','hdrMasteringOn',
                        'hdrDolbyControlsOn','hdr10PlusControlsOn')
        value = {'timeline_item_id':row['timeline_item_id'], 'media_pool_item_id':row['media_pool_item_id'],
                 'properties':{'File Path':row['file_path'], 'Resolution':'4096x2160','PAR':'1.0','Pixel Aspect Ratio':None},
                 'timeline_settings':self.backend.metadata['source_color']['timeline_settings'],
                 'project_settings':{k:self.backend.metadata['settings'].get(k) for k in setting_keys},
                 'geometry':{**geometry['transform'], **geometry['crop']}}
        self.backend._script = AsyncMock(return_value=(value, self.backend.expected_context, 'sha'))
        result = await self.backend.observe_dci_basis(params)
        self.assertEqual(result['properties']['Resolution'], '4096x2160')
        self.backend._script.return_value = ({**value, 'media_pool_item_id':'other'}, self.backend.expected_context, 'sha')
        with self.assertRaises(ValueError): await self.backend.observe_dci_basis(params)
        with self.assertRaises(ValueError): await self.backend.observe_dci_basis({**params, 'path':'/tmp/other.mov'})

    async def test_missing_clip_or_foreign_path_is_rejected_as_metadata_not_guessed(self):
        props=self.backend._script.return_value[0]['source_color']['media_properties'];identifier=next(iter(props))
        props[identifier]['File Path']='/unrelated/source.mov'
        with self.assertRaisesRegex(ValueError,'pinned source path'):await self.backend._snapshot()
        del props[identifier]
        with self.assertRaisesRegex(ValueError,'exact current'):await self.backend._snapshot()

    async def test_absent_color_tags_remain_absent_and_none_is_not_relabelled(self):
        value=self.backend._script.return_value[0]
        for props in value['source_color']['media_properties'].values():
            del props['Input Color Space'];props['Input Gamma']=None
        result=await self.backend._snapshot()
        self.assertTrue(all('Input Color Space' not in p and p['Input Gamma'] is None for p in result['source_color']['media_properties'].values()))

    async def test_unknown_properties_and_oversized_values_fail_closed(self):
        props=next(iter(self.backend._script.return_value[0]['source_color']['media_properties'].values()))
        props['GuessFromFilename']='forbidden'
        with self.assertRaises(ValueError):await self.backend._snapshot()
        del props['GuessFromFilename'];props['Input Gamma']='x'*4097
        with self.assertRaises(ValueError):await self.backend._snapshot()

    async def test_current_timeline_custom_setting_is_separate_from_project_settings(self):
        self.backend.metadata['settings']['useCustomSettings']='project-setting-only'
        value=await self.backend('timeline','get_setting',{'name':'useCustomSettings'})
        self.assertEqual(value,{'settings':'0'})
        project=await self.backend('project_manager','project_settings_snapshot')
        self.assertEqual(project['settings']['useCustomSettings'],'project-setting-only')
        project['settings']['useCustomSettings']='changed returned copy'
        self.assertEqual(self.backend.metadata['settings']['useCustomSettings'],'project-setting-only')
        self.backend._script.assert_not_called()

    async def test_media_getters_bind_to_current_video_item_and_return_detached_values(self):
        row=self.snapshot['structure']['tracks']['video']['tracks'][0]['items'][0]
        result=await self.backend('timeline_item','get_media_pool_item',{'track_type':'video','track_index':1,'item_index':0})
        self.assertEqual(result['id'],row['media_pool_item_id'])
        props=await self.backend('media_pool_item','get_clip_property',{'clip_id':result['id']})
        props['properties']['Input Gamma']='changed returned copy'
        self.assertNotEqual(self.backend.metadata['source_color']['media_properties'][result['id']]['Input Gamma'],'changed returned copy')
        self.backend._script.assert_not_called()

    async def test_foreign_clip_audio_track_and_outside_locator_are_rejected_without_native_reads(self):
        for tool,action,params in [('media_pool_item','get_clip_property',{'clip_id':'foreign'}),
            ('timeline_item','get_media_pool_item',{'track_type':'audio','track_index':1,'item_index':0}),
            ('timeline_item','get_media_pool_item',{'track_type':'video','track_index':1,'item_index':99})]:
            with self.subTest(tool=tool,params=params),self.assertRaises(ValueError):await self.backend(tool,action,params)
        self.backend._script.assert_not_called()

    async def test_metadata_reads_require_verified_context_and_do_not_grant_mutations(self):
        self.backend.context={'project_id':'different','timeline_id':'different'}
        with self.assertRaises(ValueError):await self.backend('project_manager','project_settings_snapshot')
        self.backend.context=self.backend.expected_context
        for tool,action,params in [('timeline','set_current',{'index':1}),('timeline','duplicate',{'name':'forbidden'}),
            ('timeline_item_color','safe_apply_drx',{})]:
            with self.assertRaises(ValueError):await self.backend(tool,action,params)
        self.backend._script.assert_not_called()

    def test_color_tag_drift_is_detected_before_any_clock_export(self):
        after=copy.deepcopy(self.snapshot);next(iter(after['source_color']['media_properties'].values()))['Input Gamma']='changed native tag'
        with self.assertRaisesRegex(ValueError,'changed after the inspection read'):
            self.backend._validate('timeline','export',{'format':'fcpxml','path':str(self.job/'live-source-clock-evidence'/('native-source-clock-'+'a'*32+'.fcpxml'))},after)

    def test_source_color_flags_are_closed_and_custom_setting_is_read_only(self):
        for params in [{'full':True,'source_color':True},{'full':True,'inspection':True,'source_color':1},
            {'full':False,'inspection':False,'source_color':True}]:
            with self.assertRaises(ValueError):compile_production_action('production','snapshot',params,self.backend.context)
        with self.assertRaises(ValueError):compile_production_action('project_manager','set_settings',{'settings':{'useCustomSettings':'0'},'restore':False},self.backend.context,preflight={})

    def test_native_snapshot_filters_properties_and_reads_actual_timeline_setting(self):
        node=next(n for n in ast.parse(HELPERS).body if isinstance(n,ast.FunctionDef) and n.name=='snapshot')
        scope={'context':lambda:{'project_id':'p','timeline_id':'t'},'rendering':lambda:False,'timelines':lambda:[],
            'inventory':lambda:{'clips':[{'id':'clip'}]},'structure':lambda t:{'tracks':{'video':{'tracks':[]}}},
            'p':SimpleNamespace(GetName=lambda:'project',GetUniqueId=lambda:'p',GetSetting=lambda:{'useCustomSettings':'1'}),
            't':SimpleNamespace(GetSetting=lambda name:'0' if name=='useCustomSettings' else '59.94'),
            'media':lambda identifier:SimpleNamespace(GetClipProperty=lambda:{'File Path':'/source.mov','Input Gamma':None,'Comment':'discarded'})}
        exec(compile(ast.Module(body=[node],type_ignores=[]),'<fixed-native-snapshot>','exec'),scope)
        value=scope['snapshot'](True,True,False,True)
        self.assertEqual(value['source_color'],{'timeline_settings':{'useCustomSettings':'0'},'media_properties':{'clip':{'File Path':'/source.mov','Input Gamma':None}}})
        self.assertEqual(value['settings']['useCustomSettings'],'1')

    def test_source_file_identity_change_is_detected_even_if_native_properties_match(self):
        path=next(iter(self.backend.sources));s=Path(path).stat()
        self.backend.source_stamps[path]=(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)
        Path(path).write_bytes(b'changed technical source fixture')
        with self.assertRaisesRegex(ValueError,'file identity changed'):self.backend._check_anchors()

    async def test_unknown_custom_setting_values_fail_without_conversion_or_fallback(self):
        self.backend._script.return_value[0]['source_color']['timeline_settings']['useCustomSettings']='guessed default'
        with self.assertRaisesRegex(ValueError,'exact current'):await self.backend._snapshot()


if __name__=='__main__':unittest.main()
