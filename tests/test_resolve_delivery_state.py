"""Adversarial checks for the offline official delivery state guard."""
import tempfile
import unittest
import json
import hashlib
import asyncio
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from scripts.resolve_delivery_backend import DeliveryJobState, DeliveryAttemptJournal, recover_delivery_for_read_only, inspect_completed_delivery, OfficialDeliveryWriteMixin, bind_recovered_music_delivery, validate_delivery_write_ledger, validate_delivery_completion_ledger, validate_delivery_native_chain, independently_inspect_delivery_output


class DeliveryStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.job = Path(self.temp.name).resolve()
        self.folder = self.job / ('final-' + 'a' * 32)
        self.folder.mkdir()
        self.output = self.folder / 'Film.mp4'

    def state(self):
        return DeliveryJobState(self.job, 'b' * 64, self.output, timeline_id='id',
                                timeline_name='timeline', start_frame=100, end_frame=124,
                                fps=24, with_audio=True)

    def created(self):
        return {'success': True, 'job_id': 'new', 'before_job_ids': ['old'],
                'format_binding':{'format':'mp4','codec':'H264','format_label':'MP4','codec_label':'H.264'},
                'after_job_ids': ['old', 'new'], 'job': {
                    'JobId': 'new', 'TargetDir': str(self.folder), 'OutputFilename': 'Film.mp4',
                    'TimelineName': 'timeline', 'RenderMode': 'Single clip', 'MarkIn': 100,
                    'MarkOut': 123, 'FormatWidth': 1920, 'FormatHeight': 1080,
                    'FrameRate': '24', 'IsExportVideo': True, 'IsExportAudio': True,
                    'VideoCodec': 'H.264', 'VideoFormat': 'MP4'}}

    def recover(self, **changes):
        params = {'timeline_id':'id', 'timeline_name':'timeline', 'start_frame':100, 'end_frame':124,
                  'fps':24, 'with_audio':True}
        params.update(changes)
        return recover_delivery_for_read_only(self.job, 'b' * 64, self.output, **params)

    def test_one_job_completion_still_needs_file_inspection(self):
        state = self.state()
        state.create_intent()
        state.accept_created(self.created())
        intent = state.start_intent()
        self.assertEqual(intent['job_id'], 'new')
        self.assertEqual(intent['bound_job'], self.created()['job'])
        state.accept_started({'success': True, 'job_id': 'new'})
        self.assertEqual(state.status_intent()['bound_job'], self.created()['job'])
        with self.assertRaises(ValueError): state.start_intent()
        observation = {'job_id': 'new', 'rendering': True,
                       'status': {'JobStatus': 'Complete', 'CompletionPercentage': 100}}
        self.assertEqual(state.observe(observation)['status'], 'complete_waiting_renderer_idle')
        observation['rendering'] = False
        result = state.observe(observation)
        self.assertEqual(result['status'], 'complete_pending_file_inspection')
        self.assertFalse(result['final_film'])
        observation['status']['CompletionPercentage'] = 99
        with self.assertRaises(ValueError): state.observe(observation)
        observation['job_id'] = 'other'
        with self.assertRaises(ValueError): state.observe(observation)

    def test_unknown_start_is_never_replayed_or_accepted_as_finished(self):
        state = self.state(); state.create_intent(); state.accept_created(self.created())
        state.start_intent(); state.mark_unknown()
        with self.assertRaises(ValueError): state.start_intent()
        result = state.observe({'job_id': 'new', 'rendering': False,
                                'status': {'JobStatus': 'Complete', 'CompletionPercentage': 100}})
        self.assertEqual(result['status'], 'complete_requires_reconciliation')
        self.assertFalse(result['final_film'])

    def test_unknown_create_cannot_be_replayed_or_polled_without_identity(self):
        state = self.state(); state.create_intent(); state.mark_unknown()
        with self.assertRaises(ValueError): state.create_intent()
        with self.assertRaises(ValueError): state.observe({})

    def test_creation_rejects_wrong_timeline_range_or_extra_job(self):
        for mutation in ('timeline', 'range', 'extra', 'codec'):
            with self.subTest(mutation=mutation):
                state = self.state(); state.create_intent(); value = self.created()
                if mutation == 'timeline': value['job']['TimelineName'] = 'other'
                if mutation == 'range': value['job']['MarkOut'] = 122
                if mutation == 'extra': value['after_job_ids'].append('unrelated')
                if mutation == 'codec': value['format_binding']['codec_label'] = 'Other'
                with self.assertRaises(ValueError): state.accept_created(value)
                with self.assertRaises(ValueError): state.create_intent()

    def test_existing_output_blocks_creation(self):
        state = self.state(); self.output.touch()
        with self.assertRaises(ValueError): state.create_intent()
        with self.assertRaises(ValueError): self.state()

    def test_output_created_between_job_creation_and_start_is_rejected(self):
        state = self.state(); state.create_intent(); state.accept_created(self.created())
        self.output.touch()
        with self.assertRaises(ValueError): state.start_intent()

    def test_durable_claim_blocks_reconstruction_and_records_dispatches(self):
        state = self.state(); journal = DeliveryAttemptJournal(state)
        journal.dispatch_create(); journal.accept_created(self.created())
        journal.dispatch_start(); journal.accept_started({'success': True, 'job_id': 'new'})
        for name in ('binding.json', 'create-dispatched.json', 'create-verified.json',
                     'start-dispatched.json', 'start-verified.json'):
            self.assertTrue((journal.directory / name).is_file())
        with self.assertRaises(FileExistsError): DeliveryAttemptJournal(self.state())
        with self.assertRaises(ValueError): journal.dispatch_start()

    def test_failed_evidence_write_poisoned_and_claim_remains(self):
        state = self.state(); journal = DeliveryAttemptJournal(state)
        with patch('scripts.resolve_production_backend._event', side_effect=OSError('disk failed')):
            with self.assertRaises(OSError): journal.dispatch_create()
        with self.assertRaises(ValueError): journal.dispatch_create()
        with self.assertRaises(FileExistsError): DeliveryAttemptJournal(self.state())

    def test_crash_after_create_dispatch_cannot_open_fresh_attempt(self):
        state = self.state(); journal = DeliveryAttemptJournal(state); journal.dispatch_create()
        self.assertFalse((journal.directory / 'create-verified.json').exists())
        with self.assertRaises(FileExistsError): DeliveryAttemptJournal(self.state())

    def test_failed_start_evidence_never_permits_another_start(self):
        state = self.state(); journal = DeliveryAttemptJournal(state)
        journal.dispatch_create(); journal.accept_created(self.created()); journal.dispatch_start()
        with patch('scripts.resolve_production_backend._event', side_effect=OSError('disk failed')):
            with self.assertRaises(OSError): journal.accept_started({'success': True, 'job_id': 'new'})
        self.assertEqual(state.phase, 'unknown')
        with self.assertRaises(ValueError): journal.dispatch_start()
        with self.assertRaises(FileExistsError): DeliveryAttemptJournal(self.state())

    def test_recovery_is_read_only_even_after_output_appears(self):
        journal = DeliveryAttemptJournal(self.state()); journal.dispatch_create(); journal.accept_created(self.created())
        journal.dispatch_start(); journal.accept_started({'success': True, 'job_id': 'new'})
        self.output.touch()
        recovered = self.recover()
        self.assertEqual(recovered.status_intent()['job_id'], 'new')
        with self.assertRaises(ValueError): recovered.start_intent()
        result = recovered.observe({'job_id':'new', 'rendering':False,
                                    'status':{'JobStatus':'Complete', 'CompletionPercentage':100}})
        self.assertEqual(result['status'], 'complete_requires_reconciliation')
        with self.assertRaises(ValueError): self.recover(timeline_id='another')

    def test_recovery_rejects_missing_or_tampered_job_evidence(self):
        journal = DeliveryAttemptJournal(self.state()); journal.dispatch_create()
        with self.assertRaises(FileNotFoundError): self.recover()
        journal.accept_created(self.created()); journal.dispatch_start()
        path = journal.directory / 'start-dispatched.json'
        data = json.loads(path.read_text()); data['intent']['bound_job']['MarkOut'] = 99
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError): self.recover()

    def test_delivery_write_ledger_binds_both_native_operations(self):
        from scripts.resolve_production_backend import _event
        from scripts.resolve_production_actions import compile_production_action
        from scripts.resolve_task_backend import OFFICIAL
        from scripts.resolve_backend import canonical
        journal = DeliveryAttemptJournal(self.state())
        create = journal.dispatch_create(); created = self.created(); journal.accept_created(created)
        start = journal.dispatch_start(); started = {'success':True, 'job_id':'new'}; journal.accept_started(started)
        state = self.recover()
        native = self.job / ('native-official-recovered-delivery-' + 'f' * 32); native.mkdir()
        context = {'project_id':'project','timeline_id':'id'}
        binding = {'backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':'b' * 64,
                   'plan_path':str(self.job / 'assembly-plan.json'),'purpose':'deliver_recovered_music'}
        _event(native / 'binding.json', binding)
        before = {'context':context, 'rendering':False, 'structure':{'unchanged':True}}
        for number, (action, intent, ack) in enumerate((('delivery_create_job',create,created),
                                                        ('delivery_start_job',start,started)), 1):
            prefix = f'operation-{number:04d}'
            _, _, template = compile_production_action('render',action,intent,context,preflight=before)
            prepared = {**binding,'operation_id':prefix,'tool':'render','action':action,'params':intent,
                        'expected_context':context,'template_sha256':template,'preflight':before}
            after = {**before,'rendering':action == 'delivery_start_job'}
            _event(native / f'{prefix}.prepared.json',prepared)
            _event(native / f'{prefix}.dispatched.json',{**prepared,'dispatched_at':1})
            _event(native / f'{prefix}.observed.json',{'value':ack,'snapshot':after})
            _event(native / f'{prefix}.verified.json',{**prepared,'status':'verified','value':ack,'readback':after})
            _event(native / f'{prefix}.authority.json',{'format':'montage-active-native-write-1','backend':OFFICIAL,
                   'operation_id':prefix,'job_id':self.job.name,
                   'plan_sha256':'b' * 64,'journal_directory':str(native),'expected_context':context})
        result = validate_delivery_write_ledger(state, native, context)
        self.assertEqual(result['start_operation'], 'operation-0002')
        self.assertFalse(result['final_film'])
        intent = state.status_intent()
        _, _, template = compile_production_action('render','delivery_job_status',intent,context)
        status = {'job_id':'new', 'rendering':False, 'status':{'JobStatus':'Complete','CompletionPercentage':100}}
        _event(journal.directory / 'status-00001.json', {'intent':intent,'value':status,
            'result':{'status':'complete_pending_file_inspection','job_id':'new','final_film':False},
            'template_sha256':template, 'actual_context':context,'completion_snapshot':before,
            'completion_snapshot_sha256':hashlib.sha256(canonical(before)).hexdigest()})
        self.output.write_bytes(b'exact completed output')
        _event(journal.directory / 'technical-inspection.json', {'status':'technical_streams_verified_pending_visual_audio_review',
            'job_id':'new','path':str(self.output),'size_bytes':self.output.stat().st_size,
            'sha256':hashlib.sha256(self.output.read_bytes()).hexdigest(),'decode_status':'passed','final_film':False,
            'streams':{'video_frames':24,'video_fps':24,'audio_codec':'aac','audio_sample_rate':48000,'audio_channels':2}})
        completion = validate_delivery_completion_ledger(state, native, context)
        self.assertEqual(completion['status'],'delivery_completion_evidence_consistent_pending_review')
        technical = json.loads((journal.directory/'technical-inspection.json').read_text())
        with patch('scripts.resolve_delivery_backend.inspect_completed_delivery', return_value=technical) as inspect:
            independent = independently_inspect_delivery_output(state, native, context, {})
            self.assertFalse(independent['final_film'])
            self.assertEqual(inspect.call_args.args[0].phase, 'poll')
            self.assertEqual(state.phase, 'unknown')
        with patch('scripts.resolve_delivery_backend.inspect_completed_delivery', return_value={**technical,'decode_status':'failed'}):
            with self.assertRaises(ValueError): independently_inspect_delivery_output(state, native, context, {})
        status_path = journal.directory / 'status-00001.json'
        saved_status = status_path.read_text(); altered_status = json.loads(saved_status)
        altered_status['completion_snapshot']['structure']['unchanged'] = False
        status_path.write_text(json.dumps(altered_status))
        with self.assertRaises(ValueError): validate_delivery_completion_ledger(state, native, context)
        status_path.write_text(saved_status)
        self.output.write_bytes(b'altered completed output')
        with self.assertRaises(ValueError): validate_delivery_completion_ledger(state, native, context)
        changed = native / 'operation-0002.observed.json'
        value = json.loads(changed.read_text()); value['value']['job_id'] = 'other'; changed.write_text(json.dumps(value))
        with self.assertRaises(ValueError): validate_delivery_write_ledger(state, native, context)

    def test_full_native_chain_rejects_unresolved_trailing_operation(self):
        from scripts.resolve_production_backend import _event, _sha
        from scripts.resolve_production_actions import compile_production_action
        from scripts.resolve_task_backend import OFFICIAL
        attempt = DeliveryAttemptJournal(self.state()); create = attempt.dispatch_create(); created = self.created()
        attempt.accept_created(created); start = attempt.dispatch_start(); started = {'success':True,'job_id':'new'}
        attempt.accept_started(started); state = self.recover()
        journal = self.job / ('native-official-recovered-delivery-' + 'f'*32); journal.mkdir()
        context = {'project_id':'project','timeline_id':'id'}
        binding = {'backend':OFFICIAL,'job_id':self.job.name,'plan_sha256':'b'*64,
                   'plan_path':str(self.job/'assembly-plan.json'),'purpose':'deliver_recovered_music'}
        _event(journal/'binding.json',binding)
        initial = journal/'CurrentGradeReadback.drp'; final = journal/'AfterDeliveryGradeReadback.drp'
        clock = self.job/'clock.fcpxml'
        for file in (initial, final, clock): file.write_bytes(b'fixture')
        for name in ('checkpoint-proof.json','after-delivery-grade-proof.json'): _event(journal/name, {'proof':True})
        grade_ack = {'success':True,'project_id':'project','with_stills_and_luts':True}
        def grade(path, proof):
            return ({'name':'project','path':str(path),'expected_project_id':'project'},grade_ack,
                    {'path':str(path),'sha256':_sha(path),'with_stills_and_luts':True,'grade_proof_sha256':_sha(journal/proof)})
        operations = [(('project_manager','export_recovery_project'),*grade(initial,'checkpoint-proof.json')),
                      (('timeline','export'),{'path':str(clock),'format':'fcpxml'},
                       {'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'},
                       {'path':str(clock),'sha256':_sha(clock)}),
                      (('render','delivery_create_job'),create,created,None),
                      (('render','delivery_start_job'),start,started,None),
                      (('project_manager','export_recovery_project'),*grade(final,'after-delivery-grade-proof.json'))]
        snapshot = {'context':context,'rendering':False,'structure':{'same':True}}
        for i, (key,params,ack,artifact) in enumerate(operations,1):
            prefix=f'operation-{i:04d}'; _,_,template=compile_production_action(*key,params,context,preflight=snapshot)
            prepared={**binding,'operation_id':prefix,'tool':key[0],'action':key[1], 'params':params,
                      'expected_context':context,'template_sha256':template,'preflight':snapshot}
            _event(journal/f'{prefix}.prepared.json',prepared)
            _event(journal/f'{prefix}.dispatched.json',{**prepared,'dispatched_at':1})
            _event(journal/f'{prefix}.observed.json',{'value':ack,'snapshot':snapshot})
            verified={**prepared,'status':'verified','value':ack,'readback':snapshot}
            if artifact is not None: verified['artifact']=artifact
            _event(journal/f'{prefix}.verified.json',verified)
            _event(journal/f'{prefix}.authority.json',{'format':'montage-active-native-write-1','backend':OFFICIAL,
                   'operation_id':prefix,'job_id':self.job.name,'plan_sha256':'b'*64,
                   'journal_directory':str(journal),'expected_context':context})
        self.assertEqual(validate_delivery_native_chain(state,journal,context)['operation_count'],5)
        _event(journal/'operation-0006.prepared.json',{'unfinished':True})
        with self.assertRaises(ValueError): validate_delivery_native_chain(state,journal,context)

    def test_completed_file_inspection_checks_streams_and_rejects_frame_mismatch(self):
        state = self.state(); state.create_intent(); state.accept_created(self.created())
        state.start_intent(); state.accept_started({'success':True, 'job_id':'new'})
        self.output.write_bytes(b'example output')
        observation = {'job_id':'new', 'rendering':False,
                       'status':{'JobStatus':'Complete', 'CompletionPercentage':100}}
        receipt = {'timeline_fps':24, 'timeline_items':[{'start':100, 'end':124}]}
        raw = {'format':{'format_name':'mov,mp4,m4a,3gp,3g2,mj2'}, 'streams':[
            {'codec_type':'video', 'codec_name':'h264', 'width':1920, 'height':1080,
             'avg_frame_rate':'24/1', 'nb_frames':'24', 'duration':'1.0', 'start_time':'0'},
            {'codec_type':'audio', 'codec_name':'aac', 'sample_rate':'48000', 'channels':2,
             'duration':'1.0', 'start_time':'0'}]}
        with patch('scripts.openmontage_audio.run_command', return_value=SimpleNamespace(stdout=json.dumps(raw))):
            result = inspect_completed_delivery(state, observation, receipt)
        self.assertEqual(result['streams']['video_frames'], 24)
        self.assertEqual(result['decode_status'], 'passed')
        self.assertFalse(result['final_film'])
        raw['streams'][0]['nb_frames'] = '23'
        with patch('scripts.openmontage_audio.run_command', return_value=SimpleNamespace(stdout=json.dumps(raw))):
            with self.assertRaises(ValueError): inspect_completed_delivery(state, observation, receipt)
        raw['streams'][0]['nb_frames'] = '24'
        with patch('scripts.openmontage_audio.run_command', side_effect=[SimpleNamespace(stdout=json.dumps(raw)), ValueError('decode failed')]):
            with self.assertRaisesRegex(ValueError, 'decode failed'):
                inspect_completed_delivery(state, observation, receipt)
        raw['streams'][0]['tags'] = {'timecode': '00:00:04:04'}
        tmcd = {'codec_type': 'data', 'codec_tag_string': 'tmcd', 'nb_frames': '1', 'avg_frame_rate': '12288/512',
                'start_time': '0', 'duration': '1', 'tags': {'timecode': '00:00:04:04'}}
        raw['streams'].append(tmcd)
        with patch('scripts.openmontage_audio.run_command', return_value=SimpleNamespace(stdout=json.dumps(raw))):
            self.assertEqual(inspect_completed_delivery(state, observation, receipt)['streams']['timecode'], '00:00:04:04')
        for invalid in ({'codec_tag_string': 'bin_data'}, {'tags': {'timecode': '00:00:04:05'}}, {'avg_frame_rate': '25/1'}):
            raw['streams'][-1] = {**tmcd, **invalid}
            with patch('scripts.openmontage_audio.run_command', return_value=SimpleNamespace(stdout=json.dumps(raw))):
                with self.assertRaisesRegex(ValueError, 'timecode track'):
                    inspect_completed_delivery(state, observation, receipt)

    def test_native_mixin_requires_owned_session_and_records_bound_write(self):
        from scripts.resolve_production_backend import _event
        import os
        (self.job / 'work').mkdir(); directory = self.job / 'native-session'; directory.mkdir()
        async def guarded_write(inner, tool, action, params):
            snapshot = {'context': inner.expected_context, 'rendering': False, 'unchanged': 1}
            inner._validate(tool, action, params, snapshot)
            value = self.created()
            inner._verify(tool, action, params, value, snapshot, dict(snapshot))
            return value
        class Backend(OfficialDeliveryWriteMixin):
            def _delivery_gate(inner, snapshot): pass
        b = Backend(); b.workspace = self.job; b.job = self.job; b.digest = 'b' * 64
        b.directory = directory; b.context = b.expected_context = {'project_id':'project', 'timeline_id':'id'}
        b.lease = object(); b.client = object(); b.unknown = False
        b.delivery_attempt = DeliveryAttemptJournal(self.state())
        _event(self.job / 'work' / '.resolve-official-native-session.json',
               {'job_id':self.job.name, 'plan_sha256':b.digest, 'journal_directory':str(directory), 'owner_pid':os.getpid()})
        with patch('scripts.resolve_production_backend.OfficialProductionBackend._write', new=guarded_write):
            self.assertEqual(asyncio.run(b._delivery_write('delivery_create_job'))['job_id'], 'new')
        self.assertTrue((b.delivery_attempt.directory / 'create-verified.json').is_file())
        with self.assertRaises(ValueError): asyncio.run(b._delivery_write('delivery_create_job'))
        with patch('scripts.resolve_task_backend._read', return_value={'job_id':'other'}), \
             patch('scripts.resolve_production_backend.OfficialProductionBackend._write', new=guarded_write):
            with self.assertRaises(ValueError): asyncio.run(b._delivery_write('delivery_start_job'))
        self.assertTrue(b.unknown)

    def test_start_rechecks_output_after_the_expensive_host_gate_before_native_call(self):
        from scripts.resolve_production_backend import _event
        import os
        (self.job/'work').mkdir();directory=self.job/'native-session';directory.mkdir()
        state=self.state();attempt=DeliveryAttemptJournal(state);attempt.dispatch_create();attempt.accept_created(self.created())
        calls=[]
        class Backend(OfficialDeliveryWriteMixin):
            def _delivery_gate(inner,snapshot):
                state.output.write_bytes(b'foreign output inserted after start intent')
        b=Backend();b.workspace=self.job;b.job=self.job;b.digest='b'*64;b.directory=directory
        b.context=b.expected_context={'project_id':'project','timeline_id':'id'}
        b.lease=object();b.client=object();b.unknown=False;b.delivery_attempt=attempt
        _event(self.job/'work/.resolve-official-native-session.json',{'job_id':self.job.name,
            'plan_sha256':b.digest,'journal_directory':str(directory),'owner_pid':os.getpid()})
        async def dispatch(inner,tool,action,params):
            inner._validate(tool,action,params,{'context':inner.expected_context,'rendering':False})
            calls.append(action)
        with patch('scripts.resolve_production_backend.OfficialProductionBackend._write',new=dispatch):
            with self.assertRaisesRegex(ValueError,'output already exists'):
                asyncio.run(b._delivery_write('delivery_start_job'))
        self.assertEqual(calls,[]);self.assertTrue(b.unknown)
        self.assertEqual(state.output.read_bytes(),b'foreign output inserted after start intent')

    def test_started_ack_rechecks_directory_identity_but_allows_new_render_bytes(self):
        state=self.state();state.create_intent();state.accept_created(self.created());state.start_intent()
        state.output.write_bytes(b'render may write immediately after StartRendering')
        state.accept_started({'success':True,'job_id':'new'})
        self.assertEqual(state.phase,'poll')

    def test_delivery_binding_requires_picture_music_and_no_previous_attempt(self):
        from scripts.resolve_production_backend import _event
        plan = self.job / 'assembly-plan.json'; _event(plan, {'plan': 1})
        receipt = {'project':{'id':'project'}, 'working_timeline':{'id':'id'}}
        _event(self.job / 'resolve-receipt.json', receipt)
        picture = {'status':'verified'}; picture_path = self.job / 'review.json'; _event(picture_path, picture)
        _event(self.job / 'picture-check-current.json', {'plan_sha256':'b' * 64, 'receipt_path':str(picture_path)})
        journal = self.job / 'music-journal'; journal.mkdir()
        candidate = {'status':'soundtrack_applied_pending_listening_render', 'working_timeline_id':'id',
                     'official_music':{'journal_directory':str(journal)}}
        _event(self.job / 'music-apply-attempt.json', candidate)
        _event(journal / 'music-publication.prepared.json', {'candidate':candidate, 'final_snapshot':{
            'context':{'project_id':'project', 'timeline_id':'id'}, 'rendering':False}})
        with patch('scripts.openmontage_preview.load_job', return_value=(self.job, {}, receipt)), \
             patch('scripts.openmontage_preview.checked_picture', return_value=picture), \
             patch('scripts.resolve_music_publication.validated_music_publication', return_value={
                 'candidate': candidate, 'final_snapshot': {'context':{'project_id':'project','timeline_id':'id'}, 'rendering':False},
                 'ledger': {'status':'verified'}, 'anchors': {}}):
            result = bind_recovered_music_delivery(self.job, str(plan), 'b' * 64)
            self.assertFalse(result['fresh_live_proof']); self.assertFalse(result['final_film'])
            (self.job / 'final-current.json').touch()
            with self.assertRaises(ValueError): bind_recovered_music_delivery(self.job, str(plan), 'b' * 64)


if __name__ == '__main__': unittest.main()
