import copy
import json
import unittest
import asyncio
import wave
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

from scripts.resolve_recovered_delivery_backend import RecoveredMusicDeliveryBackend, prepare_recovered_music_delivery, verify_delivery_grade_evidence, verify_delivery_audio_sample_clock, verify_delivery_source_clock_evidence, verify_retained_delivery_preparation, verify_delivery_receipt_candidate, publish_recovered_delivery, recover_recovered_delivery_publication, validate_published_recovered_delivery
from scripts.resolve_delivery_backend import DeliveryJobState


class RecoveredDeliverySnapshotTests(unittest.TestCase):
    def test_delivery_snapshot_requires_exact_published_music_state(self):
        backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
        backend.expected_context = {'project_id': 'project', 'timeline_id': 'child'}
        backend.delivery_snapshot = {'context': backend.expected_context, 'rendering': False,
                                     'view': {'page': 'edit'}, 'structure': {'audio': 'published'}}
        current = copy.deepcopy(backend.delivery_snapshot)
        current['view'] = {'page': 'deliver'}
        backend._assert_live(current)
        current['structure']['audio'] = 'changed'
        with self.assertRaises(ValueError): backend._assert_live(current)
        current = copy.deepcopy(backend.delivery_snapshot); current['rendering'] = True
        with self.assertRaises(ValueError): backend._assert_live(current)

    def test_start_remains_closed_until_native_codec_mapping_is_verified(self):
        backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
        backend.delivery_attempt = SimpleNamespace(state=SimpleNamespace(format_verified=False))
        with self.assertRaisesRegex(ValueError, 'codec readback mapping'):
            asyncio.run(backend.start_delivery_job())
        backend.delivery_attempt.state.format_verified = True
        backend._delivery_write = AsyncMock(return_value={'job_id':'one'})
        self.assertEqual(asyncio.run(backend.start_delivery_job())['job_id'], 'one')
        backend._delivery_write.assert_awaited_once_with('delivery_start_job')

    def test_post_delivery_grade_export_requires_exact_fresh_target(self):
        with tempfile.TemporaryDirectory() as temp:
            backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            backend.directory = Path(temp).resolve(); backend.receipt = {'project':{'name':'project'}}
            backend.owned_project_id = 'project-id'; backend.delivery_technical = {'sha256':'x'}
            backend.delivery_post_grade_proof = None; backend._delivery_gate = MagicMock()
            backend.delivery_post_grade_intent = {'name':'project','path':str(backend.directory/'AfterDeliveryGradeReadback.drp'),
                                                  'expected_project_id':'project-id'}
            backend._validate('project_manager','export_recovery_project',backend.delivery_post_grade_intent,{})
            with self.assertRaises(ValueError):
                backend._validate('project_manager','export_recovery_project',
                                  {**backend.delivery_post_grade_intent,'path':str(backend.directory/'other.drp')},{})
            (backend.directory/'AfterDeliveryGradeReadback.drp').touch()
            with self.assertRaises(ValueError):
                backend._validate('project_manager','export_recovery_project',backend.delivery_post_grade_intent,{})

    def test_source_clock_includes_only_the_bound_soundtrack_and_fresh_times(self):
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            root = Path(temp).resolve(); wav = root/'soundtrack.wav'; wav.write_bytes(b'fixture')
            readback = root/'readback.json'; times = {'timeline_item_id':'audio-item','media_pool_item_id':'audio-media',
                                                       'source_start_seconds':0.0,'source_end_seconds':1.0}
            _event(readback, {'source_time':{'value':times}})
            backend.delivery_audio = {'path':str(wav),'sha256':_sha(wav),'media_id':'audio-media',
                'item_id':'audio-item','track_index':1,'published_readback':str(readback),
                'published_readback_sha256':_sha(readback), 'published_source_time_value':times}
            backend.media = {'/video.mov':{'id':'video'}}
            item = {'timeline_item_id':'audio-item','media_pool_item_id':'audio-media','file_path':str(wav)}
            backend.metadata = {'inventory':{'clips':[{'id':'audio-media','file_path':str(wav),'fps':'24'}]},
                'structure':{'tracks':{'audio':{'tracks':[{'track_index':1,'items':[item]}]}}}}
            backend.expected_context = {'project_id':'p','timeline_id':'t'}
            backend._snapshot = AsyncMock(return_value=copy.deepcopy(backend.metadata)); backend._assert_live = MagicMock()
            backend._script = AsyncMock(return_value=(times,backend.expected_context,'sha'))
            structure, media, call = backend._source_clock_inputs()
            self.assertTrue(structure['tracks']['audio']['tracks'][0]['items'][0]['file_exists'])
            self.assertNotIn('file_exists', item)
            self.assertEqual(media[str(wav)]['id'], 'audio-media')
            locator = {'track_type':'audio','track_index':1,'item_index':0}
            self.assertEqual(asyncio.run(call('timeline_item','get_source_end_time',locator)), {'time':1.0})
            with self.assertRaises(ValueError):
                asyncio.run(call('timeline_item','get_source_end_time',{**locator,'item_index':1}))
            wav.write_bytes(b'changed')
            with self.assertRaises(ValueError): backend._source_clock_inputs()

    def test_fresh_track_readback_is_durable_and_bound_to_templates(self):
        from scripts.resolve_production_backend import _event
        with tempfile.TemporaryDirectory() as temp:
            backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            backend.job = Path(temp).resolve(); backend.directory = backend.job / 'native'; backend.directory.mkdir()
            backend.workspace = backend.job; backend.plan_path = backend.job / 'assembly-plan.json'
            backend.digest = 'a'*64; backend.expected_context = {'project_id':'p','timeline_id':'child'}
            backend.metadata = {'context':backend.expected_context}; backend.verified_clock_receipt = {'path':'clock'}
            backend.delivery_track_proof = None; backend.delivery_track_proof_sha256 = None; backend.unknown = False
            backend._check_fresh_grade = MagicMock(); backend._check_delivery_audio = MagicMock()
            backend._check_anchors = MagicMock(); backend._assert_live = MagicMock()
            backend._snapshot = AsyncMock(return_value=copy.deepcopy(backend.metadata))
            journal = backend.job / 'music'; journal.mkdir()
            candidate = {'track_index':1,'media_pool_item_id':'media','timeline_item':{'id':'item'},
                         'official_music':{'journal_directory':str(journal)}}
            _event(backend.job / 'music-apply-attempt.json',candidate)
            track = {'index':1}; source = {'source_start_seconds':0.0}
            _event(journal/'music-publication.readback.json',{'track':{'value':track},'source_time':{'value':source}})
            from scripts.resolve_production_backend import _sha
            backend.delivery_audio = {'published_readback':str(journal/'music-publication.readback.json'),
                'published_readback_sha256':_sha(journal/'music-publication.readback.json'),
                'published_track_value':track, 'published_source_time_value':source}
            backend._script = AsyncMock(side_effect=[(track,backend.expected_context,'track-sha'),
                                                       (source,backend.expected_context,'source-sha')])
            result = asyncio.run(backend.verify_delivery_track())
            self.assertEqual(result['status'],'fresh_delivery_track_verified')
            self.assertEqual(backend.delivery_track_proof['source_template_sha256'],'source-sha')
            self.assertTrue((backend.directory/'delivery-track-readback.json').is_file())

    def test_poll_rejects_changed_context_and_does_not_accept_completion(self):
        backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
        backend.delivery_attempt = MagicMock()
        backend.delivery_attempt.state.status_intent.return_value = {'job_id': 'job'}
        backend.unknown = False; backend.delivery_status_count = 0; backend.delivery_completion = None
        backend.expected_context = {'project_id':'project', 'timeline_id':'child'}
        backend._script = AsyncMock(return_value=({'status':{}}, {'project_id':'other'}, 'sha'))
        with self.assertRaisesRegex(ValueError, 'context changed'):
            asyncio.run(backend.poll_delivery_job())
        self.assertIsNone(backend.delivery_completion)

    def test_prepared_evidence_is_neither_final_nor_authority_retirement(self):
        from scripts.resolve_production_backend import _event, _sha
        from scripts.resolve_task_backend import OFFICIAL
        from scripts.resolve_backend import canonical
        import hashlib
        with tempfile.TemporaryDirectory() as temp:
            backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            backend.job = Path(temp).resolve(); backend.directory = backend.job / 'native'; backend.directory.mkdir()
            backend.workspace = backend.job; backend.plan_path = backend.job / 'assembly-plan.json'
            attempt_dir = backend.job / 'attempt'; attempt_dir.mkdir()
            state = SimpleNamespace(job=backend.job, digest='a'*64, output=backend.job/'Film.mp4', timeline_id='child',
                timeline_name='name', start_frame=0, end_frame=24, fps=24, with_audio=True, job_id='render')
            backend.delivery_attempt = SimpleNamespace(state=state, directory=attempt_dir)
            backend.delivery_technical = {'sha256':'b'*64}; backend.delivery_prepared = None
            backend.delivery_binding = {'format':'fixture'}
            backend.receipt = {'fixture':True}
            backend.verified_clock_receipt = {'path':'clock','sha256':'c'*64}
            backend.delivery_track_proof_sha256 = 'd'*64
            backend.delivery_post_grade_proof = {'all_grade_bodies_match':True}
            grade = backend.directory / 'AfterDeliveryGradeReadback.drp'; grade.write_bytes(b'fixture')
            proof_path = backend.directory / 'after-delivery-grade-proof.json'
            _event(proof_path, backend.delivery_post_grade_proof)
            backend.delivery_post_grade_intent = {'path':str(grade)}; backend.sequence = 5
            backend.expected_context = {'project_id':'project', 'timeline_id':'child'}
            snapshot = {'context':backend.expected_context}
            _event(backend.directory / 'operation-0005.verified.json', {'action':'export_recovery_project','status':'verified',
                   'tool':'project_manager','expected_context':backend.expected_context,'preflight':snapshot,'readback':snapshot,
                   'artifact':{'path':str(grade),'sha256':_sha(grade),'grade_proof_sha256':_sha(proof_path)}})
            _event(backend.directory / 'operation-0005.authority.json', {'format':'montage-active-native-write-1',
                   'backend':OFFICIAL,'operation_id':'operation-0005','job_id':backend.job.name,'plan_sha256':state.digest,
                   'journal_directory':str(backend.directory),'expected_context':backend.expected_context})
            backend.unknown = False; backend.digest = state.digest
            backend._snapshot = AsyncMock(return_value=snapshot)
            backend._delivery_gate = MagicMock()
            ledger = {'job_id':'render', 'output_sha256':'b'*64, 'final_film':False,
                      'completion_snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest()}
            with patch('scripts.resolve_recovered_delivery_backend.recover_delivery_for_read_only', return_value=object()), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_delivery_completion_ledger', return_value=ledger), \
                 patch('scripts.resolve_recovered_delivery_backend.independently_inspect_delivery_output',
                       return_value={'output_sha256':'b'*64}), \
                 patch('scripts.resolve_recovered_delivery_backend.verify_delivery_grade_evidence',
                       return_value={'native_chain':{'final_film':False}}), \
                 patch('scripts.resolve_recovered_delivery_backend.verify_delivery_source_clock_evidence',
                       return_value={'final_film':False}):
                result = asyncio.run(backend.prepare_delivery_evidence())
            self.assertFalse(result['final_film']); self.assertFalse(result['native_authority_retirement_ready'])
            self.assertTrue((attempt_dir / 'evidence-prepared.json').is_file())

    def test_private_orchestration_stops_on_failed_job_without_retry(self):
        calls = []
        class FakeBackend:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): calls.append('exit')
            async def __call__(self, *args): calls.append('launch')
            async def export_grade_checkpoint(self): calls.append('grade')
            async def verify_source_clock(self): calls.append('clock')
            async def verify_delivery_track(self): calls.append('track')
            def begin_delivery(self): calls.append('claim')
            async def create_delivery_job(self): calls.append('create')
            async def start_delivery_job(self): calls.append('start')
            async def poll_delivery_job(self): calls.append('poll'); return {'status':'failed_requires_inspection'}
        params = {'plan_path':'/task/assembly-plan.json','plan_sha256':'a'*64,'audio_mode':'prepared_music'}
        with patch('scripts.resolve_delivery_backend.verify_delivery_runtime', return_value={}), \
             patch('scripts.resolve_recovered_delivery_backend.RecoveredMusicDeliveryBackend', FakeBackend):
            with self.assertRaisesRegex(ValueError, 'inspect its retained attempt'):
                asyncio.run(prepare_recovered_music_delivery('/workspace',params))
        self.assertEqual(calls, ['launch','grade','clock','track','claim','create','start','poll','exit'])
        class CompleteBackend(FakeBackend):
            def __init__(self,*args): self.directory=Path('/unused')
            async def poll_delivery_job(self): calls.append('poll'); return {'status':'complete_pending_file_inspection'}
            async def inspect_delivery_file(self): calls.append('inspect')
            async def verify_post_delivery_grade(self): calls.append('post-grade')
            async def prepare_delivery_evidence(self): calls.append('evidence'); return {'final_film':False}
            async def validate_delivery_preparation(self): calls.append('validate'); return {'final_film':False}
            async def verify_delivery_for_publication(self): calls.append('ready'); return {'final_film':False}
            async def prepare_delivery_receipt(self): calls.append('candidate'); return {'final_film':False}
            async def validate_delivery_retirement(self): calls.append('retire-ready'); return {'session_sha256':'session'}
        calls.clear()
        with patch('scripts.resolve_delivery_backend.verify_delivery_runtime', return_value={}), \
             patch('scripts.resolve_recovered_delivery_backend.RecoveredMusicDeliveryBackend', CompleteBackend), \
             patch('scripts.resolve_recovered_delivery_backend._sha',return_value='session'):
            result = asyncio.run(prepare_recovered_music_delivery('/workspace',params))
        self.assertEqual(calls, ['launch','grade','clock','track','claim','create','start','poll','inspect','post-grade','evidence','validate','ready','candidate','retire-ready','exit'])
        self.assertFalse(result['final_film']); self.assertTrue(result['native_session_retired'])

    def test_missing_delivery_runtime_fails_before_native_backend_or_claim(self):
        params={'plan_path':'/workspace/work/job/assembly-plan.json','plan_sha256':'a'*64,'audio_mode':'prepared_music'}
        with patch('shutil.which', return_value=None), \
             patch('scripts.resolve_recovered_delivery_backend.RecoveredMusicDeliveryBackend') as backend:
            with self.assertRaisesRegex(ValueError, 'runtime PATH'):
                asyncio.run(prepare_recovered_music_delivery('/workspace',params))
            backend.assert_not_called()

    def test_delivery_runtime_checks_both_versions(self):
        from scripts.resolve_delivery_backend import verify_delivery_runtime
        with patch('shutil.which', side_effect=lambda name:'/tools/'+name), \
             patch('scripts.resolve_delivery_backend.subprocess.run') as run:
            run.side_effect=[SimpleNamespace(stdout=b'ffmpeg version 7.0 build\n'),
                             SimpleNamespace(stdout=b'ffprobe version 7.0 build\n')]
            self.assertEqual(verify_delivery_runtime()['version'], '7.0')
            run.side_effect=[SimpleNamespace(stdout=b'ffmpeg version 7.0 build\n'),
                             SimpleNamespace(stdout=b'ffprobe version 6.0 build\n')]
            with self.assertRaisesRegex(ValueError, 'runtime validation failed'):
                verify_delivery_runtime()

    def test_independent_grade_verifier_recomputes_both_drp_proofs(self):
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            job = Path(temp).resolve(); journal = job/'native'; journal.mkdir()
            initial = journal/'CurrentGradeReadback.drp'; final = journal/'AfterDeliveryGradeReadback.drp'
            initial.write_bytes(b'first'); final.write_bytes(b'last')
            proof = {'all_grade_bodies_match':True, 'grade':'same', 'input_stamps':{'old':[1]}}
            _event(journal/'checkpoint-proof.json',proof); _event(journal/'after-delivery-grade-proof.json',proof)
            state = object.__new__(DeliveryJobState)
            state.phase='unknown'; state.job=job; state.digest='a'*64; state.timeline_id='child'; state.with_audio=True; state.attempt_directory=job/'native-official-delivery'; state.attempt_selection=None
            state.start_frame=0; state.end_frame=24; state.fps=24; state.job_id='render'
            backend = SimpleNamespace(job=job, work_id='child', expected_context={'project_id':'p','timeline_id':'child'},
                receipt={'timeline_items':[{'start':0,'end':24}],'timeline_fps':24}, grade_inputs={}, _check_anchors=MagicMock())
            chain = {'operation_count':5,'artifacts':[{'operation_id':'operation-0001','path':str(initial),'sha256':_sha(initial)},
                    {'operation_id':'operation-0002','path':str(job/'clock'),'sha256':'unused'},
                    {'operation_id':'operation-0005','path':str(final),'sha256':_sha(final)}]}
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=backend), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_delivery_native_chain',return_value=chain), \
                 patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value=proof) as verify:
                result = verify_delivery_grade_evidence(job,str(job/'assembly-plan.json'),state.digest,state,journal)
                self.assertEqual(verify.call_count,2); self.assertFalse(result['final_film'])
                final.write_bytes(b'changed')
                with self.assertRaises(ValueError):
                    verify_delivery_grade_evidence(job,str(job/'assembly-plan.json'),state.digest,state,journal)

    def test_delivery_validation_requires_exact_owned_session_and_stable_evidence(self):
        import hashlib, os
        from scripts.resolve_backend import canonical
        from scripts.resolve_production_backend import _event
        with tempfile.TemporaryDirectory() as temp:
            backend = object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            backend.workspace = backend.job = Path(temp).resolve(); (backend.job/'work').mkdir()
            backend.directory=backend.job/'native'; backend.directory.mkdir(); attempt=backend.job/'attempt'; attempt.mkdir()
            backend.plan_path=backend.job/'assembly-plan.json'; backend.digest='a'*64
            backend.expected_context=backend.context={'project_id':'p','timeline_id':'child'}
            backend.lease=object(); backend.client=object(); backend.unknown=False; backend.delivery_validated=None
            state=SimpleNamespace(job=backend.job,digest=backend.digest,output=backend.job/'Film.mp4',timeline_id='child',
                timeline_name='name',start_frame=0,end_frame=24,fps=24,with_audio=True)
            backend.delivery_attempt=SimpleNamespace(state=state,directory=attempt)
            backend.receipt={'fixture':True}; backend.delivery_binding={'input':'bound'}
            backend.verified_clock_receipt={'path':'clock','sha256':'c'*64}; backend.delivery_track_proof_sha256='d'*64
            snapshot={'context':backend.context}; backend._snapshot=AsyncMock(return_value=snapshot); backend._delivery_gate=MagicMock()
            ledger={'job_id':'render'}; grade={'native_chain':{'status':'ok'}}; clock={'status':'ok'}; output={'status':'ok'}
            saved={'job_id':backend.job.name,'plan_sha256':backend.digest,'context':backend.context,
                'snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest(), 'input_binding':backend.delivery_binding,
                'source_clock_receipt':backend.verified_clock_receipt,
                'track_readback':{'path':str(backend.directory/'delivery-track-readback.json'),'sha256':'d'*64},
                'audio_review':'audio_not_reviewed','final_film':False,'native_authority_retirement_ready':False,
                'delivery_ledger':ledger,'independent_grade':grade,'native_chain':grade['native_chain'],
                'independent_source_clock':clock,'independent_output':output}
            backend.delivery_prepared=saved; _event(attempt/'evidence-prepared.json',saved)
            session=backend.job/'work'/'.resolve-official-native-session.json'
            _event(session,{'format':'montage-official-native-session-1','job_id':backend.job.name,
                'plan_sha256':backend.digest,'journal_directory':str(backend.directory),'owner_pid':os.getpid()})
            with patch('scripts.resolve_recovered_delivery_backend.recover_delivery_for_read_only',return_value=object()), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_delivery_completion_ledger',return_value=ledger), \
                 patch('scripts.resolve_recovered_delivery_backend.verify_delivery_grade_evidence',return_value=grade), \
                 patch('scripts.resolve_recovered_delivery_backend.verify_delivery_source_clock_evidence',return_value=clock), \
                 patch('scripts.resolve_recovered_delivery_backend.independently_inspect_delivery_output',return_value=output):
                result=asyncio.run(backend.validate_delivery_preparation())
            self.assertEqual(result['status'],'independently_validated_pending_publication')
            self.assertFalse(result['native_authority_retirement_ready'])
            self.assertTrue(session.exists())
            backend.delivery_validated=None
            altered=json.loads(session.read_text()); altered['owner_pid']=os.getpid()+1; session.write_text(json.dumps(altered))
            with self.assertRaises(ValueError): asyncio.run(backend.validate_delivery_preparation())

    def test_audio_sample_clock_is_remeasured_and_bound_to_native_times(self):
        from scripts.openmontage_source_clock import pcm_sample_clock
        with tempfile.TemporaryDirectory() as temp:
            wav = Path(temp).resolve()/'soundtrack.wav'
            with wave.open(str(wav),'wb') as audio:
                audio.setnchannels(2); audio.setsampwidth(3); audio.setframerate(48000); audio.writeframes(b'\0' * 288)
            native = {'timeline_item_id':'item','media_pool_item_id':'media',
                      'source_start_seconds':0.0,'source_end_seconds':0.001}
            clock = {**pcm_sample_clock(wav),'file_path':str(wav),'media_pool_item_id':'media',
                     'timeline_item_id':'item','native_source_start_seconds':0.0,'native_source_end_seconds':0.001}
            result = verify_delivery_audio_sample_clock(str(wav),'media','item',{'item':clock},native)
            self.assertEqual(result['sample_frames'],48); self.assertFalse(result['final_film'])
            with self.assertRaises(ValueError):
                verify_delivery_audio_sample_clock(str(wav),'media','item',{'item':clock},
                                                   {**native,'source_end_seconds':0.002})

    def test_independent_delivery_clock_rechecks_xml_soundtrack_and_native_track(self):
        import hashlib
        from scripts.resolve_backend import canonical
        from scripts.resolve_production_backend import _event, _sha
        from scripts.resolve_production_actions import compile_production_action
        with tempfile.TemporaryDirectory() as temp:
            job = Path(temp).resolve(); journal = job/'native'; journal.mkdir(); music = job/'music'; music.mkdir()
            attempt = job/'native-official-delivery'; attempt.mkdir()
            xml_dir = job/'live-source-clock-evidence'; xml_dir.mkdir(); xml = xml_dir/'clock.fcpxml'; xml.write_bytes(b'xml')
            audio = job/'soundtrack.wav'; audio.write_bytes(b'audio')
            source = job/'source.mov'; source.write_bytes(b'video')
            context = {'project_id':'p','timeline_id':'child'}
            video = {'timeline_item_id':'video-item','source_start':0,'native_source_end':24,'right_offset':0}
            aitem = {'timeline_item_id':'audio-item','media_pool_item_id':'audio-media','file_path':str(audio)}
            snapshot = {'context':context,'rendering':False,'view':{'page':'edit'},
                'inventory':{'clips':[{'id':'audio-media','file_path':str(audio),'fps':'24'}]},
                'structure':{'tracks':{'video':{'tracks':[{'items':[video]}]},'audio':{'tracks':[{'items':[aitem]}]}}},
                'inspection':{'timeline_frame_rate':'24'}}
            snap_sha = hashlib.sha256(canonical(snapshot)).hexdigest()
            _event(attempt/'status-00001.json',{'completion_snapshot':snapshot})
            _event(journal/'operation-0001.prepared.json',{'preflight':snapshot})
            candidate = {'track_index':1,'media_pool_item_id':'audio-media','timeline_item':{'id':'audio-item'},
                         'soundtrack_path':str(audio),'official_music':{'journal_directory':str(music)}}
            _event(job/'music-apply-attempt.json',candidate)
            _event(music/'music-publication.prepared.json',{'final_snapshot':snapshot,
                   'input_binding':{'soundtrack_path':str(audio),'soundtrack_sha256':_sha(audio)}})
            times = {'timeline_item_id':'audio-item','media_pool_item_id':'audio-media',
                     'source_start_seconds':0.0,'source_end_seconds':1.0}; track={'index':1}
            published = music/'music-publication.readback.json'
            _event(published,{'track':{'value':track},'source_time':{'value':times}})
            _event(music/'music-publication.verified.json',{'readback_sha256':_sha(published)})
            track_params={'index':1}; source_params={'track_index':1,'clip_id':'audio-media','timeline_item_id':'audio-item'}
            _,_,track_sha=compile_production_action('timeline','music_track_state',track_params,context)
            _,_,source_sha=compile_production_action('timeline_item','music_get_source_times',source_params,context)
            _event(journal/'delivery-track-readback.json',{'format':'montage-delivery-track-readback-1',
                   'job_id':job.name,'plan_sha256':'a'*64,'context':context,'snapshot_sha256':snap_sha,
                   'published_readback_path':str(published),'published_readback_sha256':_sha(published),
                   'track_params':track_params,'source_params':source_params,'track_template_sha256':track_sha,
                   'source_template_sha256':source_sha,'track':track,'source_time':times,'audio_review':'audio_not_reviewed'})
            ranges = [{'timeline_item_id':'video-item'}]
            clock_path=journal/'source-clock-proof.json'
            _event(clock_path,{'format':'montage-recovered-source-clock-1','job_id':job.name,'plan_sha256':'a'*64,
                   'timeline_id':'child','picture_approved':False,'grade_checkpoint_sha256':'grade-sha',
                   'clock':{'xml_path':str(xml),'xml_sha256':_sha(xml),'audio_sample_clocks':{}},'ranges':ranges})
            state=object.__new__(DeliveryJobState); state.phase='unknown'; state.job=job; state.digest='a'*64
            state.timeline_id='child'; state.with_audio=True; state.attempt_directory=job/'native-official-delivery'; state.attempt_selection=None
            backend=SimpleNamespace(job=job,work_id='child',expected_context=context,receipt={'shots':[{}]},
                media={str(source):{'id':'video'}},sources={str(source):_sha(source)},_check_anchors=MagicMock())
            chain={'artifacts':[{'path':str(journal/'grade.drp'),'sha256':'grade-sha'}, {'path':str(xml),'sha256':_sha(xml)}]}
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=backend), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_delivery_native_chain',return_value=chain), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_delivery_completion_ledger',return_value={'completion_snapshot_sha256':snap_sha}), \
                 patch('scripts.resolve_music_publication.validated_music_publication',return_value={
                    'final_snapshot':snapshot,'input_binding':{'soundtrack_path':str(audio),'soundtrack_sha256':_sha(audio)},
                    'readback_path':str(published),'readback_sha256':_sha(published),
                    'track_value':track,'source_time_value':times,'anchors':{str(published):_sha(published)}}), \
                 patch('scripts.openmontage_source_clock.verify_source_clock',return_value=ranges):
                result=verify_delivery_source_clock_evidence(job,str(job/'assembly-plan.json'),'a'*64,state,journal,
                                                            {'path':str(clock_path),'sha256':_sha(clock_path)})
                self.assertEqual(result['status'],'delivery_source_clock_independently_verified')
                xml.write_bytes(b'changed')
                with self.assertRaises(ValueError):
                    verify_delivery_source_clock_evidence(job,str(job/'assembly-plan.json'),'a'*64,state,journal,
                                                          {'path':str(clock_path),'sha256':_sha(clock_path)})

    def test_retained_validation_rejects_foreign_session_and_never_retires_it(self):
        import os
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            job=Path(temp).resolve(); (job/'work').mkdir(); journal=job/'native'; journal.mkdir()
            attempt=job/'native-official-delivery'; attempt.mkdir(); plan=job/'assembly-plan.json'
            anchors={}
            for path in (plan,job/'resolve-receipt.json',job/'picture-check-current.json',job/'music-apply-attempt.json'):
                _event(path,{'fixture':True}); anchors[str(path)]=_sha(path)
            _event(attempt/'binding.json',{'output_path':str(job/'Film.mp4')})
            track=journal/'delivery-track-readback.json'; _event(track,{'fixture':True})
            context={'project_id':'p','timeline_id':'child'}
            backend=SimpleNamespace(job=job,work_id='child',expected_context=context,_check_anchors=MagicMock(),
                receipt={'timeline_items':[{'start':0,'end':24}],'timeline_fps':24,'working_timeline':{'name':'timeline'}})
            state=SimpleNamespace(job_id='render')
            ledger={'output_path':str(job/'Film.mp4'),'output_sha256':'b'*64,'completion_snapshot_sha256':'s'}
            grade={'native_chain':{'status':'ok'}}; clock={'status':'ok'}
            output={'status':'delivery_output_independently_inspected_pending_review','job_id':'render',
                    'output_sha256':'b'*64,'decode_status':'passed','audio_review':'audio_not_reviewed','final_film':False}
            inputs={'format':'montage-recovered-delivery-binding-1','job_id':job.name,'plan_sha256':'a'*64,
                    'timeline_id':'child','fresh_live_proof':False,'anchors':anchors}
            prepared={'format':'montage-recovered-delivery-evidence-1','job_id':job.name,'plan_sha256':'a'*64,
                'context':context,'audio_review':'audio_not_reviewed','final_film':False,'native_authority_retirement_ready':False,
                'input_binding':inputs,'delivery_ledger':ledger,'independent_grade':grade,'native_chain':grade['native_chain'],
                'independent_source_clock':clock,'independent_output':output,'source_clock_receipt':{'path':'clock'},
                'track_readback':{'path':str(track),'sha256':_sha(track)},'snapshot_sha256':'s'}
            prepared_path=attempt/'evidence-prepared.json'; _event(prepared_path,prepared)
            session=job/'work'/'.resolve-official-native-session.json'
            _event(session,{'format':'montage-official-native-session-1','job_id':job.name,'plan_sha256':'a'*64,
                            'journal_directory':str(journal),'owner_pid':os.getpid()})
            _event(attempt/'evidence-validated.json',{'format':'montage-recovered-delivery-validation-1',
                'job_id':job.name,'plan_sha256':'a'*64,'native_journal':str(journal),'prepared_path':str(prepared_path),
                'prepared_sha256':_sha(prepared_path),'session_sha256':_sha(session),
                'status':'independently_validated_pending_publication','audio_review':'audio_not_reviewed',
                'final_film':False,'native_authority_retirement_ready':False})
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend',return_value=backend), \
                 patch('scripts.resolve_recovered_delivery_backend.recover_delivery_for_read_only',return_value=state), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_delivery_completion_ledger',return_value=ledger), \
                 patch('scripts.resolve_recovered_delivery_backend.verify_delivery_grade_evidence',return_value=grade), \
                 patch('scripts.resolve_recovered_delivery_backend.verify_delivery_source_clock_evidence',return_value=clock), \
                 patch('scripts.resolve_recovered_delivery_backend.independently_inspect_delivery_output',return_value=output) as decode:
                result=verify_retained_delivery_preparation(job,str(plan),'a'*64,journal)
                self.assertFalse(result['native_authority_retirement_ready']); self.assertEqual(result['session_state'],'active')
                with self.assertRaises(ValueError):
                    verify_retained_delivery_preparation(job,str(plan),'a'*64,journal,repeat_decode=False)
                original_session=session.read_text()
                data=json.loads(session.read_text()); data['journal_directory']='/other'; session.write_text(json.dumps(data))
                with self.assertRaises(ValueError): verify_retained_delivery_preparation(job,str(plan),'a'*64,journal)
                session.write_text(original_session)
                folder=job/'final'; folder.mkdir(); receipt=folder/'operation.json'; pointer=job/'final-current.json'
                candidate={'receipt_path':str(receipt)}
                _event(attempt/'publication-ready.json',{'fixture':True}); _event(attempt/'publication-candidate.json',candidate)
                names=('evidence-prepared.json','evidence-validated.json','publication-ready.json','publication-candidate.json')
                _event(attempt/'retirement-ready.json',{'format':'montage-delivery-retirement-ready-1',
                    'status':'verified_for_session_retirement_pending_publication','job_id':job.name,'plan_sha256':'a'*64,
                    'native_journal':str(journal),'session_sha256':_sha(session),'audio_review':'audio_not_reviewed',
                    'final_film':False,'files':{name:_sha(attempt/name) for name in names},
                    'output_path':ledger['output_path'],'output_sha256':ledger['output_sha256'],
                    'snapshot_sha256':ledger['completion_snapshot_sha256']})
                session.rename(journal/'retired-authority.json')
                result=verify_retained_delivery_preparation(job,str(plan),'a'*64,journal)
                self.assertEqual(result['session_state'],'retired'); self.assertFalse(result['final_film'])
                _event(receipt,candidate); _event(pointer,candidate)
                _event(attempt/'publication-verified.json',{'format':'montage-recovered-delivery-publication-verified-1',
                    'status':'published_pending_full_review','job_id':job.name,'plan_sha256':'a'*64,
                    'candidate_sha256':_sha(attempt/'publication-candidate.json'),'receipt_sha256':_sha(receipt),
                    'pointer_sha256':_sha(pointer),'retired_authority_sha256':_sha(journal/'retired-authority.json'),
                    'retirement_ready_sha256':_sha(attempt/'retirement-ready.json'),'output_sha256':'b'*64,'final_film':False})
                decode.reset_mock()
                result=verify_retained_delivery_preparation(job,str(plan),'a'*64,journal,repeat_decode=False)
                self.assertEqual(result['session_state'],'retired'); decode.assert_not_called()
                pointer.write_text('{"changed":true}')
                with self.assertRaises(ValueError):
                    verify_retained_delivery_preparation(job,str(plan),'a'*64,journal,repeat_decode=False)

    def test_publication_readiness_requires_unchanged_owned_session(self):
        import os
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            backend=object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            backend.workspace=backend.job=Path(temp).resolve(); (backend.job/'work').mkdir()
            backend.directory=backend.job/'native'; backend.directory.mkdir(); attempt=backend.job/'attempt'; attempt.mkdir()
            backend.plan_path=backend.job/'assembly-plan.json'; backend.digest='a'*64
            backend.context=backend.expected_context={'project_id':'p','timeline_id':'child'}
            backend.lease=object(); backend.client=object(); backend.unknown=False; backend.delivery_publication_ready=None
            backend.delivery_attempt=SimpleNamespace(directory=attempt,state=SimpleNamespace(job_id='render'))
            backend.delivery_technical={'sha256':'b'*64}
            session=backend.job/'work'/'.resolve-official-native-session.json'
            _event(session,{'job_id':backend.job.name,'plan_sha256':backend.digest,
                            'journal_directory':str(backend.directory),'owner_pid':os.getpid()})
            backend.delivery_validated={'session_sha256':_sha(session)}
            _event(attempt/'evidence-validated.json',backend.delivery_validated)
            snapshot={'context':backend.context}; backend._snapshot=AsyncMock(return_value=snapshot); backend._delivery_gate=MagicMock()
            independent={'status':'retained_delivery_independently_verified','session_state':'active',
                         'job_id':'render','output_sha256':'b'*64,'session_sha256':_sha(session),
                         'final_film':False,'native_authority_retirement_ready':False}
            original = session.read_text()
            def changed_session(*args,**kwargs):
                changed=json.loads(original); changed['owner_pid']+=1; session.write_text(json.dumps(changed))
                return independent
            with patch('scripts.resolve_recovered_delivery_backend.verify_retained_delivery_preparation',side_effect=changed_session):
                with self.assertRaises(ValueError): asyncio.run(backend.verify_delivery_for_publication())
            self.assertFalse((attempt/'publication-ready.json').exists())
            session.write_text(original)
            with patch('scripts.resolve_recovered_delivery_backend.verify_retained_delivery_preparation',return_value=independent):
                result=asyncio.run(backend.verify_delivery_for_publication())
            self.assertEqual(result['status'],'verified_pending_publication')
            self.assertFalse(result['native_authority_retirement_ready']); self.assertTrue(session.exists())

    def test_delivery_candidate_is_checked_without_publishing_final_pointer(self):
        import hashlib, os
        from scripts.resolve_backend import canonical
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            backend=object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
            backend.workspace=backend.job=Path(temp).resolve(); (backend.job/'work').mkdir()
            backend.directory=backend.job/'native'; backend.directory.mkdir()
            backend.plan_path=backend.job/'assembly-plan.json'; backend.context=backend.expected_context={'project_id':'p','timeline_id':'child'}
            backend.delivery_retirement_ready=None
            attempt=backend.job/'native-official-delivery'; attempt.mkdir()
            output_dir=backend.job/('final-'+'a'*32); output_dir.mkdir(); output=output_dir/'Film.mp4'; output.write_bytes(b'video')
            backend.digest='b'*64; backend.lease=object(); backend.client=object(); backend.unknown=False; backend.delivery_candidate=None
            backend.delivery_attempt=SimpleNamespace(directory=attempt,state=SimpleNamespace(output=output))
            backend.delivery_technical={'sha256':_sha(output)}
            snapshot={'context':{'project_id':'p'}}; backend._snapshot=AsyncMock(return_value=snapshot); backend._delivery_gate=MagicMock()
            _event(attempt/'evidence-prepared.json',{'fixture':True}); _event(attempt/'evidence-validated.json',{'fixture':True})
            session=backend.job/'work'/'.resolve-official-native-session.json'
            _event(session,{'format':'montage-official-native-session-1','job_id':backend.job.name,'plan_sha256':backend.digest,
                            'journal_directory':str(backend.directory),'owner_pid':os.getpid()})
            independent={'status':'retained_delivery_independently_verified','session_state':'active',
                         'output_path':str(output),'output_sha256':_sha(output),'session_sha256':_sha(session),
                         'audio_review':'audio_not_reviewed','native_authority_retirement_ready':False,'final_film':False}
            ready={'format':'montage-delivery-publication-ready-1','job_id':backend.job.name,'plan_sha256':backend.digest,
                   'native_journal':str(backend.directory),'validation_sha256':_sha(attempt/'evidence-validated.json'),
                   'session_sha256':_sha(session),'snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest(),
                   'independent_result':independent,'status':'verified_pending_publication','audio_review':'audio_not_reviewed',
                   'native_authority_retirement_ready':False,'final_film':False}
            _event(attempt/'publication-ready.json',ready); backend.delivery_publication_ready=ready
            candidate=asyncio.run(backend.prepare_delivery_receipt())
            self.assertEqual(candidate['status'],'rendered_pending_review'); self.assertFalse((backend.job/'final-current.json').exists())
            plan=backend.job/'assembly-plan.json'
            with patch('scripts.resolve_recovered_delivery_backend.verify_retained_delivery_preparation',return_value=independent):
                result=verify_delivery_receipt_candidate(backend.workspace,str(plan),backend.digest,backend.directory)
                self.assertFalse(result['final_film']); self.assertTrue(session.exists())
                retirement=asyncio.run(backend.validate_delivery_retirement())
                self.assertEqual(retirement['status'],'verified_for_session_retirement_pending_publication')
                self.assertTrue(session.exists())
                output.write_bytes(b'tampered')
                with self.assertRaises(ValueError):
                    verify_delivery_receipt_candidate(backend.workspace,str(plan),backend.digest,backend.directory)

    def test_session_retirement_preserves_marker_when_evidence_changes(self):
        import hashlib, os
        from scripts.resolve_backend import canonical
        from scripts.resolve_production_backend import _event, _sha
        async def base_close(owner,*exc):
            if owner.client is not None:await owner.client.close()
            if not owner.unknown:
                (owner.workspace/'work'/'.resolve-official-native-session.json').rename(owner.directory/'retired-authority.json')
            return False
        with patch('scripts.resolve_production_backend.OfficialProductionBackend.__aexit__',new=base_close):
            for tamper in ('none', 'before', 'during_close'):
                with self.subTest(tamper=tamper), tempfile.TemporaryDirectory() as temp:
                    backend=object.__new__(RecoveredMusicDeliveryBackend); backend._native_lease=None
                    backend.workspace=backend.job=Path(temp).resolve(); (backend.job/'work').mkdir()
                    backend.directory=backend.job/'native'; backend.directory.mkdir(); attempt=backend.job/'attempt'; attempt.mkdir()
                    backend.digest='a'*64; backend.unknown=False; backend.sources={}; backend.lease=MagicMock()
                    backend.client=SimpleNamespace(close=AsyncMock()); backend.delivery_attempt=SimpleNamespace(directory=attempt)
                    session=backend.job/'work'/'.resolve-official-native-session.json'
                    _event(session,{'job_id':backend.job.name,'plan_sha256':backend.digest,'journal_directory':str(backend.directory),
                                    'owner_pid':os.getpid()})
                    evidence=attempt/'publication-candidate.json'; _event(evidence,{'fixture':True})
                    output=backend.job/'Film.mp4'; output.write_bytes(b'video')
                    snapshot={'context':'fixture'}; backend._snapshot=AsyncMock(return_value=snapshot); backend._delivery_gate=MagicMock()
                    ready={'format':'montage-delivery-retirement-ready-1','job_id':backend.job.name,'plan_sha256':backend.digest,
                           'native_journal':str(backend.directory),'session_sha256':_sha(session),
                           'files':{'publication-candidate.json':_sha(evidence)},'output_path':str(output),'output_sha256':_sha(output),
                           'snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest(),
                           'status':'verified_for_session_retirement_pending_publication','audio_review':'audio_not_reviewed','final_film':False}
                    _event(attempt/'retirement-ready.json',ready); backend.delivery_retirement_ready=ready
                    if tamper == 'before': evidence.write_text('{"changed":true}')
                    if tamper == 'during_close': backend.client.close.side_effect=lambda: output.write_bytes(b'changed')
                    if tamper != 'none':
                        with self.assertRaises(ValueError): asyncio.run(backend.__aexit__(None,None,None))
                        self.assertTrue(session.exists()); self.assertFalse((backend.directory/'retired-authority.json').exists())
                    else:
                        asyncio.run(backend.__aexit__(None,None,None))
                        self.assertFalse(session.exists()); self.assertEqual(_sha(backend.directory/'retired-authority.json'),ready['session_sha256'])

    def test_published_receipt_requires_retired_authority_and_consistent_pointer(self):
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            job=Path(temp).resolve(); attempt=job/'native-official-delivery'; attempt.mkdir()
            journal=job/('native-official-recovered-delivery-'+'a'*32); journal.mkdir()
            output_dir=job/('final-'+'b'*32); output_dir.mkdir(); output=output_dir/'Film.mp4'; output.write_bytes(b'video')
            retired=journal/'retired-authority.json'; _event(retired,{'session':'fixture'})
            _event(attempt/'retirement-ready.json',{'session_sha256':_sha(retired)})
            candidate={'job_id':job.name,'plan_sha256':'c'*64,'receipt_path':str(output_dir/'operation.json'),
                       'status':'rendered_pending_review','audio_mode':'prepared_music','audio_review':'audio_not_reviewed',
                       'output_path':str(output),'output_size':output.stat().st_size,'output_mtime_ns':output.stat().st_mtime_ns,
                       'final_film':False,'official_delivery':{'native_journal':str(journal),'attempt_directory':str(attempt)}}
            candidate_path=attempt/'publication-candidate.json'; _event(candidate_path,candidate)
            verified={'receipt_path':candidate['receipt_path'],'candidate_sha256':_sha(candidate_path),
                      'output_path':str(output),'output_sha256':_sha(output)}
            with patch('scripts.resolve_recovered_delivery_backend.verify_delivery_receipt_candidate',return_value=verified):
                result=publish_recovered_delivery(job,str(job/'assembly-plan.json'),'c'*64,journal)
                self.assertEqual(result['status'],'rendered_pending_review'); self.assertFalse(result['final_film'])
                self.assertEqual(validate_published_recovered_delivery(job,job,'c'*64,result)['output_path'],str(output))
                with self.assertRaises(ValueError): publish_recovered_delivery(job,str(job/'assembly-plan.json'),'c'*64,journal)
                pointer=job/'final-current.json'; data=json.loads(pointer.read_text()); data['output_size']+=1; pointer.write_text(json.dumps(data))
                with self.assertRaises(ValueError): validate_published_recovered_delivery(job,job,'c'*64,result)

    def test_interrupted_publication_recovers_only_matching_existing_prefix(self):
        from scripts.resolve_production_backend import _event, _sha
        for phase in ('receipt_only','receipt_and_pointer','invalid_pointer','changed_receipt'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temp:
                job=Path(temp).resolve(); attempt=job/'native-official-delivery'; attempt.mkdir()
                journal=job/('native-official-recovered-delivery-'+'a'*32); journal.mkdir()
                folder=job/('final-'+'b'*32); folder.mkdir(); output=folder/'Film.mp4'; output.write_bytes(b'video')
                retired=journal/'retired-authority.json'; _event(retired,{'session':'fixture'})
                _event(attempt/'retirement-ready.json',{'session_sha256':_sha(retired)})
                receipt=folder/'operation.json'; pointer=job/'final-current.json'
                candidate={'job_id':job.name,'plan_sha256':'c'*64,'receipt_path':str(receipt),
                    'status':'rendered_pending_review','audio_mode':'prepared_music','audio_review':'audio_not_reviewed',
                    'output_path':str(output),'output_size':output.stat().st_size,'output_mtime_ns':output.stat().st_mtime_ns,
                    'final_film':False,'official_delivery':{'native_journal':str(journal),'attempt_directory':str(attempt)}}
                candidate_path=attempt/'publication-candidate.json'; _event(candidate_path,candidate)
                verified={'receipt_path':str(receipt),'candidate_sha256':_sha(candidate_path),
                          'output_path':str(output),'output_sha256':_sha(output)}
                if phase != 'invalid_pointer': _event(receipt, {**candidate,'status':'different'} if phase=='changed_receipt' else candidate)
                if phase in ('receipt_and_pointer','invalid_pointer'): _event(pointer,candidate)
                old_receipt=receipt.read_bytes() if receipt.exists() else None
                with patch('scripts.resolve_recovered_delivery_backend.verify_delivery_receipt_candidate',return_value=verified):
                    if phase in ('invalid_pointer','changed_receipt'):
                        with self.assertRaises(ValueError):
                            recover_recovered_delivery_publication(job,str(job/'assembly-plan.json'),'c'*64,journal)
                        self.assertEqual(receipt.read_bytes() if receipt.exists() else None,old_receipt)
                        self.assertFalse((attempt/'publication-verified.json').exists())
                    else:
                        result=recover_recovered_delivery_publication(job,str(job/'assembly-plan.json'),'c'*64,journal)
                        self.assertEqual(result,candidate); self.assertEqual(receipt.read_bytes(),old_receipt)
                        self.assertEqual(validate_published_recovered_delivery(job,job,'c'*64,candidate)['output_path'],str(output))

    def test_official_render_route_accepts_only_recovered_prepared_music(self):
        from scripts.resolve_production_backend import execute_official_business
        from scripts.resolve_task_backend import OFFICIAL
        params={'plan_path':'/workspace/work/job/assembly-plan.json','plan_sha256':'a'*64,'audio_mode':'prepared_music'}
        prepared={'native_session_retired':True,'final_film':False,'readiness':{'native_journal':'/native'}}
        with patch('scripts.resolve_task_backend._has_backend_marker',return_value=True), \
             patch('scripts.resolve_production_backend.task_backend',return_value={'backend':OFFICIAL}), \
             patch('scripts.openmontage_preview.load_job',return_value=(Path('/workspace/work/job'),{},{})), \
             patch('scripts.resolve_color_lineage.bind_color_lineage'), \
             patch('scripts.resolve_production_backend._read',return_value={'source_color_variant':{'publication_kind':'checkpoint_recovery'}}), \
             patch('scripts.resolve_recovered_delivery_backend.prepare_recovered_music_delivery',new=AsyncMock(return_value=prepared)) as run, \
             patch('scripts.resolve_recovered_delivery_backend.publish_recovered_delivery',return_value={'status':'rendered_pending_review'}) as publish:
            result=asyncio.run(execute_official_business('/workspace','render_final',params))
            self.assertEqual(result['status'],'rendered_pending_review'); run.assert_awaited_once(); publish.assert_called_once()
            with self.assertRaises(ValueError):
                asyncio.run(execute_official_business('/workspace','render_final',{**params,'audio_mode':'picture_only'}))

    def test_official_render_route_recovers_partial_publication_without_native_replay(self):
        from scripts.resolve_production_backend import execute_official_business, _event, _read
        from scripts.resolve_task_backend import OFFICIAL
        with tempfile.TemporaryDirectory() as temp:
            job=Path(temp).resolve(); attempt=job/'native-official-delivery'; attempt.mkdir()
            journal=job/('native-official-recovered-delivery-'+'a'*32); journal.mkdir()
            _event(attempt/'retirement-ready.json',{'format':'montage-delivery-retirement-ready-1',
                'status':'verified_for_session_retirement_pending_publication','job_id':job.name,
                'plan_sha256':'b'*64,'native_journal':str(journal)})
            params={'plan_path':str(job/'assembly-plan.json'),'plan_sha256':'b'*64,'audio_mode':'prepared_music'}
            def read(path,*args):
                if Path(path).name=='resolve-receipt.json': return {'source_color_variant':{'publication_kind':'checkpoint_recovery'}}
                return _read(path,*args)
            with patch('scripts.resolve_task_backend._has_backend_marker',return_value=True), \
                 patch('scripts.resolve_production_backend.task_backend',return_value={'backend':OFFICIAL}), \
                 patch('scripts.openmontage_preview.load_job',return_value=(job,{},{})), \
                 patch('scripts.resolve_color_lineage.bind_color_lineage'), \
             patch('scripts.openmontage_preview.load_job',return_value=(Path('/workspace/work/job'),{},{})), \
             patch('scripts.resolve_color_lineage.bind_color_lineage'), \
                 patch('scripts.resolve_production_backend._read',side_effect=read), \
                 patch('scripts.resolve_recovered_delivery_backend.prepare_recovered_music_delivery',new=AsyncMock()) as native, \
                 patch('scripts.resolve_recovered_delivery_backend.recover_recovered_delivery_publication',
                       return_value={'status':'rendered_pending_review'}) as recover:
                result=asyncio.run(execute_official_business(job,'render_final',params))
                self.assertEqual(result['status'],'rendered_pending_review'); native.assert_not_awaited(); recover.assert_called_once()

    def test_partial_publication_status_requires_bound_evidence_and_prefix(self):
        from scripts.resolve_recovered_delivery_backend import delivery_publication_recovery_state
        from scripts.resolve_production_backend import _event, _sha
        with tempfile.TemporaryDirectory() as temp:
            job=Path(temp).resolve(); attempt=job/'native-official-delivery'; attempt.mkdir()
            journal=job/('native-official-recovered-delivery-'+'a'*32); journal.mkdir()
            retired=journal/'retired-authority.json'; _event(retired,{'retired':True})
            folder=job/'final-test'; folder.mkdir(); receipt=folder/'operation.json'; pointer=job/'final-current.json'
            candidate={'job_id':job.name,'plan_sha256':'b'*64,'status':'rendered_pending_review',
                'audio_mode':'prepared_music','final_film':False,'output_path':str(folder/'Film.mp4'),
                'receipt_path':str(receipt),'official_delivery':{'native_journal':str(journal)}}
            _event(attempt/'publication-candidate.json',candidate)
            names=('evidence-prepared.json','evidence-validated.json','publication-ready.json')
            for name in names: _event(attempt/name,{'evidence':name})
            files={name:_sha(attempt/name) for name in (*names,'publication-candidate.json')}
            _event(attempt/'retirement-ready.json',{'format':'montage-delivery-retirement-ready-1',
                'status':'verified_for_session_retirement_pending_publication','job_id':job.name,
                'plan_sha256':'b'*64,'native_journal':str(journal),'session_sha256':_sha(retired),
                'files':files,'final_film':False})
            state=lambda: delivery_publication_recovery_state(job,'b'*64)
            self.assertEqual(state(),'publication_recovery_pending')
            _event(receipt,candidate); self.assertEqual(state(),'publication_recovery_pending')
            _event(pointer,candidate); self.assertEqual(state(),'publication_recovery_pending')
            receipt.unlink(); self.assertEqual(state(),'publication_recovery_blocked')
            _event(receipt,candidate); retired.unlink(); self.assertEqual(state(),'publication_recovery_blocked')

    def test_official_final_reader_requires_independent_delivery_validation(self):
        from scripts.openmontage_preview import load_final_receipt
        from scripts.resolve_production_backend import _event
        from scripts.resolve_task_backend import OFFICIAL
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve(); job=root/'work'/'job'; job.mkdir(parents=True)
            folder=job/'final'; folder.mkdir(); receipt=folder/'operation.json'
            value={'job_id':job.name,'plan_sha256':'a'*64,'receipt_path':str(receipt),
                   'official_delivery':{'fixture':True}}
            _event(receipt,value); _event(job/'final-current.json',value)
            with patch('scripts.resolve_task_backend._has_backend_marker',return_value=True), \
                 patch('scripts.resolve_task_backend.task_backend',return_value={'backend':OFFICIAL}), \
                 patch('scripts.resolve_recovered_delivery_backend.validate_published_recovered_delivery',
                       side_effect=ValueError('unverified')):
                with self.assertRaisesRegex(ValueError,'unverified'): load_final_receipt(job,'a'*64)


if __name__ == '__main__': unittest.main()
