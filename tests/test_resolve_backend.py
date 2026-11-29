import asyncio
import hashlib
import json
from fractions import Fraction
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from scripts import resolve_backend as backend
from scripts.resolve_internal_instance import host_instance
from scripts.resolve_official_actions import (HDR_PROBE_SETTINGS, MANAGED_HDR_PROBE_PREFIX,
    MANAGED_HDR_PROBE_SETTINGS, MANAGED_HDR_SLOG3_PROBE_PREFIX, MANAGED_HDR_SLOG3_PROBE_SETTINGS, compile_action)


class BackendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        binary = self.workspace / 'installed-official-fixture'
        binary.write_bytes(b'official-binary-pin-fixture')
        patcher = patch.object(backend, 'OFFICIAL_BINARY', binary)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.directory = self.workspace / 'work' / 'resolve-official-fixture'
        self.directory.mkdir(parents=True)
        self.plan = {'format': 'official-capability-probe-1', 'fixture': True}
        backend._create(self.directory / 'plan.json', self.plan)
        self.args = {'job_id': 'fixture', 'plan_sha256': hashlib.sha256(backend.canonical(self.plan)).hexdigest()}
        self.instance = backend.official_capability_backend(self.workspace, self.directory, **self.args)
        self.params = {'project_id': 'parent', 'timeline_id': 'original',
                       'name': '_mcp_OfficialProbe_测试 copy'}
        self.result = {'id': 'copy', 'name': self.params['name'], 'original_id': 'original',
                       'current_timeline_id': 'original'}
        self.actual = {'timelines': [{'id': 'copy', 'name': self.params['name'], 'index': 2},
                                    {'id': 'original', 'name': 'parent', 'index': 1}]}

    def client(self, values):
        client = AsyncMock()
        client._fixed_script.side_effect = values
        self.instance.client = client
        return client

    async def write(self, op='one'):
        return await self.instance.write(op, 'capability', 'duplicate', self.params)

    def test_hdr_setup_postcondition_requires_exact_empty_probe_and_settings(self):
        params = {'project_id': 'copy', 'timeline_id': None}
        actual = {'identity': {**params, 'project_name': '_mcp_OfficialProbe_HDR_fixture'},
                  'timeline_count': 0, 'settings': dict(HDR_PROBE_SETTINGS)}
        accepted = {**actual, 'rejected_setting': None}
        backend._verify_postcondition('configure_hdr_probe', params, accepted, actual)
        refused = {**actual, 'settings': {**HDR_PROBE_SETTINGS, 'hdrDolbyControlsOn': '0'}}
        with self.assertRaisesRegex(ValueError, 'independent native readback'):
            backend._verify_postcondition('configure_hdr_probe', params, {**refused, 'rejected_setting': None}, refused)
        backend._verify_postcondition('configure_hdr_probe', params,
                                      {**refused, 'rejected_setting': 'hdrDolbyControlsOn'}, refused)
        with self.assertRaisesRegex(ValueError, 'independent native readback'):
            backend._verify_postcondition('configure_hdr_probe', {'project_id': 'parent'}, accepted, actual)

    async def test_only_explicit_hdr_probe_can_request_hdr_setup(self):
        client = self.client([])
        with self.assertRaisesRegex(ValueError, 'unsupported official execution plan format'):
            await self.instance.write('configure-hdr', 'capability', 'configure_hdr_probe',
                                      {'project_id': 'fixture', 'timeline_id': None})
        with self.assertRaisesRegex(ValueError, 'unsupported official execution plan format'):
            await self.instance.write('configure-hdr', 'capability', 'configure_managed_hdr_probe',
                                      {'project_id': 'fixture', 'timeline_id': None})
        client._fixed_script.assert_not_awaited()

    def test_managed_hdr_readback_rejects_other_projects_and_wrong_working_luminance(self):
        params = {'project_id': 'copy', 'timeline_id': None}
        actual = {'identity': {**params, 'project_name': MANAGED_HDR_PROBE_PREFIX + 'fixture'},
                  'timeline_count': 0, 'settings': dict(MANAGED_HDR_PROBE_SETTINGS)}
        backend._verify_postcondition('configure_managed_hdr_probe', params,
                                      {**actual, 'rejected_setting': None}, actual)
        for mismatch in [
            {**actual, 'identity': {**actual['identity'], 'project_name': '_mcp_OfficialProbe_HDR_fixture'}},
            {**actual, 'settings': {**actual['settings'], 'timelineWorkingLuminanceMode': 'SDR 100'}},
        ]:
            with self.assertRaisesRegex(ValueError, 'independent native readback'):
                backend._verify_postcondition('configure_managed_hdr_probe', params,
                                              {**mismatch, 'rejected_setting': None}, mismatch)
        sony={**actual,'identity':{**actual['identity'],'project_name':MANAGED_HDR_SLOG3_PROBE_PREFIX+'fixture'},
              'settings':dict(MANAGED_HDR_SLOG3_PROBE_SETTINGS)}
        backend._verify_postcondition('configure_managed_hdr_probe', params, {**sony,'rejected_setting':None}, sony)
        wrong={**sony,'settings':dict(MANAGED_HDR_PROBE_SETTINGS)}
        with self.assertRaisesRegex(ValueError, 'independent native readback'):
            backend._verify_postcondition('configure_managed_hdr_probe', params,
                                          {**wrong,'rejected_setting':None}, wrong)

    async def test_managed_hdr_plan_cannot_use_an_existing_media_file(self):
        client = self.client([])
        plan = {'format': 'official-hdr-metadata-probe-1', 'managed_profile': 'tagged_rec709',
                'render_reference': True, 'project_name': MANAGED_HDR_PROBE_PREFIX + 'fixture',
                'source': {'path': str(self.workspace / 'reference-rec709-chart.mov')}}
        with patch.object(backend, '_read', return_value=plan):
            with self.assertRaisesRegex(ValueError, 'exact isolated calibration plan'):
                await self.instance.write('configure-hdr', 'capability', 'configure_managed_hdr_probe',
                                          {'project_id': 'fixture', 'timeline_id': None})
        client._fixed_script.assert_not_awaited()

    def test_dolby_xml_checks_shot_coverage_l1_and_actual_encoding(self):
        fixture = '''<DolbyLabsMDF xmlns="http://www.dolby.com/schemas/dvmd/4_0_2">
        <Version>4.0.2</Version><Outputs><Output><Video><Track><EditRate>60000 1001</EditRate>
        <ColorEncoding><Primaries><Red>0.68 0.32</Red><Green>0.265 0.69</Green><Blue>0.15 0.06</Blue>
        </Primaries><WhitePoint>0.3127 0.329</WhitePoint><Encoding>pq</Encoding><ColorSpace>rgb</ColorSpace></ColorEncoding>
        <PluginNode><Level254 level="254"><CMVersion>4 1</CMVersion></Level254>
        <DVGlobalData><MasteringDisplay><ID>21</ID><PeakBrightness>1000</PeakBrightness>
        <Primaries><Red>0.708 0.292</Red><Green>0.170 0.797</Green><Blue>0.131 0.046</Blue></Primaries>
        <WhitePoint>0.3127 0.329</WhitePoint></MasteringDisplay></DVGlobalData></PluginNode>
        <Shot><UniqueID>first</UniqueID><Record><In>216000</In><Duration>12</Duration></Record>
        <PluginNode><DVDynamicData><Level1 level="1"><ImageCharacter>0.01 0.4 0.54</ImageCharacter>
        </Level1></DVDynamicData></PluginNode></Shot></Track></Video></Output></Outputs></DolbyLabsMDF>'''
        xml = self.directory / 'DolbyVision.xml'
        def verify(body, expected):
            xml.write_text(body, encoding='utf-8')
            return backend.verify_dolby_xml(xml, expected_sha256=hashlib.sha256(xml.read_bytes()).hexdigest(),
                expected_rate=(60000, 1001), frame_ranges=[(216000, 216012)], expected_primaries=expected,
                expected_mastering_display={'id': 21, 'peak_nits': 1000, 'primaries': 'rec2020'})
        self.assertTrue(verify(fixture, 'p3d65')['matches_requested_color_encoding'])
        mismatch = verify(fixture, 'rec2020')
        self.assertEqual(mismatch['actual_primaries'], 'p3d65')
        self.assertEqual(mismatch['verified_frame_count'], 12)
        self.assertFalse(mismatch['matches_requested_color_encoding'])
        self.assertTrue(mismatch['matches_requested_mastering_display'])
        adjusted = backend.rec2020_master_xml(xml, expected_sha256=mismatch['artifact']['sha256'],
                                               expected_rate=(60000, 1001), frame_ranges=[(216000, 216012)])
        expected = fixture.replace('<Red>0.68 0.32</Red>', '<Red>0.708 0.292</Red>', 1).replace(
            '<Green>0.265 0.69</Green>', '<Green>0.17 0.797</Green>', 1).replace(
            '<Blue>0.15 0.06</Blue>', '<Blue>0.131 0.046</Blue>', 1)
        self.assertEqual(adjusted, expected.encode('utf-8'))
        self.assertEqual(xml.read_text(encoding='utf-8'), fixture)
        result = verify(expected, 'rec2020')
        self.assertEqual(backend.rec2020_master_xml(xml, expected_sha256=result['artifact']['sha256'],
                          expected_rate=(60000, 1001), frame_ranges=[(216000, 216012)]), adjusted)
        self.assertFalse(verify(fixture.replace('<ID>21</ID>', '<ID>7</ID>'),
                                'rec2020')['matches_requested_mastering_display'])
        with self.assertRaisesRegex(ValueError, 'different mastering display'):
            backend.rec2020_master_xml(xml, expected_sha256=hashlib.sha256(xml.read_bytes()).hexdigest(),
                                     expected_rate=(60000, 1001), frame_ranges=[(216000, 216012)])
        for source, substitute in [('216000', '216001'), ('0.01 0.4 0.54', '0.01 0.5 0.2'),
                                   ('60000 1001', '60 1'), ('<Encoding>pq', '<Encoding>hlg')]:
            with self.subTest(source=source), self.assertRaises(ValueError):
                verify(fixture.replace(source, substitute), 'rec2020')

    def test_managed_dolby_postcondition_rejects_a_different_timeline_or_cut(self):
        params = {'project_id': 'project', 'timeline_id': 'creative', 'metadata_path': '/isolated/DolbyVision.xml',
                  'cut_ranges': '[["cut-a",100,120],["cut-b",120,145]]'}
        observed = {'identity': {'project_id': 'project', 'timeline_id': 'creative'},
                    'rows': [{'id': 'cut-a', 'start': 100, 'end': 120}, {'id': 'cut-b', 'start': 120, 'end': 145}]}
        result = {'working': observed, 'metadata_path': params['metadata_path']}
        backend._verify_postcondition('analyze_managed_hdr_creative', params, result, observed)
        for changed in ({**params, 'timeline_id':'parent'}, {**params, 'cut_ranges':'[["cut-a",100,145]]'},
                        {**params, 'metadata_path':'/other/DolbyVision.xml'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                backend._verify_postcondition('analyze_managed_hdr_creative', changed, result, observed)

    def test_hdr_master_rejects_modified_picture_timing_and_soundtrack(self):
        from scripts import resolve_hdr_managed_creative as hdr
        movie, reference, sound = (self.directory / name for name in ('master.mov', 'proof.mov', 'sound.wav'))
        video = {'codec_type':'video','nb_frames':'1','r_frame_rate':'24/1','start_pts':0,
                 'time_base':'1/24','duration_ts':1}
        track = {'codec_type':'audio','codec_name':'pcm_s24le','sample_rate':'48000','channels':2,
                 'start_pts':0,'time_base':'1/48000','duration_ts':2000}
        packet = [{'pts':0,'duration':1,'data_hash':'SHA256:picture'}]
        with patch.object(hdr, '_media_streams', side_effect=[[video],[video,track]]), \
             patch.object(hdr, '_video_packets', side_effect=[packet,packet]), \
             patch.object(hdr, '_pcm_sha', side_effect=['sound','sound']):
            self.assertEqual(hdr._master_media_proof(movie,reference,sound,1,Fraction(24))['audio_samples'],2000)
        with patch.object(hdr, '_media_streams', side_effect=[[video],[video,track]]), \
             patch.object(hdr, '_video_packets', side_effect=[packet,[{**packet[0],'pts':1}]]):
            with self.assertRaisesRegex(ValueError,'timestamps'):
                hdr._master_media_proof(movie,reference,sound,1,Fraction(24))
        with patch.object(hdr, '_media_streams', side_effect=[[video],[video,track]]), \
             patch.object(hdr, '_video_packets', side_effect=[packet,packet]), \
             patch.object(hdr, '_pcm_sha', side_effect=['sound','changed']):
            with self.assertRaisesRegex(ValueError,'PCM differs'):
                hdr._master_media_proof(movie,reference,sound,1,Fraction(24))

    def test_hdr_master_recovers_existing_movie_without_muxing_again(self):
        from scripts import resolve_hdr_managed_creative as hdr
        movie=self.directory/'Master.mov'
        movie.touch()
        with patch.object(hdr, '_master_media_proof', return_value={'audio_samples': 2000}) as proof, \
             patch.object(hdr.subprocess, 'run', side_effect=AssertionError('movie mux replayed')):
            result=hdr._mux_hdr_master(self.directory,'reference','sound',1,Fraction(24),None)
        proof.assert_called_once_with(movie,'reference','sound',1,Fraction(24))
        self.assertEqual(result,(movie,{'audio_samples':2000}))

    def test_hdr_clock_tolerates_integer_projection_drift_but_rejects_a_real_frame_shift(self):
        from scripts.resolve_hdr_managed_work import verify_hdr_source_clock
        timing={'source_start':'20','source_end':'40','source_rate':'24'}
        receipt={'timeline_items':[{'start':100,'end':120}],'frame_qc':[{'source_clock':timing}]}
        row={'source_path':'/exact.mov','start':100,'end':120,'source_fps':24,'left_offset':19.99999999999,
             'source_start':19,'source_end':39,'source_start_time':100.0,'source_end_time':100.83333333333}
        state={'rows':[row],'start':100,'end':120}
        self.assertEqual(verify_hdr_source_clock(state,receipt,[{'source_path':'/exact.mov'}])[0]['source_end'],'40')
        row['source_end_time']+=1/24
        with self.assertRaisesRegex(ValueError,'verified source or record'):
            verify_hdr_source_clock(state,receipt,[{'source_path':'/exact.mov'}])

    def test_hdr_clock_requires_exact_live_xml_for_the_odd_record_half_frame(self):
        from scripts.resolve_hdr_managed_work import verify_hdr_source_clock
        timing={'source_start':'0','source_end':'180','source_rate':'30000/1001','timeline_rate':'60000/1001'}
        receipt={'timeline_items':[{'start':217259,'end':217619}],'frame_qc':[{'source_clock':timing}]}
        row={'source_path':'/exact.mov','start':217259,'end':217619,'source_fps':29.97,
             'left_offset':0.0,'source_start':0,'source_end':180,
             'source_start_time':0.0,'source_end_time':6.022683333333334}
        state={'rows':[row],'start':row['start'],'end':row['end']}
        shots=[{'source_path':'/exact.mov'}]
        with self.assertRaisesRegex(ValueError,'requires a current exact FCPXML'):
            verify_hdr_source_clock(state,receipt,shots)
        self.assertEqual(verify_hdr_source_clock(state,receipt,shots,live_clock=receipt['frame_qc'])[0]['source_end'],'180')
        with self.assertRaisesRegex(ValueError,'Live HDR FCPXML differs'):
            verify_hdr_source_clock(state,receipt,shots,live_clock=[{'source_clock':{**timing,'source_end':'181'}}])
        for altered in ({'source_end':181},{'source_path':'/other.mov'},
                        {'source_end_time':6.039366666666667},{'source_end_time':5.989316666666667}):
            with self.subTest(altered=altered), self.assertRaisesRegex(ValueError,'verified source or record'):
                verify_hdr_source_clock({**state,'rows':[{**row,**altered}]},receipt,shots,live_clock=receipt['frame_qc'])

    def test_hdr_import_only_continuation_rejects_reimport_or_target_substitution(self):
        clock=self.directory/'result.json'
        clock.write_bytes(b'checked')
        identity={'project_id':'isolated-project','project_name':'isolated-name','timeline_id':'imported-timeline'}
        parent={'project_id':'parent','timeline_id':'parent-timeline'}
        plan={'parent':parent,'recovery':{'identity':identity,'clock_receipt':str(clock),
                                          'clock_sha256':hashlib.sha256(b'checked').hexdigest()}}
        native=SimpleNamespace(directory=self.directory)
        params={**parent,**{'target_'+key:value for key,value in identity.items()}}
        backend.OfficialBackend._validate_managed_work_write(native,plan,'load_managed_hdr_work','load-existing-copy',params)
        with self.assertRaisesRegex(ValueError,'same verified imported project'):
            backend.OfficialBackend._validate_managed_work_write(native,plan,'load_managed_hdr_work','load-existing-copy',
                {**params,'target_timeline_id':'unrelated-timeline'})
        with self.assertRaisesRegex(ValueError,'does not bind an approved|Invalid managed HDR'):
            backend.OfficialBackend._validate_managed_work_write(native,plan,'import_managed_hdr_work','import-project',params)

    def test_hdr_queue_adoption_rejects_duplicate_audio_or_shifted_jobs(self):
        from scripts.resolve_hdr_managed_review import _bound_render_queue
        params={'output_directory':'/isolated','output_name':'review'}
        timeline={'identity':{'timeline_name':'technical'},'start':216000,'end':218698,'fps':59.94}
        row={'JobId':'job','TargetDir':'/isolated','OutputFilename':'review.mov','TimelineName':'technical',
             'MarkIn':216000,'MarkOut':218697,'IsExportVideo':True,'IsExportAudio':False,
             'VideoCodec':'Apple ProRes 4444 XQ','VideoFormat':'QuickTime','FormatWidth':1920,'FormatHeight':1080,
             'RenderMode':'Single clip','FrameRate':'59.94'}
        self.assertEqual(_bound_render_queue([row],params,timeline),row)
        for collection in ([row,row],[{**row,'IsExportAudio':True}],[{**row,'MarkOut':218698}],
                           [{**row,'FrameRate':'60'}],[{**row,'TimelineName':'different'}]):
            with self.subTest(collection=collection), self.assertRaises(ValueError):
                _bound_render_queue(collection,params,timeline)

    def test_hdr_creative_proof_allows_only_reordering_of_independent_palette_values(self):
        from scripts import resolve_hdr_managed_creative as creative
        source={'nodes':[{'label':title} for title in ('technical','palette','density')]}
        values=[{'id':100663323,'value':.001},{'id':100663301,'value':.96}]
        def graph(parameters):
            return ([{}, {'correctors':[{'type':1,'enabled':True,'parameters':parameters}]}, {}],
                    [(0,1,64,64),(1,2,64,64)])
        with patch.object(creative,'_graph',side_effect=[graph(values),graph(list(reversed(values)))]), \
             patch.object(creative,'_verify_hdr_style_parameters'):
            self.assertTrue(creative.verify_hdr_creative_roundtrip(source,source,[]))
        corrupt=[{**values[0],'value':.01},values[1]]
        with patch.object(creative,'_graph',side_effect=[graph(values),graph(corrupt)]):
            self.assertFalse(creative.verify_hdr_creative_roundtrip(source,source,[]))

    async def test_hdr_flash_can_author_neutral_saturation_without_changing_technical_node(self):
        from scripts.openmontage_creative_finishing import _graph
        from scripts.resolve_hdr_managed_creative import _hdr_nodes, _verify_hdr_style_parameters
        from scripts.resolve_offline_drx import offline_drx
        decision={'palette':'cool_moderate','density':'firm','saturation':'preserve','black_point':'hold',
                  'reason':'Color is held while the palette is adjusted.'}
        nodes=_hdr_nodes(decision)
        output=self.directory/'technical.drx'
        creative=self.directory/'creative.drx'
        await offline_drx('author_managed_hdr_candidate',{'profile':'rec709_scene','outputPath':str(output)})
        await offline_drx('author_managed_hdr_creative',{
            'profile':'rec709_scene','outputPath':str(creative),'nodes':nodes})
        original,_=_graph(await offline_drx('parse',{'drxPath':str(output)}))
        grade,edges=_graph(await offline_drx('parse',{'drxPath':str(creative)}))
        _verify_hdr_style_parameters(grade,nodes)
        self.assertEqual(grade[:1],original)
        self.assertEqual(edges,[(0,1,64,64),(1,2,64,64)])

    def test_hdr_flash_reuses_bound_frames_without_another_upload(self):
        from scripts import resolve_hdr_flash as flash
        video=self.directory/'video.mov'
        video.write_bytes(b'exact input')
        working={'start':100,'rows':[{'start':100,'end':125}]}
        render={'video_path':str(video),'output_sha256':hashlib.sha256(video.read_bytes()).hexdigest()}
        checkpoint=self.directory/'flash'
        response={'frames':[{'cut_index':1,'record_frame':112,'orientation_and_framing_ok':True,
                             'observation':'A person crosses the road under a streetlight.'}]}
        with patch.object(flash,'configured_token',return_value='fixture'), \
             patch.object(flash,'_proxies',return_value=[b'jpeg']), \
             patch.object(flash,'request_json_images',return_value=response) as request:
            result=flash._flash_batches(self.workspace,checkpoint,'plan',working,render,approved=True)
            self.assertEqual(result,flash._flash_batches(self.workspace,checkpoint,'plan',working,render,approved=False))
            self.assertEqual(request.call_count,1)
            with self.assertRaisesRegex(ValueError,'different HDR frames'):
                flash._flash_batches(self.workspace,checkpoint,'other-plan',working,render,approved=True)

    def test_hdr_flash_orders_exact_returned_frames_and_rejects_a_duplicate(self):
        from scripts import resolve_hdr_flash as flash
        video=self.directory/'video.mov'
        video.write_bytes(b'input')
        working={'start':100,'rows':[{'start':100,'end':125},{'start':125,'end':150}]}
        render={'video_path':str(video),'output_sha256':hashlib.sha256(video.read_bytes()).hexdigest()}
        rows=[{'cut_index':i,'record_frame':frame,'orientation_and_framing_ok':True,
               'observation':'A person crosses the road under a streetlight.'}
              for i,frame in [(2,137),(1,112)]]
        with patch.object(flash,'configured_token',return_value='fixture'), \
             patch.object(flash,'_proxies',return_value=[b'jpeg1',b'jpeg2']), \
             patch.object(flash,'request_json_images',side_effect=[{'frames':rows},{'frames':[rows[0],rows[0]]}]):
            result=flash._flash_batches(self.workspace,self.directory/'good','plan',working,render,approved=True)
            self.assertEqual([row['cut_index'] for row in result['observations']],[1,2])
            with self.assertRaises(ValueError):
                flash._flash_batches(self.workspace,self.directory/'bad','plan',working,render,approved=True)
            self.assertFalse((self.directory/'bad'/'batch-001.json').exists())

    def test_hdr_reference_quicktime_timecode_is_not_an_extra_essence_stream(self):
        from scripts.resolve_official_probe import verify_pq_reference_streams
        video = {'codec_type': 'video', 'codec_name': 'prores', 'codec_tag_string': 'apch',
                 'width': 3840, 'height': 2160, 'pix_fmt': 'yuv422p10le',
                 'color_primaries': 'bt2020', 'color_transfer': 'smpte2084', 'color_space': 'bt2020nc',
                 'r_frame_rate': '60000/1001', 'nb_read_frames': '12'}
        tmcd = {'codec_type': 'data', 'codec_tag_string': 'tmcd', 'r_frame_rate': '0/0'}
        self.assertTrue(verify_pq_reference_streams([video, tmcd], (60000, 1001)))
        self.assertFalse(verify_pq_reference_streams([video, tmcd, {'codec_type': 'audio'}], (60000, 1001)))
        self.assertFalse(verify_pq_reference_streams([{**video, 'nb_read_frames': '11'}], (60000, 1001)))
        master = {**video, 'codec_tag_string': 'ap4x', 'pix_fmt': 'yuv444p12le'}
        self.assertTrue(verify_pq_reference_streams([master, tmcd], (60000, 1001), codec='ProRes4444XQ'))
        self.assertFalse(verify_pq_reference_streams([video], (60000, 1001), codec='ProRes4444XQ'))

    async def test_dispatch_durable_before_client_and_postcondition_verified(self):
        async def script(value):
            self.assertTrue((self.directory / 'one.dispatched.json').is_file())
            return self.result if 'DuplicateTimeline' in value else self.actual
        client = self.client([])
        client._fixed_script.side_effect = script
        receipt = await self.write()
        self.assertEqual(receipt['status'], 'verified')
        self.assertEqual(client._fixed_script.await_count, 2)
        self.assertTrue((self.directory / 'one.verified.json').is_file())
        with self.assertRaises(FileExistsError):
            await self.write()
        self.assertEqual(client._fixed_script.await_count, 2)

    async def test_dispatch_loss_blocks_same_and_new_operation_after_reopen(self):
        self.client([asyncio.TimeoutError()])
        with self.assertRaises(asyncio.TimeoutError):
            await self.write()
        self.instance = backend.official_capability_backend(self.workspace, self.directory, **self.args)
        client = self.client([self.result, self.actual])
        for op in ['one', 'different']:
            with self.assertRaisesRegex(ValueError, 'unknown official operation'):
                await self.write(op)
        self.assertEqual(client._fixed_script.await_count, 0)

    async def test_readback_loss_mismatch_and_cancellation_remain_unknown(self):
        for failure in [RuntimeError('readback lost'), asyncio.CancelledError(),
                        {'timelines': [{'id': 'wrong', 'name': self.params['name']}]}]:
            # Independent temporary run for each fault.
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve(); directory = root / 'work' / 'resolve-official-fixture'
                directory.mkdir(parents=True)
                backend._create(directory / 'plan.json', self.plan)
                instance = backend.official_capability_backend(root, directory, **self.args)
                instance.client = AsyncMock()
                instance.client._fixed_script.side_effect = [self.result, failure]
                with self.assertRaises((ValueError, RuntimeError, asyncio.CancelledError)):
                    await instance.write('one', 'capability', 'duplicate', self.params)
                self.assertTrue((directory / 'one.unknown.json').is_file())
                self.assertFalse((directory / 'one.verified.json').exists())

    async def test_shared_host_authority_blocks_before_intent(self):
        client = self.client([self.result, self.actual])
        with host_instance(self.workspace):
            with self.assertRaisesRegex(ValueError, '内部会话仍在运行'):
                await self.write()
        self.assertEqual(client._fixed_script.await_count, 0)
        self.assertFalse((self.directory / 'one.prepared.json').exists())

    async def test_backend_plan_code_and_task_directory_pinned(self):
        with self.assertRaisesRegex(ValueError, 'pinned SHA'):
            backend.official_capability_backend(self.workspace, self.directory,
                job_id='fixture', plan_sha256='b' * 64)
        other = self.directory.parent / 'arbitrary'
        other.mkdir()
        with self.assertRaisesRegex(ValueError, 'canonical'):
            backend.official_capability_backend(self.workspace, other, **self.args)
        with patch.object(backend, 'adapter_sha256', return_value='b' * 64):
            with self.assertRaisesRegex(ValueError, 'code or binding changed'):
                await self.write()

    async def test_forged_verified_file_cannot_clear_unknown(self):
        self.client([RuntimeError('lost')])
        with self.assertRaises(RuntimeError):
            await self.write()
        backend._create(self.directory / 'one.verified.json', {})
        client = self.client([self.result, self.actual])
        with self.assertRaisesRegex(ValueError, 'invalid prior verified'):
            await self.write('other')
        self.assertEqual(client._fixed_script.await_count, 0)

    async def test_prepared_orphan_blocks_new_id(self):
        backend._create(self.directory / 'old.prepared.json', {})
        client = self.client([])
        with self.assertRaisesRegex(ValueError, 'prepared operation'):
            await self.write()
        self.assertEqual(client._fixed_script.await_count, 0)

    async def test_symlink_record_and_directory_rejected(self):
        target = self.directory / 'target.json'
        target.write_text('{}')
        link = self.directory / 'old.dispatched.json'
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            await self.write()
        fake = self.directory.parent / 'resolve-official-other'
        fake.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaises(ValueError):
            backend.official_capability_backend(self.workspace, fake, job_id='other', plan_sha256='a' * 64)

    async def test_render_path_escape_and_existing_output_rejected(self):
        params = {'project_id': 'p', 'timeline_id': 't', 'output_directory': str(self.workspace),
                  'output_name': 'render'}
        for output in [self.workspace, self.directory]:
            params['output_directory'] = str(output)
            if output == self.directory:
                (output / 'render.mov').write_bytes(b'evidence')
            with self.assertRaises(ValueError):
                await self.instance.write('render', 'capability', 'render_start', params)
        self.assertFalse((self.directory / 'render.prepared.json').exists())

    async def test_recovery_plan_cannot_replay_diagnostic_or_change_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve(); directory = root / 'work' / 'resolve-official-recovery'
            directory.mkdir(parents=True)
            params = {'project_id': 'copy', 'timeline_id': None, 'target_project_name': 'parent',
                      'target_project_id': 'original', 'target_timeline_id': 'timeline'}
            plan = {'format': 'official-failed-probe-restoration-1', 'restore_params': params}
            backend._create(directory / 'plan.json', plan)
            instance = backend.official_capability_backend(root, directory, job_id='recovery',
                plan_sha256=hashlib.sha256(backend.canonical(plan)).hexdigest())
            instance.client = AsyncMock()
            for action, request in [('duplicate', self.params),
                                    ('restore_project', {**params, 'target_project_id': 'wrong'})]:
                with self.assertRaisesRegex(ValueError, 'only permits exact'):
                    await instance.write('replay', 'capability', action, request)
            self.assertEqual(instance.client._fixed_script.await_count, 0)
            self.assertFalse((directory / 'replay.prepared.json').exists())

    def test_all_fixed_templates_compile_and_no_model_text_as_source(self):
        from scripts.resolve_official_actions import REGISTRY
        for (tool, action), spec in REGISTRY.items():
            params = {k: 'value' for k in spec.fields}
            if 'name' in params: params['name'] = "_mcp_OfficialProbe_'; raise Exception('injected') #"
            if 'track_type' in params: params['track_type'] = 'video'
            for key in ('source_start_frame','range_start','range_end','record_frame'):
                if key in params:
                    params[key] = 293
            if spec.bound: params.update(project_id='p', timeline_id='t')
            _, script, _ = compile_action(tool, action, params)
            compile(script, '<fixed-template>', 'exec')
            if 'name' in params:
                self.assertNotIn("\nraise Exception('injected')", script)

    def test_action_postconditions_reject_neighboring_identity_and_range(self):
        cases = [
            ('project_copy_start', {'name': 'new', 'project_id': 'old'}, {'id': 'new-id', 'original_id': 'old'},
             {'project_id': 'new-id', 'project_name': 'new', 'timeline_id': None}),
            ('select', {'project_id': 'p', 'target_id': 'copy'}, {'id': 'copy'},
             {'project_id': 'p', 'timeline_id': 'copy'}),
            ('restore_project', {'target_project_id': 'p', 'target_timeline_id': 't'},
             {'project_id': 'p', 'timeline_id': 't'}, {'project_id': 'p', 'timeline_id': 't'}),
            ('source_fixture', {'project_id': 'p', 'source_path': '/source'},
             {'timeline_id': 't', 'item_id': 'i', 'media_id': 'm'},
             {'identity': {'project_id': 'p', 'timeline_id': 't'}, 'items': [
                 {'id': 'i', 'media_id': 'm', 'source_path': '/source', 'source_start': 0, 'source_end': 12, 'start': 0, 'end': 12}]}),
            ('source_fixture_window', {'project_id': 'p','source_path': '/source','source_start_frame':293},
             {'timeline_id': 't','item_id': 'i','media_id': 'm'},
             {'identity': {'project_id': 'p','timeline_id': 't'}, 'items': [
                 {'id':'i','media_id':'m','source_path':'/source','source_start':292,'source_end':304,'start':0,'end':12,
                  'source_left_offset':292.9999999999999,'source_start_time':412.7957166666667,
                  'source_end_time':412.9959166666667,'source_fps':'59.94'}]}),
            ('render_start', {'output_directory': '/run/output'},
             {'job_id': 'j', 'start_frame': 100, 'end_frame_exclusive': 112},
             {'jobs': [{'JobId': 'j', 'TargetDir': '/run/output', 'MarkIn': 100, 'MarkOut': 111}]}),
        ]
        for action, params, result, actual in cases:
            with self.subTest(action=action):
                backend._verify_postcondition(action, params, result, actual)
                with self.assertRaises(ValueError):
                    backend._verify_postcondition(action, params, result, {})
                for bad_id in [None, '', True, 1]:
                    invalid = dict(result)
                    invalid[next(iter(result))] = bad_id
                    with self.assertRaises(ValueError):
                        backend._verify_postcondition(action, params, invalid, actual)
        action, params, result, actual = cases[-1]
        actual['jobs'][0]['MarkOut'] = 112
        with self.assertRaises(ValueError):
            backend._verify_postcondition(action, params, result, actual)

    def test_empty_timeline_binding_only_accepted_for_new_source_fixture(self):
        compile_action('capability', 'source_fixture', {'project_id': 'p', 'timeline_id': None, 'source_path': '/source'})
        with self.assertRaises(ValueError):
            compile_action('capability', 'select', {'project_id': 'p', 'timeline_id': None, 'target_id': 't'})

    def test_numeric_native_fps_becomes_string_setting_and_path_stays_data(self):
        path = "/Volumes/素材/'; raise Exception('injection') #.MP4"
        clip = SimpleNamespace(GetClipProperty=lambda key: {'File Path': path, 'FPS': 59.94}[key],
                               GetUniqueId=lambda: 'media')
        item = SimpleNamespace(GetUniqueId=lambda: 'item')
        timeline = SimpleNamespace(GetUniqueId=lambda: 'timeline', GetSetting=lambda key: '59.94')
        root = SimpleNamespace(GetClipList=lambda: [], GetSubFolderList=lambda: [])
        def append(rows):
            self.assertEqual(rows, [{'mediaPoolItem': clip, 'startFrame': 0, 'endFrame': 12, 'mediaType': 1}])
            return [item]
        pool = SimpleNamespace(GetRootFolder=lambda: root, ImportMedia=lambda paths: [clip],
            CreateEmptyTimeline=lambda name: timeline, AppendToTimeline=append)
        settings = []
        def set_setting(key, value):
            settings.append((key, value))
            return type(value) is str
        project = SimpleNamespace(GetUniqueId=lambda: 'p', GetName=lambda: '_mcp_OfficialProbe_fixture',
            GetCurrentTimeline=lambda: None, GetTimelineCount=lambda: 0,
            GetMediaPool=lambda: pool, SetSetting=set_setting, SetCurrentTimeline=lambda t: True)
        manager = SimpleNamespace(GetCurrentProject=lambda: project, SaveProject=lambda: True)
        resolve = SimpleNamespace(GetProjectManager=lambda: manager)
        _, script, _ = compile_action('capability', 'source_fixture', {
            'project_id': 'p', 'timeline_id': None, 'source_path': path})
        namespace = {'resolve': resolve}
        exec(compile(script, '<fixed-template>', 'exec'), namespace)
        self.assertEqual(settings, [('timelineFrameRate', '59.94')])
        self.assertEqual(namespace['result']['source_path'], path)


if __name__ == '__main__':
    unittest.main()
