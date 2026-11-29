"""Official soundtrack preflight never authorizes a Resolve write."""
import hashlib
import os
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from scripts.resolve_music_backend import (bind_official_soundtrack_inputs, verify_music_track_transition,
                                            verify_music_import_transition, verify_music_append_transition,
                                            verify_music_source_times, verify_music_backup)
from scripts.resolve_music_backend import (MusicMutationSequence, RecoveredMusicBackend, run_recovered_music_steps,
                                            validate_recovered_music_ledger, validate_published_recovered_music,
                                            apply_recovered_music)
from scripts.resolve_backend import canonical
from scripts.resolve_task_backend import OFFICIAL


class SoundtrackBindingTests(unittest.TestCase):
    def test_music_consumer_rejects_non_recovery_proof_before_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); backend = SimpleNamespace(job=job,_bind_environment=lambda:None)
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend', return_value=backend):
                with self.assertRaisesRegex(ValueError, 'no recovered native proof'):
                    validate_published_recovered_music(job, job, 'digest', {'official_music': {'format': 'plain'}})

    def test_music_ledger_rejects_unclosed_or_extra_native_operations(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); journal = job / 'journal'; journal.mkdir()
            path = journal / 'music-track-publication.json'; path.write_text(json.dumps({'native_operations': 7})); path.chmod(0o600)
            prepared = {'candidate': {'job_id': job.name, 'plan_sha256': 'digest',
                                      'status': 'soundtrack_applied_pending_listening_render',
                                      'audio_review': 'audio_not_reviewed', 'final_film': False}, 'native_ledger': {}}
            with self.assertRaisesRegex(ValueError, 'missing or extra'):
                validate_recovered_music_ledger(job, job, journal, prepared, {'plan_sha256': 'digest'}, {})

    def test_official_unsealed_soundtrack_receipt_cannot_be_consumed(self):
        from scripts.openmontage_audio import applied_music_state
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); folder = job / 'music-apply-test'; folder.mkdir()
            path = folder / 'operation.json'
            value = {'job_id': job.name, 'plan_sha256': 'digest', 'receipt_path': str(path),
                     'status': 'soundtrack_applied_pending_listening_render'}
            path.write_text(json.dumps(value)); (job / 'music-apply-attempt.json').write_text(json.dumps(value))
            (job / 'resolve-receipt.json').write_text('{}')
            with patch('scripts.resolve_task_backend._has_backend_marker', return_value=True):
                with self.assertRaisesRegex(ValueError, 'not been independently verified'):
                    applied_music_state(job, 'digest')
                (job / 'resolve-receipt.json').write_text(json.dumps({'source_color_variant': {'publication_kind': 'checkpoint_recovery'}}))
                with patch('scripts.resolve_music_publication.validated_music_publication', side_effect=ValueError('proof rejected')) as validator:
                    with self.assertRaisesRegex(ValueError, 'proof rejected'):
                        applied_music_state(job, 'digest')
                    validator.assert_called_once()
            with patch('scripts.resolve_task_backend._has_backend_marker', return_value=False), \
                 patch('scripts.openmontage_audio_recovery.recovered_application', return_value=None):
                self.assertEqual(applied_music_state(job, 'digest')['music_apply_status'], value['status'])

    def test_unpublished_official_native_attempt_is_not_empty_audio(self):
        from scripts.openmontage_audio import applied_music_state
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); (job / 'music-native-attempt.json').write_text('{}')
            with patch('scripts.resolve_task_backend._has_backend_marker', return_value=True):
                value = applied_music_state(job, 'digest')
                self.assertEqual(value['music_apply_status'], 'official_music_requires_inspection')
                self.assertEqual(value['music_reconciliation_state'], 'blocked')

    def test_preflight_binds_review_and_audio_and_rejects_replaced_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); job = root / 'work' / 'job'; job.mkdir(parents=True)
            plan = job / 'assembly-plan.json'; plan.write_text('{}'); plan.chmod(0o600)
            receipt = {'timeline_fps': 24, 'timeline_items': [{'start': 0, 'end': 24}]}
            picture = {'status': 'fixture'}; review = job / 'picture-check.json'
            def write(path, value): path.write_text(json.dumps(value)); path.chmod(0o600)
            write(job / 'resolve-receipt.json', receipt); write(review, picture)
            write(job / 'picture-check-current.json', {'plan_sha256': 'digest', 'receipt_path': str(review)})
            folder = job / 'music-a'; folder.mkdir(); audio = folder / 'Soundtrack.wav'; audio.write_bytes(b'pcm')
            music_path = folder / 'operation.json'; digest = hashlib.sha256(b'pcm').hexdigest()
            rate = {'numerator': 24, 'denominator': 1, 'frames': 24}
            music = {'soundtrack_path': str(audio), 'soundtrack_sha256': digest,
                     'timeline_rate': rate, 'duration_seconds': 1.0}
            write(music_path, music); write(job / 'music-current.json', music)
            state = {'music_receipt_path': str(music_path), 'soundtrack_path': str(audio)}
            probe = {'sample_rate': 48000, 'channels': 2, 'codec': 'pcm_s24le', 'size_bytes': 3, 'duration_seconds': 1.0}
            with patch('scripts.resolve_music_backend.task_backend', return_value={'backend': OFFICIAL}), \
                 patch('scripts.openmontage_preview.load_job', return_value=(job, {}, receipt)), \
                 patch('scripts.openmontage_preview.checked_picture', return_value=picture), \
                 patch('scripts.openmontage_audio.music_state', return_value=state), \
                 patch('scripts.openmontage_audio.audio_probe', return_value=probe) as probe_audio:
                binding = bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                self.assertEqual(binding['soundtrack_sha256'], digest)
                self.assertFalse(binding['write_authorized'])
                self.assertEqual(binding['audio_review'], 'audio_not_reviewed')
                claim = {'format':'montage-official-music-attempt-1','job_id':job.name,'plan_sha256':'digest',
                    'automatic_retry_allowed':False,'audio_review':'audio_not_reviewed','final_film':False}
                write(job / 'music-native-attempt.json', claim)
                with self.assertRaisesRegex(ValueError, 'already attempted'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                retained = bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path), _inspection_claim=claim)
                self.assertEqual(retained, binding); self.assertFalse(retained['write_authorized'])
                with self.assertRaisesRegex(ValueError, 'unpublished exact claim'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path),
                        _inspection_claim={**claim,'automatic_retry_allowed':True})
                (job / 'music-native-attempt.json').unlink()
                def concurrent_attempt(_):
                    (job / 'music-apply-attempt.json').write_text('{}')
                    return probe
                probe_audio.side_effect = concurrent_attempt
                with self.assertRaisesRegex(ValueError, 'already attempted'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                (job / 'music-apply-attempt.json').unlink(); probe_audio.side_effect = None
                audio.write_bytes(b'bad')
                with self.assertRaisesRegex(ValueError, 'bytes or filesystem identity'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                audio.write_bytes(b'pcm'); alias = folder / 'alias.wav'; alias.hardlink_to(audio)
                with self.assertRaisesRegex(ValueError, 'bytes or filesystem identity'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                alias.unlink()
                parent = job.parent / 'openmontage-app-parent'; original_dir = parent / 'music-original'
                original_dir.mkdir(parents=True); original = original_dir / 'operation.json'
                original_data = {'status': 'original'}; write(original, original_data)
                music['inherited_preparation'] = {'parent_job_id': parent.name, 'receipt_path': str(original),
                                                  'preparation': original_data}
                write(music_path, music); write(job / 'music-current.json', music)
                inherited_binding = bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                self.assertIn(str(original), inherited_binding['anchors'])
                def replace_parent(_):
                    write(original, {'status': 'changed'})
                    return probe
                probe_audio.side_effect = replace_parent
                with self.assertRaisesRegex(ValueError, 'exact parent task'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))
                probe_audio.side_effect = None; music.pop('inherited_preparation')
                music.pop('soundtrack_sha256'); write(music_path, music); write(job / 'music-current.json', music)
                with self.assertRaisesRegex(ValueError, 'content hash'):
                    bind_official_soundtrack_inputs(root, str(plan), 'digest', str(music_path))


class OfficialMusicTrackActionTests(unittest.TestCase):
    def test_music_attempt_claim_is_exclusive_and_keeps_original_video_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); audio = job / 'sound.wav'; audio.write_bytes(b'audio')
            audio_sha = hashlib.sha256(b'audio').hexdigest()
            binding = {'format': 'montage-official-soundtrack-input-binding-1', 'job_id': job.name,
                'write_authorized': False, 'anchors': {str(audio): audio_sha}, 'soundtrack_path': str(audio),
                'soundtrack_sha256': audio_sha, 'timeline_fps': 24.0, 'timeline_rate': {'numerator': 24, 'denominator': 1, 'frames': 24}}
            backend = object.__new__(RecoveredMusicBackend)
            backend.job = job; backend.workspace = job; backend.plan_path = job / 'assembly-plan.json'
            backend.digest = 'digest'; backend.music_receipt_path = 'receipt'; backend.music_input_binding = binding
            backend.context = backend.expected_context = {'project_id': 'project', 'timeline_id': 'timeline'}
            backend.metadata = {'context': backend.context, 'rendering': False, 'inspection': {'timeline_frame_rate': '24'},
                'structure': {'start_frame': 0, 'end_frame': 24, 'tracks': {'audio': {'track_count': 0, 'tracks': []}}}}
            backend.music_sequence = None; backend.owned_project_id = 'project'; backend.work_id = 'timeline'
            backend.receipt = {'project': {'name': 'project-name'}, 'timeline_fps': 24.0}
            backend.directory = job / 'journal'; backend._check_fresh_grade = lambda: None
            backend._check_anchors = lambda: None; backend._check_music_clock = lambda: None; backend._assert_live = lambda value: None
            with patch('scripts.resolve_music_backend.bind_official_soundtrack_inputs', return_value=binding):
                result = backend.begin_music_sequence()
                self.assertFalse(result['automatic_retry_allowed'])
                self.assertTrue((job / 'music-native-attempt.json').is_file())
                backend._check_music_claim()
                (job / 'music-native-attempt.json').write_text('{}')
                with self.assertRaisesRegex(ValueError, 'claim changed'):
                    backend._check_music_claim()
                with self.assertRaisesRegex(ValueError, 'one current'):
                    backend.begin_music_sequence()
            backend.media = {'/video': 'kept'}
            backend._check_inventory = lambda value: self.fail('assembly-only inventory checker must not run')
            backend._after_verified_action('media_pool', 'safe_import_media', {}, {}, {}, {})
            self.assertEqual(backend.media, {'/video': 'kept'})

    def test_music_sequence_closes_only_after_final_track_and_sample_time_readbacks(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); output = job / ('music-apply-' + 'a' * 32); output.mkdir()
            evidence = job / 'evidence'; evidence.write_bytes(b'bound')
            audio_path = job / 'sound.wav'; audio_path.write_bytes(b'audio'); audio_sha = hashlib.sha256(b'audio').hexdigest()
            binding = {'format': 'montage-official-soundtrack-input-binding-1', 'job_id': job.name,
                       'write_authorized': False, 'anchors': {str(evidence): hashlib.sha256(b'bound').hexdigest(), str(audio_path): audio_sha},
                       'timeline_rate': {'numerator': 24, 'denominator': 1, 'frames': 24}, 'timeline_fps': 24.0, 'soundtrack_path': str(audio_path), 'soundtrack_sha256': audio_sha,
                       'audio_probe': {'sample_rate': 48000, 'channels': 2, 'duration_seconds': 1.0}}
            before = {'context': {'project_id': 'project', 'timeline_id': 'timeline'}, 'rendering': False,
                      'inspection': {'timeline_frame_rate': '24'},
                      'inventory': {'clips': [{'id': 'video', 'name': 'v', 'file_path': '/v', 'fps': 24, 'frames': 24}]},
                      'structure': {'start_frame': 100, 'end_frame': 124, 'item_count': 1,
                          'tracks': {'video': {'tracks': [{'items': [{'timeline_item_id': 'picture'}]}]},
                                     'audio': {'track_count': 0, 'tracks': []}}}}
            backup = output / 'BeforeSoundtrack.drp'
            seq = MusicMutationSequence(job, binding, project_id='project', project_name='name', timeline_id='timeline',
                                        timeline_fps=24.0, backup_path=backup, snapshot=before)
            seq.authorize('project_manager', 'export_recovery_project',
                          {'name': 'name', 'path': str(backup), 'expected_project_id': 'project'}, before)
            backup.write_bytes(b'drp')
            with patch('scripts.resolve_music_backend._drp_artifact', return_value={
                    'path': str(backup), 'sha256': hashlib.sha256(b'drp').hexdigest()}):
                seq.accept(before, {'success': True, 'project_id': 'project', 'with_stills_and_luts': True})
            backup.write_bytes(b'tampered')
            with self.assertRaisesRegex(ValueError, 'backup changed'):
                seq.authorize('media_pool', 'safe_import_media', {'paths': [str(audio_path)]}, before)
            backup.write_bytes(b'drp')
            seq.authorize('media_pool', 'safe_import_media', {'paths': [str(audio_path)]}, before)
            imported = copy.deepcopy(before); imported['inventory']['clips'].append(
                {'id': 'music', 'name': 'm', 'file_path': str(audio_path), 'fps': 24, 'frames': ''})
            seq.accept(imported, {'success': True, 'count': 1,
                'clips': [{'id': 'music', 'name': 'm', 'file_path': str(audio_path)}]})
            seq.authorize('timeline', 'music_add_stereo_track', {'expected_count': 0}, imported)
            tracked = copy.deepcopy(imported); tracked['structure']['tracks']['audio'] = {
                'track_count': 1, 'tracks': [{'track_index': 1, 'item_count': 0, 'items': []}]}
            seq.accept(tracked, {'success': True, 'track_index': 1, 'sub_type': 'stereo'})
            track = {'index': 1, 'sub_type': 'Stereo', 'enabled': True, 'locked': False}
            seq.accept_track_readback(track, tracked)
            seq.authorize('timeline', 'music_append_soundtrack', {'clip_id': 'music', 'path': str(audio_path),
                'track_index': 1, 'end_frame': 24, 'expected_fps': 24.0}, tracked)
            appended = copy.deepcopy(tracked); appended['structure']['item_count'] += 1
            item = {'timeline_item_id': 'audio', 'track_type': 'audio', 'track_index': 1, 'item_index': 0,
                'start': 100, 'end': 124, 'duration': 24, 'source_start': 0, 'source_end': 24,
                'native_source_end': 22, 'media_pool_item_id': 'music', 'file_path': str(audio_path)}
            appended['structure']['tracks']['audio']['tracks'][0].update(item_count=1, items=[item])
            seq.accept(appended, {'success': True, 'track_index': 1, 'timeline_item_id': 'audio', 'media_pool_item_id': 'music'})
            times = {'timeline_item_id': 'audio', 'media_pool_item_id': 'music',
                     'source_start_seconds': 0.0, 'source_end_seconds': 1.0}
            with self.assertRaisesRegex(ValueError, 'outside the exact phase'):
                seq.accept_source_times(times, appended)
            seq.accept_track_readback(track, appended)
            result = seq.accept_source_times(times, appended)
            self.assertEqual(seq.phase, 'verified_pending_listening')
            self.assertEqual(result['audio_review'], 'audio_not_reviewed')

    def test_music_sequence_requires_backup_before_import_and_never_retries_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); output = job / ('music-apply-' + 'a' * 32); output.mkdir()
            evidence = job / 'evidence'; evidence.write_bytes(b'bound')
            audio_path = job / 'sound.wav'; audio_path.write_bytes(b'audio'); audio_sha = hashlib.sha256(b'audio').hexdigest()
            binding = {'format': 'montage-official-soundtrack-input-binding-1', 'job_id': job.name,
                       'write_authorized': False, 'anchors': {str(evidence): hashlib.sha256(b'bound').hexdigest(), str(audio_path): audio_sha},
                       'timeline_rate': {'numerator': 24, 'denominator': 1, 'frames': 24}, 'timeline_fps': 24.0, 'soundtrack_path': str(audio_path), 'soundtrack_sha256': audio_sha,
                       'audio_probe': {'sample_rate': 48000, 'channels': 2, 'duration_seconds': 1.0}}
            snapshot = {'context': {'project_id': 'project', 'timeline_id': 'timeline'}, 'rendering': False,
                        'inspection': {'timeline_frame_rate': '24'},
                        'structure': {'start_frame': 100, 'end_frame': 124, 'tracks': {'audio': {'track_count': 0, 'tracks': []}}}}
            sequence = MusicMutationSequence(job, binding, project_id='project', project_name='name',
                timeline_id='timeline', timeline_fps=24.0, backup_path=output / 'BeforeSoundtrack.drp', snapshot=snapshot)
            ntsc_binding = {**binding, 'timeline_fps': 29.97, 'timeline_rate': {'numerator': 30000, 'denominator': 1001, 'frames': 24}}
            ntsc_snapshot = {**snapshot, 'inspection': {'timeline_frame_rate': '29.97'}}
            MusicMutationSequence(job, ntsc_binding, project_id='project', project_name='name', timeline_id='timeline',
                timeline_fps=29.97, backup_path=output / 'BeforeSoundtrack.drp', snapshot=ntsc_snapshot)
            occupied = copy.deepcopy(snapshot)
            occupied['structure']['tracks']['audio'] = {'track_count': 1,
                'tracks': [{'track_index': 1, 'item_count': 1, 'items': [{'timeline_item_id': 'other'}]}]}
            backup_params = {'name': 'name', 'path': str(output / 'BeforeSoundtrack.drp'), 'expected_project_id': 'project'}
            with self.assertRaisesRegex(ValueError, 'audio must be empty'):
                MusicMutationSequence(job, binding, project_id='project', project_name='name',
                    timeline_id='timeline', timeline_fps=24.0, backup_path=output / 'BeforeSoundtrack.drp', snapshot=occupied)
            with self.assertRaisesRegex(ValueError, 'bound to its task'):
                MusicMutationSequence(job, binding, project_id='project', project_name='name', timeline_id='timeline',
                    timeline_fps=25.0, backup_path=output / 'BeforeSoundtrack.drp', snapshot=snapshot)
            alias = job / 'alias.wav'; alias.hardlink_to(audio_path)
            with self.assertRaisesRegex(ValueError, 'filesystem identity changed'):
                sequence.authorize('project_manager', 'export_recovery_project', backup_params, snapshot)
            alias.unlink()
            with self.assertRaisesRegex(ValueError, 'next exact phase'):
                sequence.authorize('media_pool', 'safe_import_media', {'paths': [str(audio_path)]}, snapshot)
            params = {'name': 'name', 'path': str(output / 'BeforeSoundtrack.drp'), 'expected_project_id': 'project'}
            sequence.authorize('project_manager', 'export_recovery_project', params, snapshot)
            sequence.mark_unknown()
            with self.assertRaisesRegex(ValueError, 'uncertain'):
                sequence.authorize('project_manager', 'export_recovery_project', params, snapshot)

    def test_music_backup_requires_exact_project_and_unchanged_native_state(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve(); folder = job / ('music-apply-' + 'a' * 32); folder.mkdir()
            path = folder / 'BeforeSoundtrack.drp'; path.write_bytes(b'fixture')
            before = {'context': {'project_id': 'project'}, 'rendering': False, 'picture': 'unchanged'}
            ack = {'success': True, 'project_id': 'project', 'with_stills_and_luts': True}
            with patch('scripts.resolve_music_backend._drp_artifact', return_value={'path': str(path), 'sha256': 'hash'}):
                self.assertFalse(verify_music_backup(job, path, 'project', before, before, ack)['restore_import_tested'])
                with self.assertRaisesRegex(ValueError, 'changed state'):
                    verify_music_backup(job, path, 'project', before, {**before, 'picture': 'changed'}, ack)

    def test_native_audio_source_times_require_exact_identity_and_half_sample_precision(self):
        structural = {'status': 'soundtrack_structure_verified', 'timeline_item_id': 'item'}
        times = {'timeline_item_id': 'item', 'media_pool_item_id': 'music',
                 'source_start_seconds': 0.0, 'source_end_seconds': 1.0}
        probe = {'sample_rate': 48000, 'channels': 2, 'duration_seconds': 1.0}
        result = verify_music_source_times(structural, times, media_id='music', technical_probe=probe)
        self.assertEqual(result['audio_review'], 'audio_not_reviewed')
        with self.assertRaisesRegex(ValueError, 'sample time'):
            verify_music_source_times(structural, {**times, 'source_end_seconds': 1.0 + 1 / 48000},
                                      media_id='music', technical_probe=probe)
        with self.assertRaisesRegex(ValueError, 'identity'):
            verify_music_source_times(structural, {**times, 'timeline_item_id': 'other'},
                                      media_id='music', technical_probe=probe)

    def test_atomic_audio_time_read_checks_both_native_identities(self):
        from scripts.resolve_production_actions import ACTION
        class Source:
            def GetUniqueId(self): return 'media'
        class Item:
            def GetUniqueId(self): return 'item'
            def GetMediaPoolItem(self): return Source()
            def GetSourceStartTime(self): return 0.0
            def GetSourceEndTime(self): return 1.0
        class Timeline:
            def GetItemListInTrack(self, kind, index): return [Item()]
        params = {'track_index': 1, 'clip_id': 'media', 'timeline_item_id': 'item'}
        scope = {'t': Timeline(), 'data': params}
        exec(ACTION['timeline_item', 'music_get_source_times'].body, scope)
        self.assertEqual(scope['value']['source_end_seconds'], 1.0)
        with self.assertRaisesRegex(ValueError, 'media identity'):
            exec(ACTION['timeline_item', 'music_get_source_times'].body,
                 {'t': Timeline(), 'data': {**params, 'clip_id': 'different'}})

    def test_music_transitions_reject_unrelated_picture_or_wrong_audio_identity(self):
        before = {'inventory': {'clips': [{'id': 'video', 'name': 'v', 'file_path': '/v', 'fps': 24, 'frames': 24}]},
                  'source_color': {'media_properties': {'video': {'File Path': '/v', 'Input Gamma': 'original'}}},
                  'structure': {'start_frame': 100, 'end_frame': 124, 'item_count': 1,
                                'tracks': {'video': {'tracks': [{'items': [{'timeline_item_id': 'picture'}]}]},
                                           'audio': {'track_count': 0, 'tracks': []}}}}
        imported = copy.deepcopy(before)
        audio = {'id': 'music', 'name': 'm', 'file_path': '/music.wav', 'fps': '24', 'frames': ''}
        imported['inventory']['clips'].append(audio)
        imported['source_color']['media_properties']['music'] = {'File Path': '/music.wav'}
        import_ack = {'success': True, 'count': 1, 'clips': [{'id': 'music', 'name': 'm', 'file_path': '/music.wav'}]}
        self.assertEqual(verify_music_import_transition(before, imported, import_ack,
                         soundtrack_path='/music.wav', expected_fps=24)['media_pool_item_id'], 'music')
        wrong_import = copy.deepcopy(imported); wrong_import['inventory']['clips'][0]['fps'] = 30
        with self.assertRaisesRegex(ValueError, 'unrelated'):
            verify_music_import_transition(before, wrong_import, import_ack, soundtrack_path='/music.wav', expected_fps=24)
        tracked = copy.deepcopy(imported); tracked['structure']['tracks']['audio'] = {
            'track_count': 1, 'tracks': [{'track_index': 1, 'item_count': 0, 'items': []}]}
        verify_music_track_transition(imported, tracked, {'success': True, 'track_index': 1, 'sub_type': 'stereo'})
        wrong_track = copy.deepcopy(tracked); wrong_track['structure']['tracks']['video']['tracks'][0]['items'] = []
        with self.assertRaisesRegex(ValueError, 'unrelated'):
            verify_music_track_transition(imported, wrong_track, {'success': True, 'track_index': 1, 'sub_type': 'stereo'})
        item = {'timeline_item_id': 'audio-item', 'track_type': 'audio', 'track_index': 1, 'item_index': 0,
                'start': 100, 'end': 124, 'duration': 24, 'source_start': 0, 'source_end': 24,
                'native_source_end': 22, 'media_pool_item_id': 'music', 'file_path': '/music.wav'}
        appended = copy.deepcopy(tracked); appended['structure']['item_count'] += 1
        appended['structure']['tracks']['audio']['tracks'][0].update(item_count=1, items=[item])
        ack = {'success': True, 'track_index': 1, 'timeline_item_id': 'audio-item', 'media_pool_item_id': 'music'}
        result = verify_music_append_transition(tracked, appended, ack, track_index=1,
                                                media_id='music', soundtrack_path='/music.wav')
        self.assertEqual(result['audio_review'], 'audio_not_reviewed')
        wrong = copy.deepcopy(appended); wrong['structure']['tracks']['video']['tracks'][0]['items'] = ['changed']
        with self.assertRaisesRegex(ValueError, 'unrelated'):
            verify_music_append_transition(tracked, wrong, ack, track_index=1, media_id='music', soundtrack_path='/music.wav')
        wrong = copy.deepcopy(appended); wrong['structure']['tracks']['audio']['tracks'][0]['items'][0]['media_pool_item_id'] = 'other'
        with self.assertRaisesRegex(ValueError, 'identity or record range'):
            verify_music_append_transition(tracked, wrong, ack, track_index=1, media_id='music', soundtrack_path='/music.wav')
        wrong = copy.deepcopy(appended); wrong['structure']['tracks']['audio']['tracks'][0]['items'][0]['source_start'] = False
        with self.assertRaisesRegex(ValueError, 'identity or record range'):
            verify_music_append_transition(tracked, wrong, ack, track_index=1, media_id='music', soundtrack_path='/music.wav')
        duplicate = dict(ack, timeline_item_id='picture')
        with self.assertRaisesRegex(ValueError, 'exactly one bound item'):
            verify_music_append_transition(tracked, appended, duplicate, track_index=1, media_id='music', soundtrack_path='/music.wav')

    def test_audio_append_rejects_invalid_ranges_and_existing_audio(self):
        from scripts.resolve_production_actions import ACTION, compile_production_action, ProductionActionError
        context = {'project_id': 'project', 'timeline_id': 'timeline'}
        params = {'clip_id': 'clip', 'path': '/local/sound.wav', 'track_index': 1,
                  'end_frame': 24, 'expected_fps': 24.0}
        spec, _, _ = compile_production_action('timeline', 'music_append_soundtrack', params, context, preflight={})
        self.assertTrue(spec.writes)
        for key, value in (('end_frame', True), ('end_frame', 0), ('expected_fps', float('nan')),
                           ('expected_fps', True), ('track_index', 0)):
            with self.subTest(key=key, value=value), self.assertRaises(ProductionActionError):
                compile_production_action('timeline', 'music_append_soundtrack', {**params, key: value},
                                          context, preflight={})
        class Timeline:
            def GetTrackCount(self, kind): return 1
            def GetItemListInTrack(self, kind, index): return [object()]
        with self.assertRaisesRegex(ValueError, 'exact empty'):
            exec(ACTION['timeline', 'music_append_soundtrack'].body,
                 {'t': Timeline(), 'data': params, 'integer': int})

    def test_audio_append_restores_native_page_and_playhead_without_relaxing_snapshot_checks(self):
        from scripts.resolve_production_actions import ACTION

        def run(*, page_failure=False, time_failure=False, foreign=False, view=None):
            class Resolve:
                page = 'color'
                def GetCurrentPage(self): return self.page
                def OpenPage(self, page):
                    if page_failure: return False
                    self.page = page
                    return True
            native = Resolve()
            class Clip:
                def GetUniqueId(self): return 'music'
                def GetClipProperty(self): return {'File Path': '/music.wav', 'FPS': '59.94'}
            clip = Clip()
            class Item:
                def GetUniqueId(self): return 'audio-item'
                def GetMediaPoolItem(self): return clip
                def GetStart(self): return 216000
                def GetEnd(self): return 217799
            item = Item()
            class Timeline:
                timecode = '01:00:06:00'
                rows = []
                def GetUniqueId(self): return 'timeline'
                def GetTrackCount(self, kind): return 1
                def GetItemListInTrack(self, kind, index): return self.rows
                def GetTrackSubType(self, kind, index): return 'stereo'
                def GetIsTrackEnabled(self, kind, index): return True
                def GetIsTrackLocked(self, kind, index): return False
                def GetStartFrame(self): return 216000
                def GetEndFrame(self): return 217799
                def GetCurrentTimecode(self): return self.timecode
                def SetCurrentTimecode(self, value):
                    if time_failure: return False
                    self.timecode = value
                    return True
            timeline = Timeline()
            class Pool:
                calls = 0
                def AppendToTimeline(self, rows):
                    self.calls += 1
                    native.page = 'edit'; timeline.timecode = '01:00:29:59'
                    timeline.rows = [item]
                    return [item]
            pool = Pool()
            project = SimpleNamespace(GetMediaPool=lambda: pool,
                GetCurrentTimeline=lambda: SimpleNamespace(GetUniqueId=lambda: 'other') if foreign else timeline)
            original = {'page': 'color', 'timecode': '01:00:06:00'} if view is None else view
            scope = {'resolve': native, 'p': project, 't': timeline, 'media': lambda _: clip,
                'integer': int, 'preflight': {'view': original}, 'data': {'clip_id': 'music',
                    'path': '/music.wav', 'track_index': 1, 'end_frame': 1799, 'expected_fps': 59.94}}
            try:
                exec(ACTION['timeline', 'music_append_soundtrack'].body, scope)
            except ValueError as error:
                return native, timeline, pool, scope, error
            return native, timeline, pool, scope, None

        native, timeline, pool, scope, error = run()
        self.assertIsNone(error)
        self.assertEqual((native.page, timeline.timecode, pool.calls), ('color', '01:00:06:00', 1))
        self.assertEqual(scope['value'], {'success': True, 'track_index': 1,
            'timeline_item_id': 'audio-item', 'media_pool_item_id': 'music'})
        for flags in ({'page_failure': True}, {'time_failure': True}, {'foreign': True}):
            with self.subTest(flags=flags):
                _, _, pool, scope, error = run(**flags)
                self.assertIsInstance(error, ValueError)
                self.assertEqual(pool.calls, 1)
                self.assertNotIn('value', scope)
        for view in ({}, {'page': 'invalid', 'timecode': '01:00:06:00'},
                     {'page': 'edit', 'timecode': '01:00:06:00'},
                     {'page': 'color', 'timecode': '01:00:07:00'},
                     {'page': 'color', 'timecode': '01:00:06:00', 'extra': True}):
            with self.subTest(view=view):
                _, _, pool, _, error = run(view=view)
                self.assertIsInstance(error, ValueError)
                self.assertEqual(pool.calls, 0)

    def test_stereo_action_requires_empty_tracks_and_roundtrips(self):
        from scripts.resolve_production_actions import ACTION, compile_production_action, ProductionActionError
        context = {'project_id': 'project', 'timeline_id': 'timeline'}
        spec, _, _ = compile_production_action('timeline', 'music_add_stereo_track', {'expected_count': 1},
                                                context, preflight={})
        self.assertTrue(spec.writes)
        for value in (True, -1, 256):
            with self.subTest(value=value), self.assertRaises(ProductionActionError):
                compile_production_action('timeline', 'music_add_stereo_track', {'expected_count': value},
                                          context, preflight={})
        class Timeline:
            def __init__(self, populated=False): self.tracks = [[object()] if populated else []]
            def GetTrackCount(self, kind): return len(self.tracks)
            def GetItemListInTrack(self, kind, index): return self.tracks[index - 1]
            def AddTrack(self, kind, subtype): self.tracks.append([]); return True
            def GetTrackSubType(self, kind, index): return 'stereo'
            def GetIsTrackEnabled(self, kind, index): return True
            def GetIsTrackLocked(self, kind, index): return False
        timeline = Timeline()
        scope = {'t': timeline, 'data': {'expected_count': 1}, 'integer': int}
        exec(ACTION['timeline', 'music_add_stereo_track'].body, scope)
        self.assertEqual(scope['value'], {'success': True, 'track_index': 2, 'sub_type': 'stereo'})
        with self.assertRaisesRegex(ValueError, 'contain existing items'):
            exec(ACTION['timeline', 'music_add_stereo_track'].body,
                 {'t': Timeline(populated=True), 'data': {'expected_count': 1}, 'integer': int})


class RecoveredMusicReadbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_business_entrypoint_orders_verification_before_retirement_and_consumption(self):
        calls = []; context = {'project_id': 'p', 'timeline_id': 't'}; candidate = {'status': 'fixture'}
        class Backend:
            client = object(); expected_context = context; job = Path('/job')
            async def __aenter__(self): calls.append('enter'); return self
            async def __aexit__(self, *args): calls.append('exit')
            async def _snapshot(self): calls.append('snapshot'); return {'fixture': True}
            def _assert_live(self, snapshot): calls.append('assert')
            async def export_grade_checkpoint(self): calls.append('grade')
            async def verify_source_clock(self): calls.append('clock')
            async def prepare_music_publication(self): calls.append('prepare'); return {'candidate': candidate}
            async def close_prepared_music_publication(self): calls.append('close')
            async def validate_music_before_retirement(self): calls.append('pre-retirement')
        backend = Backend()
        async def identity(*args): return {'database_type': 'Disk', 'resolve_version': '21.1.0', 'identity': context}
        async def run(instance): calls.append('native-steps')
        def validate(*args): calls.append('consumer')
        params = {'plan_path': '/plan', 'plan_sha256': 'digest', 'music_receipt_path': '/music'}
        with patch('scripts.resolve_music_backend.RecoveredMusicBackend', return_value=backend), \
             patch('scripts.resolve_official_actions.OfficialActions', return_value=identity), \
             patch('scripts.resolve_music_backend.run_recovered_music_steps', side_effect=run), \
             patch('scripts.resolve_music_backend.validate_published_recovered_music', side_effect=validate):
            self.assertEqual(await apply_recovered_music('/workspace', params), candidate)
        self.assertEqual(calls, ['enter', 'snapshot', 'assert', 'grade', 'clock', 'native-steps', 'prepare',
                                 'close', 'pre-retirement', 'exit', 'consumer'])

    async def test_publication_preparation_binds_full_sequence_without_publishing_pointer(self):
        from scripts.resolve_production_actions import compile_production_action
        with tempfile.TemporaryDirectory() as directory:
            workspace=Path(directory).resolve();job=workspace/'work'/('openmontage-app-'+'1'*32);job.mkdir(parents=True)
            journal = job / ('native-official-recovered-music-' + 'b' * 32); journal.mkdir()
            output = job / ('music-apply-' + 'a' * 32); output.mkdir()
            clocks = job / 'live-source-clock-evidence'; clocks.mkdir()
            context = {'project_id': 'project', 'timeline_id': 'timeline'}; digest = 'digest'
            item = {'name': 'music', 'timeline_item_id': 'audio', 'start': 0, 'end': 24, 'duration': 24,
                    'source_start': 0, 'native_source_end': 22}
            video = {'timeline_item_id': 'picture', 'source_start': 0, 'native_source_end': 24, 'right_offset': 0}
            video_track = {'tracks': [{'items': [video]}]}
            current = {'project': {'name': 'project-name'}, 'inspection': {'timeline_frame_rate': '24'},
                       'structure': {'tracks': {'video': video_track, 'audio': {'track_count': 1, 'tracks': [{'track_index': 1, 'items': [item]}]}}}}
            initial = {'project': {'name': 'project-name'}, 'inspection': {'timeline_frame_rate': '24'},
                       'structure': {'tracks': {'video': video_track, 'audio': {'track_count': 0, 'tracks': []}}}}
            backend = object.__new__(RecoveredMusicBackend)
            backend.job = job; backend.directory = journal; backend.digest = digest; backend.expected_context = context
            backend.clock_exports = 1; backend.sequence = 7; backend.music_publication = None
            backend.final_music_grade_proof = {'all_grade_bodies_match': True, 'checkpoint_sha256': 'final'}
            backend.music_receipt_path = str(job / 'music-receipt'); backend.work_id = 'timeline'
            backend.anchors = {}
            backend.metadata = current; backend._snapshot = AsyncMock(return_value=current)
            backend._script = AsyncMock(return_value=({'index': 1, 'sub_type': 'stereo',
                                                        'enabled': True, 'locked': False}, context, 'template'))
            backend._check_fresh_grade = lambda: None; backend._check_anchors = lambda: None
            backend._check_music_claim = lambda: None; backend._check_music_clock = lambda: None
            backend._verify_music_readbacks = lambda: None
            seq = SimpleNamespace(unknown=False, pending=None, phase='verified_pending_listening', snapshot=current,
                initial_snapshot=initial, track_index=1, backup_path=output / 'BeforeSoundtrack.drp', media_id='media',
                binding={'soundtrack_path': '/music.wav', 'music_receipt_path': str(job / 'music-receipt'), 'timeline_fps': 24.0,
                         'timeline_rate': {'frames': 24, 'numerator': 24, 'denominator': 1},
                         'audio_probe': {'sample_rate': 48000, 'channels': 2, 'duration_seconds': 1.0}},
                structural_proof={'status': 'soundtrack_structure_verified', 'timeline_item_id': 'audio'}, _check_anchors=lambda: None)
            backend.music_sequence = seq
            backend.music_input_binding = seq.binding
            def write(path, value): path.write_bytes(canonical(value)); path.chmod(0o600)
            def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
            binding = {'format':'montage-official-timeline-1','client_code_sha256':'c'*64,'official_binary_sha256':'b'*64,
                       'job_id': job.name, 'plan_sha256': digest, 'backend': OFFICIAL, 'purpose': 'apply_recovered_music',
                       'assembly_evidence_sha256': hashlib.sha256(canonical({})).hexdigest()}; backend.binding = binding
            write(journal / 'binding.json', binding)
            claim = {'format': 'montage-official-music-attempt-1', 'job_id': job.name, 'plan_sha256': digest,
                     'journal_directory': str(journal), 'output_directory': str(output), 'automatic_retry_allowed': False,
                     'audio_review': 'audio_not_reviewed', 'final_film': False,
                     'input_binding_sha256': hashlib.sha256(canonical(seq.binding)).hexdigest()}
            claim_path = job / 'music-native-attempt.json'; write(claim_path, claim)
            backend.music_claim = {'sha256': sha(claim_path)}
            grade_proof = journal / 'after-music-grade-proof.json'; write(grade_proof, backend.final_music_grade_proof)
            initial_proof = {'all_grade_bodies_match': True, 'checkpoint_sha256': 'initial'}
            write(journal / 'checkpoint-proof.json', initial_proof)
            initial_grade = journal / 'CurrentGradeReadback.drp'; initial_grade.write_bytes(b'initial')
            clock = clocks / 'clock.fcpxml'; clock.write_bytes(b'clock')
            clock_receipt = journal / 'source-clock.json'
            write(clock_receipt, {'format': 'montage-recovered-source-clock-1', 'job_id': job.name,
                'plan_sha256': digest, 'timeline_id': 'timeline', 'picture_approved': False,
                'grade_checkpoint_sha256': sha(initial_grade), 'ranges': [{'timeline_item_id': 'picture'}],
                'clock': {'xml_path': str(clock), 'xml_sha256': sha(clock)}})
            backend.verified_clock_receipt = {'path': str(clock_receipt), 'sha256': sha(clock_receipt)}
            seq.backup_path.write_bytes(b'backup')
            final_grade = journal / 'AfterMusicGradeReadback.drp'; final_grade.write_bytes(b'final')
            keys = [('project_manager', 'export_recovery_project'), ('timeline', 'export'),
                    ('project_manager', 'export_recovery_project'), ('media_pool', 'safe_import_media'),
                    ('timeline', 'music_add_stereo_track'), ('timeline', 'music_append_soundtrack'),
                    ('project_manager', 'export_recovery_project')]
            for number, (tool, action) in enumerate(keys, 1):
                prefix = f'operation-{number:04d}'
                before = initial if number <= 6 else current
                after = initial if number <= 5 else current
                params = {
                    1: {'name': 'project-name', 'path': str(initial_grade), 'expected_project_id': 'project'},
                    2: {'path': str(clock), 'format': 'fcpxml'},
                    3: {'name': 'project-name', 'path': str(seq.backup_path), 'expected_project_id': 'project'},
                    4: {'paths': ['/music.wav']}, 5: {'expected_count': 0},
                    6: {'clip_id': 'media', 'path': '/music.wav', 'track_index': 1, 'end_frame': 24, 'expected_fps': 24.0},
                    7: {'name': 'project-name', 'path': str(final_grade), 'expected_project_id': 'project'},
                }[number]
                _, _, native_template = compile_production_action(tool, action, params, context, preflight=before)
                intent = {**binding, 'operation_id': prefix, 'expected_context': context, 'tool': tool,
                          'action': action, 'preflight': before, 'params': params, 'template_sha256': native_template}
                value = {'success': True}; artifact = {}
                artifact_path = {1: initial_grade, 2: clock, 3: seq.backup_path, 7: final_grade}.get(number)
                if artifact_path: artifact = {'path': str(artifact_path), 'sha256': sha(artifact_path)}
                if number == 1: artifact['grade_proof_sha256'] = sha(journal / 'checkpoint-proof.json')
                if number == 2: artifact['format'] = 'fcpxml'
                if number == 7: artifact['grade_proof_sha256'] = sha(grade_proof)
                done = {**intent, 'status': 'verified', 'value': value, 'readback': after, 'artifact': artifact}
                authority = {'operation_id': prefix, 'job_id': job.name, 'plan_sha256': digest, 'journal_directory': str(journal)}
                for suffix, record in (('prepared', intent), ('dispatched', intent),
                    ('observed', {'value': value, 'snapshot': after}), ('verified', done), ('authority', authority)):
                    write(journal / f'{prefix}.{suffix}.json', record)
            track_value = {'index': 1, 'sub_type': 'stereo', 'enabled': True, 'locked': False}
            time_value = {'timeline_item_id': 'audio', 'media_pool_item_id': 'media',
                          'source_start_seconds': 0, 'source_end_seconds': 1}
            for filename, number, phase, tool, action, params, value in (
                ('music-track-before.json', 5, 'track_readback', 'timeline', 'music_track_state', {'index': 1}, track_value),
                ('music-track-after.json', 6, 'final_track_readback', 'timeline', 'music_track_state', {'index': 1}, track_value),
                ('music-source-time.json', 6, None, 'timeline_item', 'music_get_source_times',
                 {'track_index': 1, 'clip_id': 'media', 'timeline_item_id': 'audio'}, time_value)):
                _, _, template = compile_production_action(tool, action, params, context)
                record = {'job_id': job.name, 'plan_sha256': digest, 'expected_context': context,
                    'music_claim_sha256': backend.music_claim['sha256'], 'native_operations': number, 'tool': tool, 'action': action,
                    'params': params, 'template_sha256': template, 'value': value,
                    'snapshot_sha256': hashlib.sha256(canonical(initial if number == 5 else current)).hexdigest()}
                if phase is not None: record['phase'] = phase
                else: record['verified'] = verify_music_source_times(seq.structural_proof, value,
                    media_id='media', technical_probe=seq.binding['audio_probe'])
                write(journal / filename, record)
            _, _, track_template = compile_production_action('timeline', 'music_track_state', {'index': 1}, context)
            backend._script.return_value = ({'index': 1, 'sub_type': 'stereo', 'enabled': False, 'locked': False}, context, 'template')
            with self.assertRaisesRegex(ValueError, 'freshly verified'):
                await backend.prepare_music_publication()
            self.assertFalse((journal / 'music-publication.prepared.json').exists())
            backend._script.return_value = ({'index': 1, 'sub_type': 'stereo', 'enabled': True, 'locked': False}, context, track_template)
            result = await backend.prepare_music_publication()
            self.assertEqual(result['candidate']['audio_review'], 'audio_not_reviewed')
            self.assertFalse((job / 'music-apply-attempt.json').exists())
            self.assertFalse(Path(result['candidate']['receipt_path']).exists())
            self.assertTrue((journal / 'music-publication.prepared.json').is_file())
            prepared = json.loads((journal / 'music-publication.prepared.json').read_text())
            grade_inputs = {'project_id': 'project', 'timeline_ids': {'child': 'timeline'}, 'expected_items': ['picture']}
            def grade_result(workspace, *, checkpoint, **kwargs):
                return initial_proof if checkpoint['path'] == str(initial_grade) else backend.final_music_grade_proof
            with patch('scripts.resolve_music_backend.verify_music_backup', return_value={'sha256': sha(seq.backup_path)}), \
                 patch('scripts.resolve_music_backend.verify_music_import_transition', return_value={'media_pool_item_id': 'media'}), \
                 patch('scripts.resolve_music_backend.verify_music_track_transition', return_value={'track_index': 1}), \
                 patch('scripts.resolve_music_backend.verify_music_append_transition', return_value=seq.structural_proof), \
                 patch('scripts.resolve_color_checkpoint.verify_color_checkpoint', side_effect=grade_result):
                self.assertEqual(validate_recovered_music_ledger(workspace, job, journal, prepared, binding, grade_inputs)['status'], 'music_ledger_verified')
                saved = {}
                for suffix in ('prepared', 'dispatched', 'verified'):
                    path = journal / f'operation-0004.{suffix}.json'; saved[path] = path.read_bytes()
                    obj = json.loads(path.read_text()); obj['params']['paths'] = ['/other.wav']; write(path, obj)
                    prepared['native_ledger'][str(path)] = sha(path)
                with self.assertRaisesRegex(ValueError, 'action parameters differ'):
                    validate_recovered_music_ledger(workspace, job, journal, prepared, binding, grade_inputs)
                for path, data in saved.items(): path.write_bytes(data); prepared['native_ledger'][str(path)] = sha(path)
                clock.write_bytes(b'tampered')
                with self.assertRaisesRegex(ValueError, 'artifact changed'):
                    validate_recovered_music_ledger(workspace, job, journal, prepared, binding, grade_inputs)
                clock.write_bytes(b'clock')
            async def script(tool, action, params):
                if action == 'music_track_state':
                    _, _, template = compile_production_action(tool, action, params, context)
                    return {'index': 1, 'sub_type': 'stereo', 'enabled': True, 'locked': False}, context, template
                _, _, template = compile_production_action(tool, action, params, context)
                return {'timeline_item_id': 'audio', 'media_pool_item_id': 'media',
                        'source_start_seconds': 0, 'source_end_seconds': 1}, context, template
            async def muted_script(tool, action, params):
                if action == 'music_track_state':
                    return {'index': 1, 'sub_type': 'stereo', 'enabled': False, 'locked': False}, context, 'track-template'
                return {'timeline_item_id': 'audio', 'media_pool_item_id': 'media',
                        'source_start_seconds': 0, 'source_end_seconds': 1}, context, 'time-template'
            backend._script = AsyncMock(side_effect=muted_script)
            with self.assertRaisesRegex(ValueError, 'track changed'):
                await backend.close_prepared_music_publication()
            self.assertFalse((job / 'music-apply-attempt.json').exists())
            backend._script = AsyncMock(side_effect=script)
            closed = await backend.close_prepared_music_publication()
            self.assertEqual(closed['status'], 'music_receipt_pending_independent_validation')
            self.assertEqual(json.loads((job / 'music-apply-attempt.json').read_text()), result['candidate'])
            self.assertEqual(json.loads(Path(result['candidate']['receipt_path']).read_text()), result['candidate'])
            from scripts import resolve_internal_instance as leases
            manager=leases.host_instance(workspace);backend._host_lease=manager.__enter__()
            self.addCleanup(manager.__exit__,None,None,None)
            session = workspace / 'work' / '.resolve-official-native-session.json'
            write(session, {'format': 'montage-official-native-session-1', 'owner_pid': os.getpid(),
                'job_id': job.name, 'plan_sha256': digest, 'journal_directory': str(journal)})
            backend.workspace = workspace; backend.context = context; backend.lease = manager
            backend.unknown = False; backend.music_publication_closed = False
            identity_patch=patch.object(leases,'_native_code_identity',return_value=('c'*64,'b'*64))
            identity_patch.start();self.addCleanup(identity_patch.stop)
            leases._bind_native_session(backend)
            recovered = SimpleNamespace(job=job, anchors={}, expected_context=context, grade_inputs=grade_inputs,
                receipt={'shots': [{}]}, media={}, _assert_live=lambda value: None, _check_anchors=lambda: None,
                _bind_environment=lambda:None)
            with patch('scripts.resolve_recovered_timeline_backend.RecoveredGradeCheckpointBackend', return_value=recovered), \
                 patch('scripts.resolve_music_backend.bind_official_soundtrack_inputs', return_value=seq.binding), \
                 patch('scripts.openmontage_source_clock.verify_source_clock', return_value=[{'timeline_item_id': 'picture'}]), \
                 patch('scripts.resolve_music_backend.verify_music_backup', return_value={'sha256': sha(seq.backup_path)}), \
                 patch('scripts.resolve_music_backend.verify_music_import_transition', return_value={'media_pool_item_id': 'media'}), \
                 patch('scripts.resolve_music_backend.verify_music_track_transition', return_value={'track_index': 1}), \
                 patch('scripts.resolve_music_backend.verify_music_append_transition', return_value=seq.structural_proof), \
                 patch('scripts.resolve_color_checkpoint.verify_color_checkpoint', side_effect=grade_result):
                await backend.validate_music_before_retirement()
                self.assertTrue(backend.music_publication_closed)
                self.assertTrue((journal / 'music-publication.retirement-ready.json').is_file())
                leases._close_native_session(backend)
                session.rename(journal / 'retired-authority.json')
                self.assertEqual(validate_published_recovered_music(workspace, job, digest, result['candidate'])['status'], 'music_ledger_verified')
                with patch('scripts.openmontage_source_clock.verify_source_clock', return_value=[]):
                    with self.assertRaisesRegex(ValueError, 'clock differs'):
                        validate_published_recovered_music(workspace, job, digest, result['candidate'])
                old_claim = claim_path.read_bytes()
                def change_claim(*args, **kwargs):
                    claim_path.write_bytes(b'changed during verification')
                    return [{'timeline_item_id': 'picture'}]
                with patch('scripts.openmontage_source_clock.verify_source_clock', side_effect=change_claim):
                    with self.assertRaisesRegex(ValueError, 'changed during independent validation'):
                        validate_published_recovered_music(workspace, job, digest, result['candidate'])
                claim_path.write_bytes(old_claim)
                readback = journal / 'music-publication.readback.json'
                readback.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'provenance differs'):
                    validate_published_recovered_music(workspace, job, digest, result['candidate'])

    async def test_music_publication_cannot_prepare_before_final_grade_and_readback(self):
        backend = object.__new__(RecoveredMusicBackend)
        backend.music_sequence = SimpleNamespace(unknown=False, pending=None, phase='source_time')
        backend.music_publication = None; backend.final_music_grade_proof = None
        backend.clock_exports = 1; backend.sequence = 6
        backend._snapshot = AsyncMock()
        with self.assertRaisesRegex(ValueError, 'complete one-shot native sequence'):
            await backend.prepare_music_publication()
        backend._snapshot.assert_not_awaited()

    async def test_music_business_phases_order_and_failure_do_not_publish(self):
        calls = []
        seq = SimpleNamespace(project_name='project', backup_path=Path('/backup'), project_id='id', media_id=None,
            track_index=None, timeline_fps=24.0, phase='starting',
            binding={'soundtrack_path': '/music.wav', 'timeline_rate': {'frames': 24}},
            snapshot={'structure': {'tracks': {'audio': {'track_count': 0}}}})
        class Backend:
            music_sequence = seq
            def begin_music_sequence(self): calls.append('claim')
            async def _write(self, tool, action, params):
                calls.append(action)
                if action == 'safe_import_media': seq.media_id = 'music'
                if action == 'music_add_stereo_track': seq.track_index = 1
            async def read_music_track(self): calls.append('track_read')
            async def read_music_source_times(self):
                calls.append('source_time'); seq.phase = 'verified_pending_listening'
                return {'status': 'soundtrack_source_time_verified'}
            async def verify_final_music_grade(self):
                calls.append('grade'); return {'status': 'music_grade_and_parent_verified'}
        result = await run_recovered_music_steps(Backend())
        self.assertEqual(calls, ['claim', 'export_recovery_project', 'safe_import_media', 'music_add_stereo_track',
                                 'track_read', 'music_append_soundtrack', 'track_read', 'source_time', 'grade'])
        self.assertEqual(result['status'], 'recovered_music_native_evidence_pending_publication')
        self.assertEqual(result['audio_review'], 'audio_not_reviewed')
        calls.clear()
        class Failed(Backend):
            async def read_music_track(self): raise ValueError('track read failed')
        with self.assertRaisesRegex(ValueError, 'track read failed'):
            await run_recovered_music_steps(Failed())
        self.assertNotIn('music_append_soundtrack', calls)

    def test_music_readbacks_require_bound_closed_mutations_and_fixed_templates(self):
        from scripts.resolve_production_actions import compile_production_action
        backend = object.__new__(RecoveredMusicBackend)
        with tempfile.TemporaryDirectory() as directory:
            backend.directory = Path(directory).resolve(); backend.job = backend.directory / 'job'
            backend.digest = 'digest'; backend.expected_context = {'project_id': 'p', 'timeline_id': 't'}
            backend.sequence = 5; backend.music_claim = {'sha256': 'claim'}
            backend.music_sequence = SimpleNamespace(track_index=1, media_id='m',
                structural_proof={'status': 'soundtrack_structure_verified', 'timeline_item_id': 'item'},
                binding={'audio_probe': {'sample_rate': 48000, 'channels': 2, 'duration_seconds': 1.0}})
            def write(path, value): path.write_text(json.dumps(value)); path.chmod(0o600)
            track_value = {'index': 1, 'sub_type': 'stereo', 'enabled': True, 'locked': False}
            times = {'timeline_item_id': 'item', 'media_pool_item_id': 'm',
                     'source_start_seconds': 0, 'source_end_seconds': 1.0}
            for number, action in ((4, 'music_add_stereo_track'), (5, 'music_append_soundtrack')):
                write(backend.directory / f'operation-{number:04d}.verified.json',
                      {'status': 'verified', 'tool': 'timeline', 'action': action, 'job_id': 'job',
                       'plan_sha256': 'digest', 'expected_context': backend.expected_context, 'readback': {'step': number}})
                write(backend.directory / f'operation-{number:04d}.authority.json',
                      {'operation_id': f'operation-{number:04d}', 'job_id': 'job', 'plan_sha256': 'digest',
                       'journal_directory': str(backend.directory)})
            for filename, number, phase, tool, action, params, value in (
                ('music-track-before.json', 4, 'track_readback', 'timeline', 'music_track_state', {'index': 1}, track_value),
                ('music-track-after.json', 5, 'final_track_readback', 'timeline', 'music_track_state', {'index': 1}, track_value),
                ('music-source-time.json', 5, None, 'timeline_item', 'music_get_source_times',
                 {'track_index': 1, 'clip_id': 'm', 'timeline_item_id': 'item'}, times)):
                _, _, template = compile_production_action(tool, action, params, backend.expected_context)
                record = {'job_id': 'job', 'plan_sha256': 'digest', 'expected_context': backend.expected_context,
                    'music_claim_sha256': 'claim', 'native_operations': number, 'tool': tool, 'action': action,
                    'params': params, 'template_sha256': template, 'value': value,
                    'snapshot_sha256': hashlib.sha256(canonical({'step': number})).hexdigest()}
                if phase is not None: record['phase'] = phase
                else: record['verified'] = verify_music_source_times(backend.music_sequence.structural_proof, value,
                    media_id='m', technical_probe=backend.music_sequence.binding['audio_probe'])
                write(backend.directory / filename, record)
            backend._verify_music_readbacks()
            record_path = backend.directory / 'music-track-after.json'
            record = json.loads(record_path.read_text()); record['value']['locked'] = True; write(record_path, record)
            with self.assertRaisesRegex(ValueError, 'not verified stereo'):
                backend._verify_music_readbacks()

    async def test_unpublished_music_sequence_keeps_session_unknown_on_exit(self):
        from scripts.resolve_recovered_timeline_backend import RecoveredSourceClockBackend
        backend = object.__new__(RecoveredMusicBackend)
        backend.music_sequence = SimpleNamespace(unknown=False); backend.unknown = False
        with patch.object(RecoveredSourceClockBackend, '__aexit__', new_callable=AsyncMock) as close:
            await backend.__aexit__(None, None, None)
        self.assertTrue(backend.unknown)
        self.assertTrue(backend.music_sequence.unknown)
        close.assert_awaited_once()

    async def test_only_verified_normal_exit_can_retire_music_session(self):
        from scripts.resolve_recovered_timeline_backend import RecoveredSourceClockBackend
        backend = object.__new__(RecoveredMusicBackend)
        backend.music_sequence = SimpleNamespace(unknown=False); backend.unknown = False
        backend.music_publication_closed = True
        with patch.object(RecoveredSourceClockBackend, '__aexit__', new_callable=AsyncMock):
            await backend.__aexit__(None, None, None)
            self.assertFalse(backend.unknown)
            await backend.__aexit__(ValueError, ValueError('failure'), None)
        self.assertTrue(backend.unknown)
        self.assertTrue(backend.music_sequence.unknown)

    async def test_failed_track_evidence_write_blocks_following_native_work(self):
        backend = object.__new__(RecoveredMusicBackend)
        backend.directory = Path('/unused'); backend.job = Path('/unused/job'); backend.digest = 'digest'
        backend.expected_context = {'project_id': 'project', 'timeline_id': 'timeline'}
        backend.sequence = 3; backend.unknown = False
        backend.music_claim = {'sha256': 'claim'}
        snapshot = {'state': 'stable'}; value = {'index': 1, 'sub_type': 'stereo', 'enabled': True, 'locked': False}
        seq = SimpleNamespace(phase='track_readback', snapshot=snapshot, track_index=1, unknown=False,
                              accept_track_readback=lambda result, state: None)
        backend.music_sequence = seq; backend._check_fresh_grade = lambda: None; backend._check_anchors = lambda: None
        backend._check_music_claim = lambda: None; backend._check_music_clock = lambda: None
        backend._snapshot = AsyncMock(return_value=snapshot)
        backend._script = AsyncMock(return_value=(value, backend.expected_context, 'template'))
        with patch('scripts.resolve_music_backend._event', side_effect=OSError('disk failure')):
            with self.assertRaisesRegex(OSError, 'disk failure'):
                await backend.read_music_track()
        self.assertTrue(seq.unknown)
        self.assertTrue(backend.unknown)


if __name__ == '__main__': unittest.main()

class MusicOwnedEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_music_owned_rebind_occurs_only_after_actual_context_verification(self):
        from scripts.resolve_recovered_timeline_backend import RecoveredSourceClockBackend
        owner=object.__new__(RecoveredMusicBackend)
        owner.workspace=Path('/workspace');owner.plan_path=Path('/workspace/work/job/assembly-plan.json')
        owner.digest='a'*64;owner.music_receipt_path='/music/operation.json';owner.music_input_binding={'bound':True}
        owner.expected_context={'project_id':'p','timeline_id':'t'};owner.context=None;owner.client=object();owner._native_lease=object()
        events=[]
        async def identity(*args):
            events.append('actual context')
            return {'database_type':'Disk','resolve_version':'21.1.0','identity':owner.expected_context}
        def bind(*args,**kwargs):
            self.assertEqual(owner.context,owner.expected_context)
            self.assertIs(kwargs['_lease'],owner._native_lease)
            events.append('rebind');return owner.music_input_binding
        with patch.object(RecoveredSourceClockBackend,'__aenter__',new_callable=AsyncMock), \
             patch.object(RecoveredSourceClockBackend,'__aexit__',new_callable=AsyncMock), \
             patch('scripts.resolve_official_actions.OfficialActions',return_value=identity), \
             patch('scripts.resolve_music_backend.bind_official_soundtrack_inputs',side_effect=bind) as check:
            await owner.__aenter__()
            self.assertEqual(events,['actual context','rebind'])
            owner.expected_context={'project_id':'foreign','timeline_id':'t'}
            async def wrong(*args):return {'database_type':'Disk','resolve_version':'21.1.0','identity':{'project_id':'p','timeline_id':'t'}}
            with patch('scripts.resolve_official_actions.OfficialActions',return_value=wrong):
                with self.assertRaises(ValueError):await owner.__aenter__()
            self.assertEqual(check.call_count,1)
