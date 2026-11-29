import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace, MethodType
import unittest
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

from scripts import resolve_production_actions as actions
from scripts import resolve_production_backend as backend
from scripts import resolve_internal_transport as transport
from scripts.resolve_internal_instance import host_instance, ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_task_backend import OFFICIAL, bind_new_job, guard_bridge_command
from scripts.openmontage_resolve import plan_sha256


class ActionTests(unittest.TestCase):
    context = {'project_id': 'project', 'timeline_id': 'timeline'}

    def test_drp_identity_must_match_current_project_not_only_a_valid_zip(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'project.drp'
            with zipfile.ZipFile(path,'w') as archive:
                archive.writestr('project.xml','<?xml version="1.0"?><SM_Project DbId="native-current">\n<FieldsBlob>'+'a'*300+'\x00</FieldsBlob></SM_Project>')
            # Later binary/control payloads do not prevent bounded root proof.
            self.assertEqual(backend._drp_artifact(path,'native-current')['project_id'],'native-current')
            with self.assertRaisesRegex(ValueError,'project identity differs'):
                backend._drp_artifact(path,'same-display-name-other-native-project')

    def test_business_and_frame_range_code_changes_invalidate_execution_pin(self):
        required = {'scripts/openmontage_resolve.py', 'scripts/direct_v2_resolve.py', 'scripts/openmontage_style.py',
                    'scripts/resolve_delivery_backend.py', 'scripts/resolve_recovered_delivery_backend.py'}
        self.assertTrue(required <= set(transport.CLIENT_CODE_FILES))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in transport.CLIENT_CODE_FILES:
                path = root / name; path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('fixture for ' + name)
            with patch.object(transport, '__file__', str(root/'scripts/resolve_internal_transport.py')):
                original = transport.client_code_sha256()
                for name in required:
                    path = root/name; before = path.read_bytes()
                    path.write_bytes(before + b'\nchanged range or business validation')
                    self.assertNotEqual(transport.client_code_sha256(), original)
                    path.write_bytes(before)
                    self.assertEqual(transport.client_code_sha256(), original)

    def test_closed_shapes_nonfinite_bool_frames_and_missing_preflight_rejected(self):
        cases = [('run_script', 'execute', {'script': 'x'}),
                 ('timeline', 'get_current', {'extra': 1}),
                 ('timeline', 'set_current', {'index': True}),
                 ('timeline_item', 'get_unique_id', {'track_type': 'video', 'track_index': 1, 'item_index': -1}),
                 ('project_manager', 'safe_set_project_settings', {'settings': {'gain': '2'}, 'restore': False}),
                 ('project_manager', 'safe_set_project_settings', {'settings': {'timelineFrameRate': '60'}, 'restore': True})]
        for tool, action, params in cases:
            with self.subTest(action=action), self.assertRaises((ValueError, TypeError)):
                actions.compile_production_action(tool, action, params, self.context, preflight={})
        with self.assertRaisesRegex(ValueError, 'preflight'):
            actions.compile_production_action('timeline', 'set_current', {'index': 1}, self.context)
        row = {'media_pool_item_id': 'm', 'start_frame': 0, 'end_frame': 12,
               'record_frame': 0, 'track_index': 1, 'media_type': 1}
        for bad in [True, -1, float('nan'), 1.5]:
            with self.assertRaises(ValueError):
                actions.compile_production_action('media_pool', 'append_to_timeline',
                    {'clip_infos': [{**row, 'end_frame': bad}]}, self.context, preflight={})

    def test_all_templates_compile_and_parameters_remain_data(self):
        for (tool, action), spec in actions.ACTION.items():
            params = {key: 'x' for key in spec.required}
            params.update({k: v for k,v in {'full': True, 'index': 1, 'track_type': 'video', 'track_index': 1,
                'expected_version': {'versionName':'Version 1','versionType':0},
                'expected_nodes':3, 'expected_count': 0, 'end_frame': 24, 'expected_fps': 24.0,
                'output_directory': '/tmp/output', 'fps': 24.0, 'with_audio': False,
                'start': 0, 'end': 24,
                'page': 'color', 'timecode': '01:00:00:00', 'record_frame': 216000, 'max_nodes': 64,
                'item_index': 0, 'restore': False, 'with_stills_and_luts': False, 'if_exists': 'fail',
                'format': 'fcpxml', 'paths': ["/Volumes/素材/'; raise Exception('injection') #.mp4"],
                'settings': {'timelineFrameRate': '60'}, 'clip_infos': [{'media_pool_item_id': 'm',
                'start_frame': 0, 'end_frame': 12, 'record_frame': 0, 'track_index': 1, 'media_type': 1}]}.items() if k in params})
            if tool == 'timeline' and action == 'get_setting': params['name'] = 'timelineFrameRate'
            if (tool, action) == ('timeline_item', 'dci_basis_observation'): params['path'] = '/tmp/source.mov'
            if 'bound_job' in params:
                params['bound_job'] = {'JobId':'x', 'TargetDir':'/tmp/output', 'OutputFilename':'Film.mp4',
                    'TimelineName':'timeline', 'RenderMode':'Single clip', 'MarkIn':0, 'MarkOut':23,
                    'IsExportVideo':True, 'IsExportAudio':False, 'FormatWidth':1920, 'FormatHeight':1080,
                    'FrameRate':'24', 'VideoCodec':'H.264', 'VideoFormat':'MP4'}
                if action.startswith('hdr_review_'):
                    params['bound_job']['OutputFilename'] = 'PQ-Technical-Review.mov'
            if 'directory_identity' in params: params['directory_identity'] = {'device':1, 'inode':1}
            _, script, _ = actions.compile_production_action(tool, action, params, self.context,
                preflight={} if spec.writes else None)
            compile(script, '<fixed-native-template>', 'exec')

    def native_scope(self):
        props = {'File Path': '/source.mp4', 'FPS': 60.0, 'Frames': 100}
        source = SimpleNamespace(GetUniqueId=lambda: 'media', GetName=lambda: 'same name',
            GetClipProperty=lambda key=None: props if key is None else props[key])
        tl_media = SimpleNamespace(GetUniqueId=lambda: 'timeline-media', GetName=lambda: 'same name',
            GetClipProperty=lambda key=None: {})
        timeline = SimpleNamespace(GetName=lambda: 'same name', GetUniqueId=lambda: 'timeline',
            GetMediaPoolItem=lambda: tl_media, GetStartFrame=lambda: 216000)
        folder = SimpleNamespace(GetClipList=lambda: [source, tl_media], GetSubFolderList=lambda: [])
        pool = SimpleNamespace(GetRootFolder=lambda: folder, GetUniqueId=lambda: 'pool')
        project = SimpleNamespace(GetUniqueId=lambda: 'project', GetCurrentTimeline=lambda: timeline,
            GetTimelineCount=lambda: 1, GetTimelineByIndex=lambda index: timeline, GetMediaPool=lambda: pool)
        manager = SimpleNamespace(GetCurrentDatabase=lambda: {'DbType': 'Disk'}, GetCurrentProject=lambda: project)
        resolve = SimpleNamespace(GetProjectManager=lambda: manager)
        scope = {'resolve': resolve, 'expected': self.context, 'data': {}}
        exec('import json\n' + actions.HELPERS, scope)
        return scope, source, timeline

    def test_inventory_excludes_proven_timeline_ids_not_same_named_real_media(self):
        scope, _, _ = self.native_scope()
        value = scope['inventory']()
        self.assertEqual([r['id'] for r in value['clips']], ['media'])
        self.assertEqual(value['clips'][0]['file_path'], '/source.mp4')

    def test_positioned_append_preserves_exclusive_source_end_and_absolute_record_origin(self):
        scope, source, timeline = self.native_scope()
        row = {'media_pool_item_id': 'media', 'start_frame': 5, 'end_frame': 15,
               'record_frame': 30, 'track_index': 1, 'media_type': 1}
        self.assertEqual(scope['positioned']([row], timeline), [{'mediaPoolItem': source,
            'startFrame': 5, 'endFrame': 15, 'recordFrame': 216030, 'trackIndex': 1, 'mediaType': 1}])


class AuthorityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.job = self.root / 'work/openmontage-app-fixture'; self.job.mkdir(parents=True)
        self.binary = self.root / 'ResolveMCP'; self.binary.write_bytes(b'official-test-pin')
        patcher = patch.object(backend, 'OFFICIAL_BINARY', self.binary); patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(transport, 'client_code_sha256', return_value='c'*64); patcher.start(); self.addCleanup(patcher.stop)
        shots = []
        self.media = {}
        for name in ['a', 'b']:
            path = self.root / (name+'.mp4'); path.write_bytes(name.encode())
            shots.append({'source_path': str(path), 'source_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                'source_in_seconds': 0, 'source_out_seconds': .5})
            self.media[str(path)] = {'id': name, 'name': name, 'file_path': str(path), 'fps': 60.0, 'frames': 100}
        plan = {'format': 'openmontage-resolve-assembly-1', 'resolve_backend': OFFICIAL, 'shots': shots}
        plan['plan_sha256'] = plan_sha256(plan)
        self.path = self.job / 'assembly-plan.json'; self.path.write_text(json.dumps(plan))
        bind_new_job(self.root, str(self.path), plan['plan_sha256'])
        self.backend = backend.OfficialProductionBackend(self.root, str(self.path), plan['plan_sha256'])
        self.backend.directory.mkdir(mode=0o700)
        self.backend.binding = {'client_code_sha256': 'c'*64,
            'official_binary_sha256': hashlib.sha256(self.binary.read_bytes()).hexdigest()}
        backend._event(self.backend.directory/'binding.json', self.backend.binding)
        self.backend.context = {'project_id': 'owned', 'timeline_id': 'work'}
        self.backend.owned_project_id='owned'; self.backend.source_id='source'; self.backend.work_id='work'
        self.backend.media = self.media
        self.before = self.snapshot([self.item('first', 'a', 216000, 216030)])
        self.after = self.snapshot([self.item('first', 'a', 216000, 216030), self.item('second', 'b', 216030, 216060)])
        self.params = {'clip_infos': [self.backend._expected_clip(shots[1], 30)]}
        self.result = {'success': True, 'count': 1, 'items': [{'timeline_item_id': 'second', 'name': 'b'}]}
        self.backend._snapshot = AsyncMock(side_effect=[self.before, self.after])
        self.backend._script = AsyncMock(return_value=(self.result, self.backend.context, 'd'*64))

    def test_dolby_assembly_rejects_sdr_and_import_before_exact_pq_setup(self):
        from scripts.resolve_official_actions import HDR_PROBE_SETTINGS
        self.backend.plan['finishing_intent'] = {'delivery':'dolby_vision'}
        self.backend.context = {'project_id':'owned','timeline_id':None}
        self.backend.media = {}
        snapshot = {**self.before,'context':self.backend.context,'structure':None,'timelines':[],
                    'inventory':{'media_pool_id':'pool','clips':[]},'settings':{}}
        options = {'restore':False,'require_empty_project':True,'expected_project_id':'owned'}
        set_tool = ('project_manager','safe_set_project_settings')
        self.backend._validate(*set_tool,{'settings':{'colorScienceMode':'davinciYRGB'},**options},snapshot)
        with self.assertRaisesRegex(ValueError,'setup order'):
            self.backend._validate(*set_tool,{'settings':{'hdrDolbyVersion':'4.0'},**options},snapshot)
        import_params = {'paths':list(self.backend.sources)}
        with self.assertRaisesRegex(ValueError,'verified PQ'):
            self.backend._validate('media_pool','safe_import_media',import_params,snapshot)
        snapshot['settings'] = dict(HDR_PROBE_SETTINGS)
        with self.assertRaisesRegex(ValueError,'approved technical target'):
            self.backend._validate(*set_tool,{'settings':{'colorSpaceOutput':'Rec.709 Gamma 2.4'},**options},snapshot)
        self.backend._validate('media_pool','safe_import_media',import_params,snapshot)

    def test_timeline_rate_uses_plan_preference_before_creating_a_timeline(self):
        tool = ("project_manager", "safe_set_project_settings")
        self.backend.context = {"project_id": "owned", "timeline_id": None}
        before = {**self.before, "context": self.backend.context, "structure": None, "timelines": []}
        self.backend.plan["finishing_intent"] = {"delivery": "sdr", "timeline_frame_rate": "25"}
        params = {"settings": {"timelineFrameRate": "25"}, "restore": False}
        self.backend._validate(*tool, params, before)
        after = {**before, "settings": {"timelineFrameRate": "25.0"}}
        self.backend._verify(*tool, params, {"success": True}, before, after)
        with self.assertRaisesRegex(ValueError, "approved plan preference"):
            self.backend._validate(*tool, {"settings": {"timelineFrameRate": "30"}, "restore": False}, before)
        self.backend.context = self.before["context"]
        with self.assertRaisesRegex(ValueError, "after timeline creation"):
            self.backend._validate(*tool, params, self.before)

    def item(self, native_id, media, start, end):
        return {'timeline_item_id': native_id, 'name': media, 'track_type': 'video', 'track_index': 1,
            'item_index': 0 if media=='a' else 1, 'start': start, 'end': end, 'duration': end-start,
            'source_start': 0, 'source_end': 30, 'native_source_end': 30, 'right_offset': 70,
            'media_pool_item_id': media, 'media_pool_item_name': media, 'file_path': str(self.root/(media+'.mp4'))}

    def snapshot(self, items):
        return {'context': {'project_id':'owned','timeline_id':'work'}, 'project': {'name':self.backend.project_name,'id':'owned'},
            'rendering': False,
            'timelines':[{'id':'source','name':'OpenMontage Source','index':1},{'id':'work','name':'OpenMontage Assembly','index':2}],
            'settings': {'timelineFrameRate': '60.0'}, 'inventory': {'media_pool_id':'pool','clips':copy.deepcopy(list(self.media.values()))},
            'structure': {'id':'work','name':'OpenMontage Assembly','start_frame':216000,'end_frame':items[-1]['end'],
                'tracks':{'video':{'track_count':1,'tracks':[{'track_index':1,'items':items}]}},'item_count':len(items)}}

    async def write(self):
        return await self.backend._write('media_pool', 'append_to_timeline', self.params)

    async def test_intent_and_global_authority_precede_native_dispatch(self):
        async def script(*args, **kwargs):
            self.assertTrue((self.backend.directory/'operation-0001.dispatched.json').is_file())
            self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).is_file())
            return self.result, self.backend.context, 'd'*64
        self.backend._script.side_effect = script
        result = await self.write()
        self.assertEqual(result, self.result)
        self.assertTrue((self.backend.directory/'operation-0001.verified.json').is_file())
        self.assertTrue((self.backend.directory/'operation-0001.authority.json').is_file())
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        self.assertEqual(self.backend.cursor,2)

    async def test_wrong_planned_record_or_media_rejects_before_any_dispatch(self):
        self.params['clip_infos'][0]['record_frame'] = 31
        with self.assertRaisesRegex(ValueError,'differs'): await self.write()
        self.backend._script.assert_not_awaited()
        self.assertFalse(list(self.backend.directory.glob('*.dispatched.json')))
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_running_or_unverified_render_rejects_before_dispatch(self):
        for value in [True, None, 0, 'false']:
            self.before['rendering'] = value
            self.backend._snapshot = AsyncMock(return_value=self.before)
            with self.subTest(rendering=value), self.assertRaisesRegex(ValueError,'render is running or unverified'):
                await self.write()
        self.backend._script.assert_not_awaited()
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_render_started_during_append_retains_unknown_authority(self):
        self.after['rendering'] = True
        with self.assertRaisesRegex(ValueError,'render started'): await self.write()
        self.assertTrue(self.backend.unknown)
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_lost_response_blocks_same_task_and_other_hosts_and_bridge_writes(self):
        self.backend._script.side_effect = asyncio.TimeoutError()
        with self.assertRaises(asyncio.TimeoutError): await self.write()
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        with self.assertRaisesRegex(ValueError,'no retry'): await self.write()
        with self.assertRaisesRegex(ValueError,'结果待核对'):
            with host_instance(self.root): pass
        with self.assertRaises(ValueError): guard_bridge_command(self.root,'execute_openmontage_edit',{})
        guard_bridge_command(self.root,'inspect_resolve_connection',{})
        self.assertEqual(self.backend._script.await_count,1)

    async def test_unknown_write_retains_redacted_protocol_reason_and_still_blocks_replay(self):
        from scripts.resolve_official_mcp import OfficialProtocolError,tool_error_diagnostic
        diagnostic=tool_error_diagnostic('ValueError: native frame export failed; credential=test-only /private/source')
        self.backend._script.side_effect=OfficialProtocolError('private message',diagnostic=diagnostic)
        with self.assertRaises(OfficialProtocolError):await self.write()
        records=list(self.backend.directory.glob('*.unknown.json'));self.assertEqual(len(records),1)
        record=json.loads(records[0].read_text())
        self.assertEqual(record['failure']['diagnostic']['reported_fixed_assertion'],'capture_export_failed')
        self.assertEqual(record['status'],'unknown');self.assertFalse(record['automatic_retry_allowed'])
        self.assertNotIn('private',json.dumps(record));self.assertNotIn('test-only',json.dumps(record))
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists());self.assertTrue(self.backend.unknown)
        with self.assertRaises(ValueError):guard_bridge_command(self.root,'execute_openmontage_edit',{})
        self.assertEqual(self.backend._script.await_count,1)

    def empty_official_error(self):
        from scripts.resolve_official_mcp import OfficialProtocolError,tool_error_diagnostic
        return OfficialProtocolError('official tool rejected operation',diagnostic=tool_error_diagnostic(''))

    def empty_assembly_snapshot(self):
        self.backend.context = {'project_id': 'owned', 'timeline_id': None}
        self.backend.media = {}
        return {**self.before, 'context': self.backend.context, 'timelines': [], 'structure': None,
                'inventory': {'media_pool_id': 'pool', 'clips': []},
                'settings': {'colorSpaceTimeline': 'Rec.709 (Scene)', 'other': 'original'}}

    async def test_applied_settings_with_empty_sdk_reply_reconcile_without_replay(self):
        before = self.empty_assembly_snapshot()
        params = {'settings': {'colorSpaceTimeline': 'Rec.709 Gamma 2.4'}, 'restore': False}
        after = {**before, 'settings': {**before['settings'], **params['settings']}}
        self.backend._snapshot.side_effect = [before, after, copy.deepcopy(after)]
        self.backend._script.side_effect = self.empty_official_error()
        result = await self.backend._write('project_manager', 'safe_set_project_settings', params)
        self.assertEqual(result['acknowledgement']['basis'], 'two_exact_native_readbacks')
        self.assertNotIn('write', result['results']['colorSpaceTimeline'])
        self.backend._script.assert_awaited_once()
        self.assertTrue((self.backend.directory/'operation-0001.reconciled.json').is_file())
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_applied_import_after_sdk_timeout_reconciles_plan_order_without_replay(self):
        from scripts.resolve_official_mcp import OfficialProtocolError, tool_error_diagnostic
        before = self.empty_assembly_snapshot()
        rows = list(reversed(self.media.values()))
        after = {**before, 'inventory': {**before['inventory'], 'clips': rows}}
        self.backend._snapshot.side_effect = [before, after, copy.deepcopy(after)]
        self.backend._script.side_effect = OfficialProtocolError('official tool rejected operation',
            diagnostic=tool_error_diagnostic('sandbox timed out'))
        params = {'paths': list(self.backend.sources)}
        result = await self.backend._write('media_pool', 'safe_import_media', params)
        self.assertEqual([row['file_path'] for row in result['clips']], params['paths'])
        self.assertEqual(self.backend.media, self.media)
        self.backend._script.assert_awaited_once()

    async def test_lost_setup_reply_with_unrelated_setting_change_preserves_unknown(self):
        before = self.empty_assembly_snapshot()
        params = {'settings': {'colorSpaceTimeline': 'Rec.709 Gamma 2.4'}, 'restore': False}
        after = {**before, 'settings': {'other': 'changed', **params['settings']}}
        self.backend._snapshot.side_effect = [before, after, copy.deepcopy(after)]
        self.backend._script.side_effect = self.empty_official_error()
        with self.assertRaisesRegex(ValueError, '计划之外'):
            await self.backend._write('project_manager', 'safe_set_project_settings', params)
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).is_file())
        self.assertFalse((self.backend.directory/'operation-0001.verified.json').exists())
        self.backend._script.assert_awaited_once()

    async def test_initial_context_empty_sdk_read_retries_same_getter_once(self):
        clean={'identity':{'project_id':'owned','timeline_id':'work'},'database_type':'Disk','resolve_version':'21.1.0.14'}
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=[self.empty_official_error(),clean]))
        actual=await self.backend._initial_connection_context()
        self.assertEqual(actual,clean)
        calls=self.backend.client._fixed_script.await_args_list
        self.assertEqual(len(calls),2);self.assertEqual(calls[0],calls[1])
        self.assertNotIn('launch_resolve',calls[0].args[0])
        self.assertEqual(self.backend.context,{'project_id':'owned','timeline_id':'work'})
        failed=json.loads((self.backend.directory/'readonly-retry-0001.failed.json').read_text())
        self.assertEqual((failed['tool'],failed['action']),('connection','context'))
        self.assertEqual(failed['maximum_read_attempts'],2)
        result=json.loads((self.backend.directory/'readonly-retry-0001.result.json').read_text())
        self.assertEqual(result['status'],'read_response_returned_requires_caller_validation')
        self.assertFalse(result['automatic_write_retry_allowed'])
        self.assertFalse(list(self.backend.directory.glob('operation-*.dispatched.json')))

    async def test_initial_context_clean_first_read_is_not_repeated(self):
        clean={'identity':{'project_id':'owned','timeline_id':'work'},'database_type':'Disk','resolve_version':'21.1.0.14'}
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(return_value=clean))
        self.assertEqual(await self.backend._initial_connection_context(),clean)
        self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertFalse(list(self.backend.directory.glob('readonly-retry-*')))

    async def test_initial_context_persistent_empty_error_stops_after_two_reads(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.empty_official_error()))
        with self.assertRaises(OfficialProtocolError):await self.backend._initial_connection_context()
        self.assertEqual(self.backend.client._fixed_script.await_count,2)
        result=json.loads((self.backend.directory/'readonly-retry-0001.result.json').read_text())
        self.assertEqual(result['status'],'read_retry_failed')
        self.assertFalse(self.backend.unknown)
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_initial_context_other_errors_and_malformed_diagnostic_do_not_retry(self):
        from scripts.resolve_official_mcp import OfficialProtocolError,tool_error_diagnostic
        malformed=self.empty_official_error();malformed.diagnostic['reason']={'raw':'private'}
        for error in [OfficialProtocolError('rejected',diagnostic=tool_error_diagnostic('ValueError: other')),
                      malformed,TimeoutError(),asyncio.CancelledError(),OfficialProtocolError('invalid JSON')]:
            with self.subTest(error=type(error).__name__):
                self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=error))
                with self.assertRaises(type(error)):await self.backend._initial_connection_context()
                self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertFalse(list(self.backend.directory.glob('readonly-retry-*')))

    async def test_initial_context_second_read_timeout_or_cancellation_stops_and_records(self):
        for error,kind in [(TimeoutError(),'timeout'),(asyncio.CancelledError(),'interrupted')]:
            self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=[self.empty_official_error(),error]))
            with self.assertRaises(type(error)):await self.backend._initial_connection_context()
            self.assertEqual(self.backend.client._fixed_script.await_count,2)
            path=self.backend.directory/f'readonly-retry-{self.backend.read_retry_sequence:04d}.result.json'
            result=json.loads(path.read_text())
            self.assertEqual(result['status'],'read_retry_failed')
            self.assertEqual(result['failure']['kind'],kind)
            self.assertFalse(result['automatic_write_retry_allowed'])
        self.assertFalse(list(self.backend.directory.glob('operation-*.dispatched.json')))

    async def test_initial_context_cannot_retry_if_failure_record_cannot_be_created(self):
        record=self.backend.directory/'readonly-retry-0001.failed.json'
        record.write_text('retained')
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.empty_official_error()))
        with self.assertRaises(FileExistsError):await self.backend._initial_connection_context()
        self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertEqual(record.read_text(),'retained')

    async def test_initial_context_foreign_retry_response_is_not_readiness_or_context_assignment(self):
        from scripts.resolve_timeline_backend import OfficialTimelineBackend
        foreign={'identity':{'project_id':'foreign','timeline_id':'foreign-timeline'},
                 'database_type':'Disk','resolve_version':'21.1.0.14'}
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=[self.empty_official_error(),foreign]))
        actual=await self.backend._initial_connection_context()
        self.assertEqual(self.backend.context,{'project_id':'owned','timeline_id':'work'})
        guard=SimpleNamespace(_check_scope=lambda value:None,expected_context=self.backend.context,baseline={})
        with self.assertRaisesRegex(ValueError,'differs from accepted assembly'):
            OfficialTimelineBackend._assert_live(guard,{'context':actual['identity'],'rendering':False})
        self.assertFalse((self.backend.directory/'initial-native-context.json').exists())

    async def test_launch_context_retry_does_not_repeat_launch_or_status(self):
        clean={'identity':{'project_id':'owned','timeline_id':'work'},'database_type':'Disk','resolve_version':'21.1.0.14'}
        self.backend.context=None
        self.backend.client=SimpleNamespace(request=AsyncMock(side_effect=[{},
            {'content':[{'type':'text','text':'{"running":true,"version":"21.1"}'}]}]),
            _fixed_script=AsyncMock(side_effect=[self.empty_official_error(),clean]))
        self.assertEqual(await self.backend('resolve_control','launch'),{'success':True})
        self.assertEqual([c.args[1]['name'] for c in self.backend.client.request.await_args_list],
                         ['launch_resolve','get_resolve_status'])
        self.assertEqual(self.backend.client._fixed_script.await_count,2)
        self.assertEqual(self.backend.context,{'project_id':'owned','timeline_id':'work'})

    async def test_one_empty_sdk_read_error_retries_same_fixed_read_once(self):
        clean={'value':{'id':'work'},'context':self.backend.context}
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=[self.empty_official_error(),clean]))
        value,context,sha=await backend.OfficialProductionBackend._script(self.backend,'timeline','get_current',{})
        self.assertEqual(value,clean['value']);self.assertEqual(context,self.backend.context)
        calls=self.backend.client._fixed_script.await_args_list;self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1])
        proof=json.loads((self.backend.directory/'readonly-retry-0001.failed.json').read_text())
        self.assertEqual(proof['template_sha256'],sha);self.assertEqual(proof['maximum_read_attempts'],2)
        self.assertFalse(proof['automatic_write_retry_allowed'])
        result=json.loads((self.backend.directory/'readonly-retry-0001.result.json').read_text())
        self.assertEqual(result['status'],'read_response_returned_requires_caller_validation')
        self.assertFalse(self.backend.unknown);self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_persistent_empty_sdk_read_error_exhausts_two_attempts_without_write(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.empty_official_error()))
        with self.assertRaises(OfficialProtocolError):await backend.OfficialProductionBackend._script(self.backend,'timeline','get_current',{})
        self.assertEqual(self.backend.client._fixed_script.await_count,2)
        result=json.loads((self.backend.directory/'readonly-retry-0001.result.json').read_text())
        self.assertEqual(result['status'],'read_retry_failed');self.assertFalse(self.backend.unknown)
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_nonempty_sdk_read_error_does_not_retry(self):
        from scripts.resolve_official_mcp import OfficialProtocolError,tool_error_diagnostic
        error=OfficialProtocolError('read failed',diagnostic=tool_error_diagnostic('ValueError: wrong context'))
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=error))
        with self.assertRaises(OfficialProtocolError):await backend.OfficialProductionBackend._script(self.backend,'timeline','get_current',{})
        self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertFalse(list(self.backend.directory.glob('readonly-retry-*')))

    async def test_malformed_empty_error_diagnostic_does_not_enable_read_retry(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        error=self.empty_official_error();error.diagnostic['reason']={'private':'test-only'}
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=error))
        with self.assertRaises(OfficialProtocolError):await backend.OfficialProductionBackend._script(self.backend,'timeline','get_current',{})
        self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertFalse(list(self.backend.directory.glob('readonly-retry-*')))

    async def test_transport_or_unclassified_protocol_failure_never_retries_read(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        for error in [TimeoutError(),OfficialProtocolError('invalid JSON response')]:
            self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=error))
            with self.assertRaises(type(error)):await backend.OfficialProductionBackend._script(self.backend,'timeline','get_current',{})
            self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertFalse(list(self.backend.directory.glob('readonly-retry-*')))

    async def test_context_change_after_read_retry_is_rejected_by_existing_caller_guard(self):
        foreign={'project_id':'other','timeline_id':'other-timeline'}
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=[self.empty_official_error(),{'value':{'id':'other-timeline'},'context':foreign}]))
        self.backend._script=MethodType(backend.OfficialProductionBackend._script,self.backend)
        with self.assertRaisesRegex(ValueError,'changed native context'):await self.backend('timeline','get_current',{})
        result=json.loads((self.backend.directory/'readonly-retry-0001.result.json').read_text())
        self.assertEqual(result['actual_context'],foreign)
        self.assertEqual(result['status'],'read_response_returned_requires_caller_validation')
        self.assertEqual(self.backend.context,{'project_id':'owned','timeline_id':'work'})
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_empty_error_on_dispatched_write_never_retries_and_keeps_authority(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.empty_official_error()))
        self.backend._script=MethodType(backend.OfficialProductionBackend._script,self.backend)
        with self.assertRaises(OfficialProtocolError):await self.write()
        self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertTrue(self.backend.unknown);self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        self.assertFalse(list(self.backend.directory.glob('readonly-retry-*')))

    async def test_read_retry_is_not_dispatched_when_failed_read_cannot_be_journaled(self):
        (self.backend.directory/'readonly-retry-0001.failed.json').write_text('preserve existing evidence')
        self.backend.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.empty_official_error()))
        with self.assertRaises(FileExistsError):await backend.OfficialProductionBackend._script(self.backend,'timeline','get_current',{})
        self.assertEqual(self.backend.client._fixed_script.await_count,1)
        self.assertEqual((self.backend.directory/'readonly-retry-0001.failed.json').read_text(),'preserve existing evidence')

    async def test_unknown_write_drops_tampered_protocol_diagnostic_payload(self):
        from scripts.resolve_official_mcp import OfficialProtocolError
        self.backend._script.side_effect=OfficialProtocolError('secret',diagnostic={'reason':{'raw':'credential=test-only'}})
        with self.assertRaises(OfficialProtocolError):await self.write()
        record=json.loads(next(self.backend.directory.glob('*.unknown.json')).read_text())
        self.assertEqual(record['failure'],{'kind':'official_protocol_error','diagnostic':None})
        self.assertTrue(self.backend.unknown);self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_postwrite_readback_protocol_failure_keeps_write_unknown_with_diagnostic(self):
        from scripts.resolve_official_mcp import OfficialProtocolError,tool_error_diagnostic
        self.backend._snapshot.side_effect=[self.before,OfficialProtocolError('secret',diagnostic=tool_error_diagnostic('Resolve connection failed'))]
        with self.assertRaises(OfficialProtocolError):await self.write()
        record=json.loads(next(self.backend.directory.glob('*.unknown.json')).read_text())
        self.assertEqual(record['failure']['diagnostic']['reason'],'native_connection')
        self.assertTrue(self.backend.unknown);self.assertEqual(self.backend._script.await_count,1)
        self.assertFalse(list(self.backend.directory.glob('*.verified.json')))
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_missing_response_native_id_is_unknown_even_if_new_item_visible(self):
        self.result['items'] = [{}]
        with self.assertRaisesRegex(ValueError,'count differs'): await self.write()
        self.assertTrue(self.backend.unknown)
        self.assertFalse((self.backend.directory/'operation-0001.verified.json').exists())

    async def test_changed_existing_item_rejects_and_preserves_global_unknown_marker(self):
        self.after['structure']['tracks']['video']['tracks'][0]['items'][0]['end'] = 216029
        with self.assertRaisesRegex(ValueError,'existing item'): await self.write()
        self.assertTrue((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_wrong_current_project_postcondition_cannot_verify(self):
        self.after['context'] = {'project_id':'other','timeline_id':'work'}
        with self.assertRaisesRegex(ValueError,'project changed'): await self.write()
        self.assertTrue(self.backend.unknown)

    async def test_media_changed_during_append_cannot_be_accepted(self):
        self.after['inventory']['clips'][1]['id'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'media inventory'): await self.write()
        self.assertTrue(self.backend.unknown)

    async def test_unregistered_timeline_created_during_append_cannot_be_accepted(self):
        self.after['timelines'].append({'id':'unregistered','name':'external','index':3})
        with self.assertRaisesRegex(ValueError, 'timeline inventory'): await self.write()
        self.assertTrue(self.backend.unknown)

    async def test_registered_media_replacement_rejects_before_dispatch(self):
        self.before['inventory']['clips'][1]['id'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'media inventory'): await self.write()
        self.backend._script.assert_not_awaited()

    def test_fractional_or_nonfinite_native_frame_count_rejected(self):
        for invalid in [True, .5, '100.5', float('nan'), float('inf'), 0, -1]:
            snapshot = copy.deepcopy(self.before)
            snapshot['inventory']['clips'][0]['frames'] = invalid
            with self.subTest(frames=invalid), self.assertRaises((ValueError, OverflowError)):
                self.backend._check_inventory(snapshot)

    def session(self):
        marker = self.root/'work'/OFFICIAL_NATIVE_SESSION
        from scripts.resolve_internal_instance import _bind_native_session
        manager=host_instance(self.root);self.backend._host_lease=manager.__enter__()
        self.addCleanup(manager.__exit__,None,None,None)
        self.backend.binding.update(format='montage-official-production-1',backend=OFFICIAL,
            job_id=self.job.name,plan_path=str(self.path),plan_sha256=self.backend.digest)
        (self.backend.directory/'binding.json').write_bytes(backend.canonical(self.backend.binding))
        backend._event(marker, {'format':'montage-official-native-session-1','job_id':self.job.name,
            'plan_sha256':self.backend.digest,'journal_directory':str(self.backend.directory),'owner_pid':os.getpid()})
        self.backend.client = SimpleNamespace(close=AsyncMock())
        self.backend.lease = MagicMock()
        self.backend.lease.__exit__.side_effect=manager.__exit__
        _bind_native_session(self.backend)
        return marker

    async def test_clean_session_retires_authority_after_close(self):
        marker = self.session()
        self.backend.client.close.side_effect = lambda: self.assertTrue(marker.exists())
        await self.backend.__aexit__(None,None,None)
        self.assertFalse(marker.exists())
        self.assertTrue((self.backend.directory/'retired-authority.json').exists())
        self.backend.lease.__exit__.assert_called_once()
        with host_instance(self.root): pass

    async def test_close_failure_preserves_session_and_releases_lease(self):
        marker = self.session()
        self.backend.client.close.side_effect = RuntimeError('close failed')
        with self.assertRaisesRegex(RuntimeError,'close failed'):
            await self.backend.__aexit__(None,None,None)
        self.assertTrue(marker.exists())
        self.backend.lease.__exit__.assert_called_once()
        with self.assertRaisesRegex(ValueError,'结果待核对'):
            with host_instance(self.root): pass

    async def test_unknown_write_preserves_session_on_normal_close(self):
        marker = self.session()
        backend._event(self.root/'work'/ACTIVE_NATIVE_WRITE, {'status':'unknown'})
        await self.backend.__aexit__(None,None,None)
        self.assertTrue(marker.exists())
        self.assertFalse((self.backend.directory/'retired-authority.json').exists())
        self.backend.client.close.assert_awaited_once()

    async def test_unknown_after_authority_archive_still_blocks_other_sessions(self):
        marker = self.session()
        original_fsync = backend.os.fsync
        def fsync_after_archive(fd):
            if (self.backend.directory/'operation-0001.authority.json').exists():
                raise OSError('simulated directory fsync failure after authority archive')
            return original_fsync(fd)
        with patch.object(backend.os,'fsync',side_effect=fsync_after_archive):
            with self.assertRaisesRegex(OSError,'fsync failure after authority archive'):
                await self.write()
        self.assertTrue(self.backend.unknown)
        self.assertTrue((self.backend.directory/'operation-0001.authority.json').exists())
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())
        await self.backend.__aexit__(None,None,None)
        self.assertTrue(marker.exists())
        self.assertFalse((self.backend.directory/'retired-authority.json').exists())
        with self.assertRaisesRegex(ValueError,'结果待核对'):
            with host_instance(self.root): pass

    async def test_changed_session_owner_cannot_be_retired(self):
        marker = self.session()
        marker.unlink()
        backend._event(marker, {'job_id':'other','plan_sha256':self.backend.digest})
        with self.assertRaisesRegex(ValueError,'authority changed'):
            await self.backend.__aexit__(None,None,None)
        self.assertTrue(marker.exists())
        self.backend.lease.__exit__.assert_called_once()

    async def test_runtime_plan_cache_or_code_pin_change_rejects_before_native(self):
        self.backend.plan['source_index_kind'] = 'local_verified'
        with self.assertRaisesRegex(ValueError,'pin changed'): await self.write()
        self.backend._script.assert_not_awaited()

    async def test_changed_runtime_code_pin_rejects_before_native_snapshot_or_dispatch(self):
        with patch.object(transport, 'client_code_sha256', return_value='changed'):
            with self.assertRaisesRegex(ValueError,'pin changed'): await self.write()
        self.backend._snapshot.assert_not_awaited()
        self.backend._script.assert_not_awaited()
        self.assertFalse((self.root/'work'/ACTIVE_NATIVE_WRITE).exists())

    async def test_launch_rejects_unverified_native_version_or_online_library(self):
        for version, database in [('21.2.0', 'Disk'), (None, 'Disk'), ('21.1.0.14', 'Cloud')]:
            self.backend.context = None
            self.backend.client = SimpleNamespace(request=AsyncMock(side_effect=[{}, {
                'content':[{'type':'text','text':json.dumps({'running':True})}]}]))
            context = {'identity':{'project_id':'owned','timeline_id':'work'},
                'database_type':database,'resolve_version':version}
            self.backend.client._fixed_script=AsyncMock(return_value=context)
            with self.subTest(version=version,database=database), self.assertRaisesRegex(ValueError,'Resolve 21.1 runtime'):
                await self.backend('resolve_control','launch')
            self.assertEqual(self.backend.client._fixed_script.await_count,1)
            self.assertIsNone(self.backend.context)
            self.assertFalse((self.backend.directory/'initial-native-context.json').exists())

    async def test_second_project_create_cannot_overwrite_original_parent_backup(self):
        self.backend.parent_backup = {'path':'retained','sha256':'a'*64}
        with self.assertRaisesRegex(ValueError,'cannot be repeated'):
            await self.backend('project_manager','safe_project_create',{'name':self.backend.project_name})
        self.backend._script.assert_not_awaited()

    async def test_parent_backup_existing_artifact_or_owned_project_rejects(self):
        self.backend.owned_project_id = None
        before = {**self.before,'project':{'name':'parent','id':'parent'}}
        path = self.backend.directory/'parent-before.drp';path.write_bytes(b'prior evidence')
        with self.assertRaises(ValueError):
            self.backend._validate('project_manager','export_project',{'name':'parent','path':str(path),'with_stills_and_luts':False},before,parent_export=True)
        self.assertEqual(path.read_bytes(),b'prior evidence')


if __name__ == '__main__': unittest.main()
