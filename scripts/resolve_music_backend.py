"""Source-only preflight for a later official soundtrack capability.

No Resolve connection or mutation is performed here. Binding is an observation,
not authority to import audio or evidence that the soundtrack was heard.
"""
from __future__ import annotations

import copy
import hashlib
import math
import os
from pathlib import Path
import re
import stat

from scripts.resolve_backend import canonical
from scripts.resolve_production_backend import MAX_EVENT, _drp_artifact, _sha
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_task_backend import OFFICIAL, _read, task_backend


def _check_soundtrack_lease(token,workspace,job,digest):
    from scripts.resolve_color_lineage import validate_color_read_lease
    state=validate_color_read_lease(token,workspace,Path(job).name,digest)
    if state.purpose not in {'apply_recovered_music','deliver_recovered_music','inspect_retained_music','inspect_retained_delivery'}:
        raise ValueError('soundtrack evidence requires a music or delivery reader purpose')
    return state


def bind_official_soundtrack_inputs(workspace, plan_path, digest, music_receipt_path, *, verification=None,
                                    _inspection_claim=None, _lease=None):
    """Bind the exact reviewed picture and locally prepared soundtrack bytes."""
    from scripts.openmontage_audio import audio_probe, music_state, timeline_duration
    from scripts.openmontage_preview import checked_picture, load_job

    workspace = Path(workspace)
    if task_backend(workspace, plan_path, digest).get('backend') != OFFICIAL:
        raise ValueError('soundtrack preflight requires the immutable official route')
    job, _, receipt = load_job(workspace, plan_path, digest)
    def check_attempts():
        if _inspection_claim is not None:
            if (verification is not None or not isinstance(_inspection_claim, dict)
                    or _inspection_claim.get('format') != 'montage-official-music-attempt-1'
                    or _inspection_claim.get('job_id') != job.name
                    or _inspection_claim.get('plan_sha256') != digest
                    or _inspection_claim.get('automatic_retry_allowed') is not False
                    or _inspection_claim.get('audio_review') != 'audio_not_reviewed'
                    or _inspection_claim.get('final_film') is not False
                    or _read(job / 'music-native-attempt.json', MAX_EVENT) != _inspection_claim
                    or os.path.lexists(job / 'music-apply-attempt.json')
                    or os.path.lexists(job / 'final-current.json')):
                raise ValueError('retained soundtrack inspection requires its unpublished exact claim')
            return
        if verification is None and os.path.lexists(job / 'final-current.json'):
            raise ValueError('final export was already attempted; inspect rather than retry')
        paths = (job / 'music-native-attempt.json', job / 'music-apply-attempt.json')
        if verification is None:
            if any(os.path.lexists(path) for path in paths):
                raise ValueError('soundtrack was already attempted; inspect rather than retry')
        elif (not isinstance(verification, dict) or set(verification) != {'claim', 'candidate'}
                or _read(paths[0], MAX_EVENT) != verification['claim']
                or _read(paths[1], MAX_EVENT) != verification['candidate']):
            raise ValueError('music verification requires the exact existing attempt and receipt')
    check_attempts()
    options={} if _lease is None else {'_color_lease':_lease}
    if _lease is not None:_check_soundtrack_lease(_lease,workspace,job,digest)
    picture = checked_picture(job, receipt, **options)
    if picture is None:
        raise ValueError('soundtrack preflight requires the closed current picture review')
    pointer_path = job / 'picture-check-current.json'
    pointer = _read(pointer_path, MAX_EVENT)
    review_path = Path(pointer.get('receipt_path', ''))
    if (pointer.get('plan_sha256') != digest or review_path.parent != job
            or review_path.resolve(strict=True) != review_path or _read(review_path, MAX_EVENT) != picture):
        raise ValueError('picture review pointer is not the current verified receipt')
    state = music_state(job, digest)
    if state.get('music_receipt_path') != music_receipt_path:
        raise ValueError('selected prepared soundtrack is not the current soundtrack')
    music_pointer = job / 'music-current.json'; music_path = Path(music_receipt_path)
    if (not music_path.is_absolute() or music_path.resolve(strict=True) != music_path
            or music_path.parent.parent != job or music_path.name != 'operation.json'):
        raise ValueError('soundtrack receipt must be canonical in the current task')
    music = _read(music_path, MAX_EVENT)
    if _read(music_pointer, MAX_EVENT) != music:
        raise ValueError('soundtrack pointer and receipt differ')
    audio = Path(state.get('soundtrack_path') or '')
    expected_sha = music.get('soundtrack_sha256')
    if (not audio.is_absolute() or audio.resolve(strict=True) != audio
            or not re.fullmatch(r'[0-9a-f]{64}', str(expected_sha))
            or music.get('soundtrack_path') != str(audio)):
        raise ValueError('prepared soundtrack requires a canonical path and content hash')
    info = audio.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_size <= 0 or _sha(audio) != expected_sha):
        raise ValueError('prepared soundtrack bytes or filesystem identity changed')
    duration, rate = timeline_duration(receipt)
    probe = audio_probe(audio)
    if (probe.get('sample_rate') != 48000 or probe.get('channels') != 2
            or probe.get('codec') != 'pcm_s24le' or probe.get('size_bytes') != info.st_size
            or type(probe.get('duration_seconds')) not in (int, float)
            or not math.isfinite(probe['duration_seconds'])
            or abs(probe['duration_seconds'] - duration) > 2 / 48000
            or music.get('timeline_rate') != rate
            or type(music.get('duration_seconds')) not in (int, float)
            or not math.isfinite(music['duration_seconds'])
            or abs(music['duration_seconds'] - duration) > 2 / 48000):
        raise ValueError('prepared soundtrack format or duration differs from the picture')
    anchors = {str(path): _sha(path) for path in (Path(plan_path), job / 'resolve-receipt.json',
               pointer_path, review_path, music_pointer, music_path, audio)}
    inherited = music.get('inherited_preparation')
    if inherited:
        parent = job.parent / inherited['parent_job_id']
        original = Path(inherited['receipt_path'])
        if (parent.resolve(strict=True) != parent or parent.parent != job.parent
                or not parent.name.startswith('openmontage-app-') or original.parent.parent != parent
                or original.resolve(strict=True) != original
                or _read(original, MAX_EVENT) != inherited['preparation']):
            raise ValueError('inherited soundtrack preparation is outside its exact parent task')
        anchors[str(original)] = _sha(original)
    check_attempts()
    if (anchors[str(audio)] != expected_sha or _read(job / 'resolve-receipt.json', MAX_EVENT) != receipt
            or _read(music_pointer, MAX_EVENT) != music or _read(music_path, MAX_EVENT) != music
            or _read(pointer_path, MAX_EVENT) != pointer or music_state(job, digest) != state
            or checked_picture(job, receipt, **options) != picture
            or any(_sha(Path(path)) != sha for path, sha in anchors.items())):
        raise ValueError('picture or prepared soundtrack changed while binding')
    if _lease is not None:_check_soundtrack_lease(_lease,workspace,job,digest)
    return {'format': 'montage-official-soundtrack-input-binding-1', 'job_id': job.name,
            'plan_sha256': digest, 'soundtrack_path': str(audio), 'soundtrack_sha256': expected_sha,
            'music_receipt_path': str(music_path),
            'picture_review_sha256': hashlib.sha256(canonical(picture)).hexdigest(),
            'duration_seconds': duration, 'timeline_rate': rate, 'timeline_fps': receipt['timeline_fps'], 'audio_probe': probe,
            'anchors': anchors, 'audio_review': 'audio_not_reviewed', 'write_authorized': False,
            'final_film': False}


def verify_music_track_transition(before, after, acknowledgement):
    """Accept only one new empty audio track with no other snapshot change."""
    import copy
    audio = before['structure']['tracks']['audio']
    count = audio['track_count']; tracks = audio['tracks']
    if (not isinstance(acknowledgement, dict) or type(count) is not int or count < 0 or len(tracks) != count
            or any(row.get('items') != [] or type(row.get('item_count')) is not int or row['item_count'] != 0 for row in tracks)
            or type(acknowledgement.get('track_index')) is not int
            or acknowledgement != {'success': True, 'track_index': count + 1, 'sub_type': 'stereo'}):
        raise ValueError('soundtrack track precondition or native acknowledgement differs')
    expected = copy.deepcopy(before)
    new_audio = expected['structure']['tracks']['audio']
    new_audio['track_count'] = count + 1
    new_audio['tracks'].append({'track_index': count + 1, 'item_count': 0, 'items': []})
    if after != expected:
        raise ValueError('native track creation changed unrelated project or timeline state')
    return {'track_index': count + 1, 'status': 'empty_stereo_track_structure_verified'}


def verify_music_import_transition(before, after, acknowledgement, *, soundtrack_path, expected_fps):
    """Accept one bound WAV media item and preserve the prior inventory exactly."""
    import copy
    rows = before['inventory']['clips']; new_rows = after['inventory']['clips']
    if (not isinstance(rows, list) or not isinstance(new_rows, list) or len(new_rows) != len(rows) + 1
            or not isinstance(acknowledgement, dict) or acknowledgement.get('success') is not True
            or type(acknowledgement.get('count')) is not int or acknowledgement['count'] != 1
            or not isinstance(acknowledgement.get('clips'), list)
            or len(acknowledgement['clips']) != 1):
        raise ValueError('soundtrack import did not report exactly one native item')
    matches = [row for row in new_rows if row.get('file_path') == soundtrack_path]
    if len(matches) != 1 or any(row.get('file_path') == soundtrack_path for row in rows):
        raise ValueError('soundtrack import path is missing or duplicated')
    added = matches[0]; identifier = added.get('id'); clip = acknowledgement['clips'][0]
    if (not isinstance(identifier, str) or not identifier or any(row.get('id') == identifier for row in rows)
            or clip != {'id': identifier, 'name': added.get('name'), 'file_path': soundtrack_path}
            or type(expected_fps) not in (int, float) or not math.isfinite(expected_fps) or expected_fps <= 0):
        raise ValueError('soundtrack import identity is not uniquely bound')
    if type(added.get('fps')) is bool:
        raise ValueError('soundtrack native FPS unavailable')
    try: actual_fps = float(added['fps'])
    except (KeyError, TypeError, ValueError): raise ValueError('soundtrack native FPS unavailable') from None
    if not math.isfinite(actual_fps) or abs(actual_fps - expected_fps) > 0.001:
        raise ValueError('soundtrack native FPS differs from the timeline')
    expected = copy.deepcopy(after)
    expected['inventory']['clips'] = [row for row in new_rows if row is not added]
    if 'source_color' in before:
        try:
            props = expected['source_color']['media_properties'].pop(identifier)
        except (KeyError, TypeError):
            raise ValueError('soundtrack source-color inventory is incomplete') from None
        if (not isinstance(props, dict) or props.get('File Path') != soundtrack_path
                or not set(props) <= {'File Path', 'Input Color Space', 'Input Gamma'}):
            raise ValueError('soundtrack source-color identity differs')
    if expected != before:
        raise ValueError('soundtrack import changed unrelated project or timeline state')
    return {'media_pool_item_id': identifier, 'native_fps': actual_fps, 'status': 'soundtrack_import_verified'}


def verify_music_append_transition(before, after, acknowledgement, *, track_index, media_id, soundtrack_path):
    """Bind one audio item to the full picture range without accepting other edits."""
    import copy
    structure = before['structure']; tracks = structure['tracks']['audio']['tracks']
    if (not isinstance(media_id, str) or not media_id or not isinstance(soundtrack_path, str)
            or not Path(soundtrack_path).is_absolute() or Path(soundtrack_path).resolve() != Path(soundtrack_path)
            or type(track_index) is not int or track_index < 1 or track_index != len(tracks)
            or type(structure['tracks']['audio']['track_count']) is not int
            or structure['tracks']['audio']['track_count'] != track_index
            or any(type(row.get('item_count')) is not int or row['item_count'] != 0 or row.get('items') != [] for row in tracks)
            or not isinstance(acknowledgement, dict) or acknowledgement.get('success') is not True
            or type(acknowledgement.get('track_index')) is not int
            or acknowledgement.get('track_index') != track_index
            or acknowledgement.get('media_pool_item_id') != media_id):
        raise ValueError('soundtrack append precondition or acknowledgement differs')
    identifier = acknowledgement.get('timeline_item_id')
    existing_ids = []
    for group in structure['tracks'].values():
        for track in group['tracks']:
            for existing in track['items']:
                if not isinstance(existing, dict) or not isinstance(existing.get('timeline_item_id'), str):
                    raise ValueError('existing timeline item identities are incomplete')
                existing_ids.append(existing['timeline_item_id'])
    new_tracks = after['structure']['tracks']['audio']['tracks']
    if (not isinstance(identifier, str) or not identifier or identifier in existing_ids or len(new_tracks) != track_index
            or type(new_tracks[-1].get('item_count')) is not int or new_tracks[-1]['item_count'] != 1
            or len(new_tracks[-1].get('items', [])) != 1):
        raise ValueError('soundtrack append did not produce exactly one bound item')
    item = new_tracks[-1]['items'][0]
    required = {'timeline_item_id': identifier, 'track_type': 'audio', 'track_index': track_index,
                'item_index': 0, 'start': structure['start_frame'], 'end': structure['end_frame'],
                'duration': structure['end_frame'] - structure['start_frame'], 'source_start': 0,
                'source_end': structure['end_frame'] - structure['start_frame'],
                'media_pool_item_id': media_id, 'file_path': soundtrack_path}
    numeric = ('track_index', 'item_index', 'start', 'end', 'duration', 'source_start', 'source_end')
    if (any(type(item.get(k)) is not int for k in numeric)
            or any(item.get(k) != v for k, v in required.items())
            or type(item.get('native_source_end')) is not int or item['native_source_end'] < 0):
        raise ValueError('soundtrack item identity or record range differs')
    expected = copy.deepcopy(before)
    expected_track = expected['structure']['tracks']['audio']['tracks'][-1]
    expected_track['items'] = [copy.deepcopy(item)]; expected_track['item_count'] = 1
    expected['structure']['item_count'] += 1
    if after != expected:
        raise ValueError('soundtrack append changed unrelated project or timeline state')
    return {'timeline_item_id': identifier, 'track_index': track_index,
            'status': 'soundtrack_structure_verified', 'audio_review': 'audio_not_reviewed'}


def verify_music_backup(job, path, project_id, before, after, acknowledgement):
    """Validate an exact, full recovery export made before soundtrack writes."""
    job = Path(job); path = Path(path)
    if (job.resolve(strict=True) != job or path.parent.parent != job
            or not re.fullmatch(r'music-apply-[0-9a-f]{32}', path.parent.name)
            or path.name != 'BeforeSoundtrack.drp' or path.resolve(strict=True) != path
            or before != after or before.get('context', {}).get('project_id') != project_id
            or before.get('rendering') is not False
            or acknowledgement != {'success': True, 'project_id': project_id, 'with_stills_and_luts': True}):
        raise ValueError('pre-soundtrack recovery export is outside the bound project or changed state')
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or not 0 < info.st_size <= 128 * 1024 * 1024):
        raise ValueError('pre-soundtrack recovery export has unsafe identity or size')
    artifact = _drp_artifact(path, project_id)
    return {**artifact, 'restore_import_tested': False}


def verify_music_source_times(structural_proof, native_times, *, media_id, technical_probe):
    """Verify native audio times against the prepared WAV at half-sample precision."""
    if (not isinstance(structural_proof, dict) or structural_proof.get('status') != 'soundtrack_structure_verified'
            or not isinstance(native_times, dict)
            or set(native_times) != {'timeline_item_id', 'media_pool_item_id', 'source_start_seconds', 'source_end_seconds'}
            or native_times['timeline_item_id'] != structural_proof.get('timeline_item_id')
            or native_times['media_pool_item_id'] != media_id
            or technical_probe.get('sample_rate') != 48000 or technical_probe.get('channels') != 2):
        raise ValueError('soundtrack native source-time identity or format differs')
    start = native_times['source_start_seconds']; end = native_times['source_end_seconds']
    duration = technical_probe.get('duration_seconds')
    if (any(type(value) not in (int, float) or not math.isfinite(value) for value in (start, end, duration))
            or start != 0 or duration <= 0 or abs(end - duration) > 0.5 / 48000):
        raise ValueError('soundtrack source sample time differs from the prepared WAV')
    return {'status': 'soundtrack_source_time_verified', 'timeline_item_id': native_times['timeline_item_id'],
            'media_pool_item_id': media_id, 'source_start_seconds': start, 'source_end_seconds': end,
            'audio_review': 'audio_not_reviewed', 'final_film': False}


class MusicMutationSequence:
    """In-memory phase guard; durable native journaling remains the caller's job.

    The caller must hold the Resolve host lease and acquire an exclusive attempt
    record before using this guard. This class does not perform native calls,
    create authority files or turn a failed operation into a retry permission.
    """
    def __init__(self, job, binding, *, project_id, project_name, timeline_id, timeline_fps, backup_path, snapshot):
        import copy
        from fractions import Fraction
        self.job = Path(job); self.binding = copy.deepcopy(binding); self.backup_path = Path(backup_path)
        if (self.job.resolve(strict=True) != self.job
                or binding.get('format') != 'montage-official-soundtrack-input-binding-1'
                or binding.get('job_id') != self.job.name or binding.get('write_authorized') is not False
                or not isinstance(binding.get('anchors'), dict) or not binding['anchors']
                or binding['anchors'].get(binding.get('soundtrack_path')) != binding.get('soundtrack_sha256')
                or not isinstance(binding.get('soundtrack_sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', binding['soundtrack_sha256'])
                or not isinstance(project_id, str) or not project_id or not isinstance(timeline_id, str) or not timeline_id
                or not isinstance(project_name, str) or not project_name
                or type(timeline_fps) not in (int, float) or not math.isfinite(timeline_fps) or timeline_fps <= 0
                or type(binding.get('timeline_fps')) not in (int, float) or binding['timeline_fps'] != timeline_fps
                or snapshot.get('context') != {'project_id': project_id, 'timeline_id': timeline_id}
                or snapshot.get('rendering') is not False or self.backup_path.parent.parent != self.job
                or not re.fullmatch(r'music-apply-[0-9a-f]{32}', self.backup_path.parent.name)
                or self.backup_path.name != 'BeforeSoundtrack.drp' or self.backup_path.resolve() != self.backup_path
                or self.backup_path.parent.resolve(strict=True) != self.backup_path.parent):
            raise ValueError('music sequence is not bound to its task and current duplicate')
        rate = binding.get('timeline_rate')
        if (not isinstance(rate, dict) or set(rate) != {'numerator', 'denominator', 'frames'}
                or any(type(rate[k]) is not int or rate[k] <= 0 for k in rate)):
            raise ValueError('music sequence timeline rate is invalid')
        rational = {23.976: Fraction(24000, 1001), 29.97: Fraction(30000, 1001),
                    59.94: Fraction(60000, 1001)}.get(timeline_fps, Fraction(str(timeline_fps)))
        observed_fps = snapshot.get('inspection', {}).get('timeline_frame_rate')
        try:
            if type(observed_fps) is bool: raise ValueError()
            observed_fps = float(observed_fps)
        except (TypeError, ValueError): raise ValueError('native timeline frame rate is unavailable') from None
        if (not math.isfinite(observed_fps) or abs(observed_fps - timeline_fps) > 0.001
                or rational != Fraction(rate['numerator'], rate['denominator'])):
            raise ValueError('native timeline frame rate differs from prepared music')
        audio = Path(binding['soundtrack_path'])
        if not audio.is_absolute() or audio.resolve(strict=True) != audio:
            raise ValueError('bound soundtrack path is not canonical')
        info = audio.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size <= 0:
            raise ValueError('bound soundtrack filesystem identity is unsafe')
        self.audio_stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        self.project_id = project_id; self.project_name = project_name; self.timeline_fps = timeline_fps
        self.initial_snapshot = copy.deepcopy(snapshot); self.snapshot = copy.deepcopy(snapshot)
        self.phase = 'backup'; self.pending = None
        self.media_id = None; self.track_index = None; self.structural_proof = None; self.backup_proof = None
        self.unknown = False
        self._check_anchors()
        self._check_empty_audio(snapshot)

    def _check_anchors(self):
        if self.phase != 'backup':
            info = self.backup_path.lstat()
            if (not isinstance(self.backup_proof, dict) or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_nlink != 1
                    or _sha(self.backup_path) != self.backup_proof.get('sha256')):
                raise ValueError('pre-soundtrack recovery backup changed before mutation')
        audio = Path(self.binding['soundtrack_path']); info = audio.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != self.audio_stamp):
            raise ValueError('bound soundtrack filesystem identity changed')
        if any(_sha(Path(path)) != sha for path, sha in self.binding['anchors'].items()):
            raise ValueError('music input evidence changed during the native sequence')

    def _check_empty_audio(self, snapshot):
        track_count = snapshot['structure']['tracks']['audio']['track_count']
        frames = self.binding['timeline_rate']['frames']
        structure = snapshot['structure']
        if (type(track_count) is not int or track_count < 0 or type(frames) is not int or frames <= 0
                or type(structure.get('start_frame')) is not int or type(structure.get('end_frame')) is not int
                or structure['end_frame'] - structure['start_frame'] != frames):
            raise ValueError('music track count or bound duration is invalid')
        tracks = structure['tracks']['audio']['tracks']
        if (not isinstance(tracks, list) or len(tracks) != track_count
                or any(type(row.get('track_index')) is not int or row['track_index'] != i
                       or type(row.get('item_count')) is not int or row['item_count'] != 0 or row.get('items') != []
                       for i, row in enumerate(tracks, 1))):
            raise ValueError('existing timeline audio must be empty before music mutations')
        return track_count, frames

    def authorize(self, tool, action, params, snapshot):
        """Prepare exactly the next action; the caller journals before dispatch."""
        import copy
        if self.unknown or self.pending is not None or snapshot != self.snapshot:
            raise ValueError('music sequence is uncertain, pending, or has changed native state')
        self._check_anchors()
        track_count, frames = self._check_empty_audio(snapshot)
        expected = {
            'backup': ('project_manager', 'export_recovery_project', {'name': self.project_name,
                'path': str(self.backup_path), 'expected_project_id': self.project_id}),
            'import': ('media_pool', 'safe_import_media', {'paths': [self.binding['soundtrack_path']]}),
            'track': ('timeline', 'music_add_stereo_track', {'expected_count': track_count}),
            'append': ('timeline', 'music_append_soundtrack', {'clip_id': self.media_id,
                'path': self.binding['soundtrack_path'], 'track_index': self.track_index,
                'end_frame': frames, 'expected_fps': self.timeline_fps}),
        }
        if self.phase not in expected or (tool, action, params) != expected[self.phase]:
            raise ValueError('music action is outside the next exact phase')
        if self.phase == 'backup' and os.path.lexists(self.backup_path):
            raise ValueError('soundtrack backup already exists; do not overwrite')
        self.pending = {'phase': self.phase, 'tool': tool, 'action': action,
                        'params': copy.deepcopy(params), 'before': copy.deepcopy(snapshot)}

    def accept(self, after, acknowledgement):
        """Accept one dispatched native mutation only after its exact readback."""
        import copy
        if self.unknown or self.pending is None:
            raise ValueError('music sequence has no pending native action')
        record = self.pending; before = record['before']; phase = record['phase']
        try:
            self._check_anchors()
            if phase == 'backup':
                evidence = verify_music_backup(self.job, self.backup_path, self.project_id, before, after, acknowledgement)
                if _sha(self.backup_path) != evidence.get('sha256'):
                    raise ValueError('pre-soundtrack recovery backup changed after verification')
                self.backup_proof = evidence
                next_phase = 'import'
            elif phase == 'import':
                evidence = verify_music_import_transition(before, after, acknowledgement,
                    soundtrack_path=self.binding['soundtrack_path'], expected_fps=self.timeline_fps)
                self.media_id = evidence['media_pool_item_id']; next_phase = 'track'
            elif phase == 'track':
                evidence = verify_music_track_transition(before, after, acknowledgement)
                self.track_index = evidence['track_index']; next_phase = 'track_readback'
            elif phase == 'append':
                evidence = verify_music_append_transition(before, after, acknowledgement,
                    track_index=self.track_index, media_id=self.media_id, soundtrack_path=self.binding['soundtrack_path'])
                self.structural_proof = evidence; next_phase = 'final_track_readback'
            else:
                raise ValueError('unsupported pending music phase')
            self.snapshot = copy.deepcopy(after); self.phase = next_phase; self.pending = None
            return evidence
        except BaseException:
            self.unknown = True
            raise

    def accept_track_readback(self, value, snapshot):
        if self.unknown or self.pending is not None or self.phase not in {'track_readback', 'final_track_readback'} or snapshot != self.snapshot:
            raise ValueError('music track readback is outside the exact phase')
        self._check_anchors()
        if (not isinstance(value, dict) or set(value) != {'index', 'sub_type', 'enabled', 'locked'}
                or type(value['index']) is not int or value['index'] != self.track_index
                or not isinstance(value['sub_type'], str) or value['sub_type'].casefold() != 'stereo'
                or value['enabled'] is not True or value['locked'] is not False):
            raise ValueError('music track is not enabled, unlocked and stereo')
        self.phase = 'append' if self.phase == 'track_readback' else 'source_time'

    def accept_source_times(self, value, snapshot):
        if self.unknown or self.pending is not None or self.phase != 'source_time' or snapshot != self.snapshot:
            raise ValueError('music source-time readback is outside the exact phase')
        self._check_anchors()
        result = verify_music_source_times(self.structural_proof, value, media_id=self.media_id,
                                           technical_probe=self.binding['audio_probe'])
        self.phase = 'verified_pending_listening'
        return result

    def mark_unknown(self):
        """A dispatched action without a verified readback can never be retried."""
        if self.pending is None:
            raise ValueError('music sequence has no dispatched action to mark unknown')
        self.unknown = True


from scripts.resolve_production_actions import ProductionActionError
from scripts.resolve_production_backend import OfficialProductionBackend, _event
from scripts.resolve_recovered_timeline_backend import RecoveredSourceClockBackend
import uuid


class RecoveredMusicBackend(RecoveredSourceClockBackend):
    """Private recovered-task music capability with the normal durable native journal.

    This is not yet a published business route. In particular, final project
    and original-timeline verification and the music publication receipt remain
    necessary before a soundtrack can be accepted by downstream operations.
    """
    def __init__(self, workspace, plan_path, digest, music_receipt_path):
        super().__init__(workspace, plan_path, digest)
        self.purpose = 'apply_recovered_music'
        self.directory = self.job / ('native-official-recovered-music-' + uuid.uuid4().hex)
        self.music_receipt_path = music_receipt_path
        self.music_input_binding = bind_official_soundtrack_inputs(workspace, plan_path, digest, music_receipt_path)
        self.music_sequence = None
        self.music_claim = None
        self.final_music_grade_intent = None
        self.final_music_grade_proof = None
        self.music_publication = None
        self.music_publication_closed = False

    async def __aenter__(self):
        await super().__aenter__()
        try:
            from scripts.resolve_official_actions import OfficialActions
            identity=await OfficialActions(self.client)('connection','context')
            context={k:identity['identity'][k] for k in ('project_id','timeline_id')}
            if (identity.get('database_type')!='Disk' or not identity.get('resolve_version','').startswith('21.1.')
                    or context!=self.expected_context):
                raise ValueError('soundtrack requires the current local color child')
            self.context=context
            fresh = bind_official_soundtrack_inputs(self.workspace, str(self.plan_path), self.digest,
                                                    self.music_receipt_path, _lease=self._native_lease)
            if fresh != self.music_input_binding:
                raise ValueError('music input changed before the exclusive native lease')
            return self
        except BaseException:
            import sys
            await super().__aexit__(*sys.exc_info())
            raise

    def begin_music_sequence(self):
        """Create one durable claim after preflight and before any music write."""
        if self.music_sequence is not None or self.context != self.expected_context or self.metadata is None:
            raise ValueError('music sequence requires its one current recovered child')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_clock(); self._assert_live(self.metadata)
        options={} if getattr(self,'_native_lease',None) is None else {'_lease':self._native_lease}
        fresh = bind_official_soundtrack_inputs(self.workspace, str(self.plan_path), self.digest,
                                                self.music_receipt_path, **options)
        if fresh != self.music_input_binding:
            raise ValueError('music input changed before creating the attempt')
        output = self.job / ('music-apply-' + uuid.uuid4().hex)
        output.mkdir(mode=0o700)
        sequence = MusicMutationSequence(self.job, fresh, project_id=self.owned_project_id,
            project_name=self.receipt['project']['name'], timeline_id=self.work_id,
            timeline_fps=self.receipt['timeline_fps'], backup_path=output / 'BeforeSoundtrack.drp',
            snapshot=self.metadata)
        claim = {'format': 'montage-official-music-attempt-1',
            'job_id': self.job.name, 'plan_sha256': self.digest, 'journal_directory': str(self.directory),
            'output_directory': str(output), 'input_binding_sha256': hashlib.sha256(canonical(fresh)).hexdigest(),
            'automatic_retry_allowed': False, 'audio_review': 'audio_not_reviewed', 'final_film': False}
        claim_path = self.job / 'music-native-attempt.json'
        _event(claim_path, claim)
        self.music_claim = {'value': claim, 'sha256': _sha(claim_path)}
        self.music_sequence = sequence
        return {'output_directory': str(output), 'status': 'native_music_attempt_claimed',
                'automatic_retry_allowed': False}

    def _check_music_claim(self):
        path = self.job / 'music-native-attempt.json'
        try:
            valid = (isinstance(self.music_claim, dict) and path.resolve(strict=True) == path
                     and _sha(path) == self.music_claim['sha256'] and _read(path) == self.music_claim['value'])
        except (OSError, ValueError, KeyError):
            valid = False
        if not valid:
            self.unknown = True
            if self.music_sequence is not None: self.music_sequence.unknown = True
            raise ValueError('exclusive music attempt claim changed or disappeared')

    def _check_music_clock(self):
        clock = self.verified_clock_receipt
        if (not isinstance(clock, dict) or set(clock) != {'path', 'sha256'}
                or Path(clock['path']).parent != self.directory or _sha(Path(clock['path'])) != clock['sha256']):
            raise ValueError('music requires an unchanged source-clock receipt in this session')
        proof = _read(Path(clock['path']), MAX_EVENT)
        if (proof.get('format') != 'montage-recovered-source-clock-1' or proof.get('job_id') != self.job.name
                or proof.get('plan_sha256') != self.digest or proof.get('timeline_id') != self.work_id
                or proof.get('picture_approved') is not False
                or proof.get('grade_checkpoint_sha256') != self.grade_proof['checkpoint_sha256']
                or len(proof.get('ranges', [])) != len(self.receipt['shots'])
                or [row.get('timeline_item_id') for row in proof['ranges']]
                   != [item['id'] for item in self.receipt['timeline_items']]
                or _sha(Path(proof['clock']['xml_path'])) != proof['clock']['xml_sha256']):
            raise ValueError('music source-clock proof differs from the bound grade and timeline')

    async def __aexit__(self, *exc):
        # Until a separately verified music publication exists, even a fully
        # read-back sequence is not closed and must keep its session barrier.
        if self.music_sequence is not None and (not getattr(self, 'music_publication_closed', False) or not exc or exc[0] is not None):
            self.unknown = True
            self.music_sequence.unknown = True
        return await super().__aexit__(*exc)

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if self.music_sequence is None:
            return super()._validate(tool, action, params, snapshot, parent_export=parent_export)
        if parent_export:
            raise ProductionActionError('music cannot modify or export a parent as its target')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        if ((tool, action) == ('project_manager', 'export_recovery_project')
                and self.final_music_grade_intent is not None):
            target = self.directory / 'AfterMusicGradeReadback.drp'
            seq = self.music_sequence
            if (seq.unknown or seq.pending is not None or seq.phase != 'verified_pending_listening'
                    or self.final_music_grade_proof is not None or snapshot != self.metadata
                    or snapshot != seq.snapshot or target.resolve() != target or os.path.lexists(target)
                    or params != self.final_music_grade_intent
                    or params != {'name': self.receipt['project']['name'], 'path': str(target),
                                  'expected_project_id': self.owned_project_id}):
                raise ValueError('final music grade export is outside the one verified attempt')
            seq._check_anchors(); self._verify_music_readbacks()
            return
        self.music_sequence.authorize(tool, action, params, snapshot)

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        if self.music_sequence is None:
            return super()._verify(tool, action, params, value, before, after, parent_export=parent_export)
        if ((tool, action) == ('project_manager', 'export_recovery_project')
                and self.final_music_grade_intent is not None):
            self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
            self.music_sequence._check_anchors(); self._verify_music_readbacks()
            artifact, proof = self._verify_grade_export(tool, action, params, value, before, after,
                                                         proof_name='after-music-grade-proof.json')
            self.final_music_grade_proof = proof
            return artifact
        pending = self.music_sequence.pending
        if (not isinstance(pending, dict) or (tool, action, params, before) !=
                (pending['tool'], pending['action'], pending['params'], pending['before'])):
            raise ValueError('music native readback differs from its exact pending action')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        return self.music_sequence.accept(after, value)

    def _after_verified_action(self, tool, action, params, value, after, artifact, *, parent_export=False):
        if self.music_sequence is None:
            return super()._after_verified_action(tool, action, params, value, after, artifact,
                                                   parent_export=parent_export)
        # The existing assembly hook validates an inventory containing only
        # video sources. Music has its own exact before/after inventory proof.
        if parent_export:
            raise ProductionActionError('music cannot update a parent export')

    async def _write(self, tool, action, params, *, parent_export=False):
        if self.music_sequence is None:
            return await super()._write(tool, action, params, parent_export=parent_export)
        try:
            result = await OfficialProductionBackend._write(self, tool, action, params, parent_export=parent_export)
            self.metadata = _read(self.directory / f'operation-{self.sequence:04d}.verified.json', MAX_EVENT)['readback']
            return result
        except BaseException:
            if self.music_sequence.pending is not None and not self.music_sequence.unknown:
                self.music_sequence.mark_unknown()
            elif self.unknown:
                self.music_sequence.unknown = True
            raise

    async def read_music_track(self):
        if self.music_sequence is None or self.music_sequence.phase not in {'track_readback', 'final_track_readback'}:
            raise ValueError('music track read is outside its allowed phase')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        phase = self.music_sequence.phase
        before = await self._snapshot()
        if before != self.music_sequence.snapshot: raise ValueError('music native state changed before track read')
        params = {'index': self.music_sequence.track_index}
        value, context, template_sha = await self._script('timeline', 'music_track_state', params)
        after = await self._snapshot()
        if context != self.expected_context or before != after:
            raise ValueError('music native state changed during track read')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        self.music_sequence.accept_track_readback(value, after)
        try:
            _event(self.directory / ('music-track-before.json' if phase == 'track_readback' else 'music-track-after.json'),
                {'format': 'montage-official-music-track-read-1', 'phase': phase, 'job_id': self.job.name,
                 'plan_sha256': self.digest, 'expected_context': self.expected_context, 'value': value,
                 'tool': 'timeline', 'action': 'music_track_state', 'params': params, 'template_sha256': template_sha,
                 'music_claim_sha256': self.music_claim['sha256'],
                 'snapshot_sha256': hashlib.sha256(canonical(after)).hexdigest(), 'native_operations': self.sequence})
        except BaseException:
            self.music_sequence.unknown = True; self.unknown = True
            raise
        return value

    async def read_music_source_times(self):
        if self.music_sequence is None or self.music_sequence.phase != 'source_time':
            raise ValueError('music source-time read is outside its allowed phase')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        before = await self._snapshot()
        if before != self.music_sequence.snapshot: raise ValueError('music native state changed before source-time read')
        seq = self.music_sequence
        params = {'track_index': seq.track_index, 'clip_id': seq.media_id,
                  'timeline_item_id': seq.structural_proof['timeline_item_id']}
        value, context, template_sha = await self._script('timeline_item', 'music_get_source_times', params)
        after = await self._snapshot()
        if context != self.expected_context or before != after:
            raise ValueError('music native state changed during source-time read')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        result = seq.accept_source_times(value, after)
        try:
            _event(self.directory / 'music-source-time.json', {'format': 'montage-official-music-source-time-1',
                'job_id': self.job.name, 'plan_sha256': self.digest, 'expected_context': self.expected_context,
                'value': value, 'verified': result, 'snapshot_sha256': hashlib.sha256(canonical(after)).hexdigest(),
                'tool': 'timeline_item', 'action': 'music_get_source_times', 'params': params,
                'template_sha256': template_sha, 'music_claim_sha256': self.music_claim['sha256'],
                'native_operations': self.sequence, 'audio_review': 'audio_not_reviewed'})
        except BaseException:
            seq.unknown = True; self.unknown = True
            raise
        return result

    def _verify_music_readbacks(self):
        """Rebind all track and source-time reads to their closed mutations."""
        from scripts.resolve_production_actions import compile_production_action
        seq = self.music_sequence
        for filename, action, phase in (('music-track-before.json', 'music_add_stereo_track', 'track_readback'),
                                        ('music-track-after.json', 'music_append_soundtrack', 'final_track_readback'),
                                        ('music-source-time.json', 'music_append_soundtrack', None)):
            record = _read(self.directory / filename, MAX_EVENT)
            number = record.get('native_operations')
            if type(number) is not int or not 1 <= number <= self.sequence:
                raise ValueError('music readback has no bound native operation')
            native = _read(self.directory / f'operation-{number:04d}.verified.json', MAX_EVENT)
            authority = _read(self.directory / f'operation-{number:04d}.authority.json')
            value = record.get('value')
            read_tool = 'timeline' if phase is not None else 'timeline_item'
            read_action = 'music_track_state' if phase is not None else 'music_get_source_times'
            params = ({'index': seq.track_index} if phase is not None else
                      {'track_index': seq.track_index, 'clip_id': seq.media_id,
                       'timeline_item_id': seq.structural_proof['timeline_item_id']})
            _, _, template = compile_production_action(read_tool, read_action, params, self.expected_context)
            if (record.get('job_id') != self.job.name or record.get('plan_sha256') != self.digest
                    or record.get('expected_context') != self.expected_context
                    or record.get('music_claim_sha256') != self.music_claim['sha256']
                    or (record.get('tool'), record.get('action'), record.get('params'), record.get('template_sha256'))
                       != (read_tool, read_action, params, template)
                    or native.get('status') != 'verified' or native.get('tool') != 'timeline'
                    or native.get('action') != action or native.get('job_id') != self.job.name
                    or native.get('plan_sha256') != self.digest or native.get('expected_context') != self.expected_context
                    or authority.get('operation_id') != f'operation-{number:04d}'
                    or authority.get('job_id') != self.job.name or authority.get('plan_sha256') != self.digest
                    or authority.get('journal_directory') != str(self.directory)
                    or record.get('snapshot_sha256') != hashlib.sha256(canonical(native['readback'])).hexdigest()):
                raise ValueError('music readback differs from its bound native mutation')
            if phase is not None:
                if (record.get('phase') != phase or not isinstance(value, dict)
                        or type(value.get('index')) is not int or value['index'] != seq.track_index
                        or not isinstance(value.get('sub_type'), str) or value['sub_type'].casefold() != 'stereo'
                        or value.get('enabled') is not True or value.get('locked') is not False):
                    raise ValueError('music track readback is not verified stereo')
            else:
                verified = verify_music_source_times(seq.structural_proof, value, media_id=seq.media_id,
                                                     technical_probe=seq.binding['audio_probe'])
                if record.get('verified') != verified:
                    raise ValueError('music source-time readback evidence changed')

    async def verify_final_music_grade(self):
        if (self.music_sequence is None or self.final_music_grade_intent is not None
                or self.music_sequence.phase != 'verified_pending_listening'):
            raise ValueError('music grade check requires one fully read-back soundtrack')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        self.music_sequence._check_anchors(); self._verify_music_readbacks()
        current = await self._snapshot()
        if current != self.metadata or current != self.music_sequence.snapshot:
            raise ValueError('music state changed before final grade check')
        self.final_music_grade_intent = {'name': self.receipt['project']['name'],
            'path': str(self.directory / 'AfterMusicGradeReadback.drp'),
            'expected_project_id': self.owned_project_id}
        await self._write('project_manager', 'export_recovery_project', self.final_music_grade_intent)
        if (not isinstance(self.final_music_grade_proof, dict)
                or self.final_music_grade_proof.get('all_grade_bodies_match') is not True):
            raise ValueError('music final grade and parent preservation proof is missing')
        return {'status': 'music_grade_and_parent_verified', 'audio_review': 'audio_not_reviewed',
                'final_film': False, 'checkpoint_sha256': self.final_music_grade_proof['checkpoint_sha256']}

    async def prepare_music_publication(self):
        """Prepare, but do not publish, a task-bound soundtrack application."""
        seq = self.music_sequence
        if (seq is None or seq.unknown or seq.pending is not None or seq.phase != 'verified_pending_listening'
                or self.music_publication is not None or not isinstance(self.final_music_grade_proof, dict)
                or self.final_music_grade_proof.get('all_grade_bodies_match') is not True
                or not 1 <= self.clock_exports <= 3 or self.sequence != self.clock_exports + 6):
            raise ValueError('music publication requires the complete one-shot native sequence')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        seq._check_anchors(); self._verify_music_readbacks()
        current = await self._snapshot()
        if current != self.metadata or current != seq.snapshot:
            raise ValueError('music native state changed before publication')
        track_params = {'index': seq.track_index}
        track, context, template = await self._script('timeline', 'music_track_state', track_params)
        after_track = await self._snapshot()
        if (context != self.expected_context or after_track != current or not isinstance(track, dict)
                or set(track) != {'index', 'sub_type', 'enabled', 'locked'}
                or type(track['index']) is not int or track['index'] != seq.track_index
                or not isinstance(track['sub_type'], str) or track['sub_type'].casefold() != 'stereo'
                or track['enabled'] is not True or track['locked'] is not False):
            raise ValueError('music track is not freshly verified stereo, enabled and unlocked')
        count = self.sequence
        expected_names = {f'operation-{i:04d}.{suffix}.json' for i in range(1, count + 1)
                          for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
        if ({p.name for p in self.directory.glob('operation-*.json')} != expected_names
                or list(self.directory.glob('*.unknown.json'))):
            raise ValueError('music native operation inventory is incomplete or has extra records')
        keys = [('project_manager', 'export_recovery_project')]
        keys += [('timeline', 'export')] * self.clock_exports
        keys += [('project_manager', 'export_recovery_project'), ('media_pool', 'safe_import_media'),
                 ('timeline', 'music_add_stereo_track'), ('timeline', 'music_append_soundtrack'),
                 ('project_manager', 'export_recovery_project')]
        ledger = {}; previous = None
        for index, expected_key in enumerate(keys, 1):
            prefix = f'operation-{index:04d}'; records = {}
            for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority'):
                path = self.directory / f'{prefix}.{suffix}.json'
                records[suffix] = _read(path, MAX_EVENT); ledger[str(path)] = _sha(path)
            intent = records['prepared']; done = records['verified']; observed = records['observed']
            authority = records['authority']
            if ((intent.get('tool'), intent.get('action')) != expected_key
                    or intent.get('operation_id') != prefix or intent.get('expected_context') != self.expected_context
                    or any(intent.get(k) != v for k, v in self.binding.items())
                    or any(records['dispatched'].get(k) != v or done.get(k) != v for k, v in intent.items())
                    or done.get('status') != 'verified' or done.get('value') != observed.get('value')
                    or done.get('readback') != observed.get('snapshot')
                    or previous is not None and previous != intent.get('preflight')
                    or authority.get('operation_id') != prefix or authority.get('job_id') != self.job.name
                    or authority.get('plan_sha256') != self.digest or authority.get('journal_directory') != str(self.directory)):
                raise ValueError('music native operation chain is incomplete or inconsistent')
            previous = done['readback']
            artifact = done.get('artifact') or {}
            if expected_key in {('project_manager', 'export_recovery_project'), ('timeline', 'export')}:
                path = Path(artifact.get('path', ''))
                allowed = self.job / 'live-source-clock-evidence' if expected_key == ('timeline', 'export') else self.job
                if (not path.is_absolute() or not path.is_relative_to(allowed) or path.resolve(strict=True) != path
                        or _sha(path) != artifact.get('sha256')):
                    raise ValueError('music native checkpoint or source-clock artifact changed')
                ledger[str(path)] = artifact['sha256']
        if previous != current:
            raise ValueError('music final operation does not match the current native state')
        final_op = _read(self.directory / f'operation-{count:04d}.verified.json', MAX_EVENT)
        proof_path = self.directory / 'after-music-grade-proof.json'; proof_sha = _sha(proof_path)
        if (final_op.get('artifact', {}).get('path') != str(self.directory / 'AfterMusicGradeReadback.drp')
                or final_op['artifact'].get('grade_proof_sha256') != proof_sha
                or canonical(_read(proof_path, MAX_EVENT)) != canonical(self.final_music_grade_proof)):
            raise ValueError('music final grade checkpoint proof changed')
        for name in ('checkpoint-proof.json', 'after-music-grade-proof.json', 'music-track-before.json',
                     'music-track-after.json', 'music-source-time.json'):
            path = self.directory / name; ledger[str(path)] = _sha(path)
        publication_track = self.directory / 'music-track-publication.json'
        _event(publication_track, {'format': 'montage-official-music-track-read-1', 'phase': 'publication',
            'job_id': self.job.name, 'plan_sha256': self.digest, 'expected_context': self.expected_context,
            'tool': 'timeline', 'action': 'music_track_state', 'params': track_params,
            'template_sha256': template, 'music_claim_sha256': self.music_claim['sha256'], 'value': track,
            'snapshot_sha256': hashlib.sha256(canonical(current)).hexdigest(), 'native_operations': self.sequence})
        ledger[str(publication_track)] = _sha(publication_track)
        clock_path = Path(self.verified_clock_receipt['path']); ledger[str(clock_path)] = _sha(clock_path)
        item = current['structure']['tracks']['audio']['tracks'][seq.track_index - 1]['items'][0]
        times = _read(self.directory / 'music-source-time.json', MAX_EVENT)['value']
        def tracks(snapshot):
            return [{'index': track['track_index'], 'items': [
                {'name': row['name'], 'id': row['timeline_item_id'], 'start': row['start'],
                 'end': row['end'], 'duration': row['duration']} for row in track['items']]}
                for track in snapshot['structure']['tracks']['audio']['tracks']]
        after_audio = tracks(current); before_audio = tracks(seq.initial_snapshot)
        timeline_item = after_audio[seq.track_index - 1]['items'][0]
        receipt_path = seq.backup_path.parent / 'operation.json'
        candidate = {'job_id': self.job.name, 'plan_sha256': self.digest,
            'status': 'soundtrack_applied_pending_listening_render', 'receipt_path': str(receipt_path),
            'music_receipt_path': self.music_receipt_path, 'soundtrack_path': seq.binding['soundtrack_path'],
            'working_timeline_id': self.work_id, 'track_index': seq.track_index, 'timeline_item': timeline_item,
            'media_pool_item_id': seq.media_id, 'source_start_frame': 0,
            'source_end_frame': seq.binding['timeline_rate']['frames'], 'source_end_native': item['native_source_end'],
            'source_start_seconds': times['source_start_seconds'], 'source_end_seconds': times['source_end_seconds'],
            'source_range_verification': 'native_audio_sample_time', 'project_backup': str(seq.backup_path),
            'native_audio_readback': {'id': seq.structural_proof['timeline_item_id'],
                'source_start': item['source_start'], 'source_end_native': item['native_source_end']},
            'before_audio': before_audio, 'after_audio': after_audio, 'original_unchanged': True,
            'picture_unchanged': True, 'audio_review': 'audio_not_reviewed', 'final_film': False,
            'official_music': {'format': 'montage-recovered-music-publication-1',
                'journal_directory': str(self.directory), 'music_claim_sha256': self.music_claim['sha256']}}
        self._check_anchors(); self._check_music_claim(); self._check_music_clock(); seq._check_anchors()
        prepared = {'format': 'montage-recovered-music-publication-prepared-1', 'job_id': self.job.name,
            'plan_sha256': self.digest, 'candidate': candidate, 'input_binding': self.music_input_binding,
            'music_claim_sha256': self.music_claim['sha256'], 'source_clock_receipt': self.verified_clock_receipt,
            'source_anchors_sha256': hashlib.sha256(canonical(self.anchors)).hexdigest(),
            'native_ledger': ledger, 'final_snapshot': current, 'picture_and_parent_verified': True,
            'audio_review': 'audio_not_reviewed', 'final_film': False}
        _event(self.directory / 'music-publication.prepared.json', prepared)
        self.music_publication = {'prepared_sha256': _sha(self.directory / 'music-publication.prepared.json'),
                                  'candidate': candidate}
        return copy.deepcopy(self.music_publication)

    async def close_prepared_music_publication(self):
        """Write and verify one prepared receipt; it remains unusable until independently validated."""
        seq = self.music_sequence; publication = self.music_publication
        prepared_path = self.directory / 'music-publication.prepared.json'
        if (seq is None or seq.unknown or seq.phase != 'verified_pending_listening'
                or not isinstance(publication, dict) or _sha(prepared_path) != publication.get('prepared_sha256')):
            raise ValueError('music has no intact prepared publication')
        prepared = _read(prepared_path, MAX_EVENT); candidate = publication['candidate']
        if (prepared.get('candidate') != candidate or prepared.get('music_claim_sha256') != self.music_claim['sha256']
                or prepared.get('input_binding') != self.music_input_binding):
            raise ValueError('music prepared publication differs from its binding')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
        seq._check_anchors(); self._verify_music_readbacks()
        if any(_sha(Path(path)) != sha for path, sha in prepared['native_ledger'].items()):
            raise ValueError('music publication evidence changed before receipt write')
        before = await self._snapshot()
        if before != self.metadata or before != seq.snapshot or before != prepared['final_snapshot']:
            raise ValueError('music native state changed before receipt write')
        track_params = {'index': seq.track_index}
        track, context, track_template = await self._script('timeline', 'music_track_state', track_params)
        source_params = {'track_index': seq.track_index, 'clip_id': seq.media_id,
                         'timeline_item_id': seq.structural_proof['timeline_item_id']}
        source, source_context, source_template = await self._script('timeline_item', 'music_get_source_times', source_params)
        after = await self._snapshot()
        if (context != self.expected_context or source_context != self.expected_context or after != before
                or not isinstance(track, dict) or set(track) != {'index', 'sub_type', 'enabled', 'locked'}
                or type(track['index']) is not int or track['index'] != seq.track_index
                or not isinstance(track['sub_type'], str) or track['sub_type'].casefold() != 'stereo'
                or track['enabled'] is not True or track['locked'] is not False):
            raise ValueError('music track changed before receipt write')
        time_proof = verify_music_source_times(seq.structural_proof, source, media_id=seq.media_id,
                                               technical_probe=seq.binding['audio_probe'])
        if (source['source_start_seconds'] != candidate['source_start_seconds']
                or source['source_end_seconds'] != candidate['source_end_seconds']):
            raise ValueError('music source times changed before receipt write')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock(); seq._check_anchors()
        closure_path = self.directory / 'music-publication.readback.json'
        _event(closure_path, {'format': 'montage-recovered-music-publication-readback-1',
            'job_id': self.job.name, 'plan_sha256': self.digest, 'expected_context': self.expected_context,
            'track': {'params': track_params, 'value': track, 'template_sha256': track_template},
            'source_time': {'params': source_params, 'value': source, 'template_sha256': source_template,
                            'verified': time_proof},
            'snapshot_sha256': hashlib.sha256(canonical(after)).hexdigest(),
            'music_claim_sha256': self.music_claim['sha256'], 'native_operations': self.sequence})
        receipt_path = Path(candidate['receipt_path']); pointer = self.job / 'music-apply-attempt.json'
        if (receipt_path.parent != seq.backup_path.parent or receipt_path.name != 'operation.json'
                or os.path.lexists(receipt_path) or os.path.lexists(pointer)):
            raise ValueError('music receipt or pointer already exists')
        _event(receipt_path, candidate)
        _event(pointer, candidate)
        if (_read(receipt_path, MAX_EVENT) != candidate or _read(pointer, MAX_EVENT) != candidate
                or _sha(prepared_path) != publication['prepared_sha256']
                or any(_sha(Path(path)) != sha for path, sha in prepared['native_ledger'].items())):
            raise ValueError('music receipt or evidence changed during publication')
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock(); seq._check_anchors()
        _event(self.directory / 'music-publication.verified.json', {
            'status': 'verified_pending_independent_consumer', 'receipt_path': str(receipt_path),
            'receipt_sha256': _sha(receipt_path), 'pointer_sha256': _sha(pointer),
            'prepared_sha256': _sha(prepared_path), 'readback_sha256': _sha(closure_path),
            'audio_review': 'audio_not_reviewed', 'final_film': False})
        _event(self.directory / 'business-result.json', {'status': 'soundtrack_applied_pending_listening_render',
            'job_id': self.job.name, 'plan_sha256': self.digest, 'receipt_path': str(receipt_path),
            'native_operations': self.sequence, 'audio_review': 'audio_not_reviewed', 'final_film': False})
        return {'status': 'music_receipt_pending_independent_validation', 'receipt_path': str(receipt_path),
                'audio_review': 'audio_not_reviewed', 'final_film': False}

    async def validate_music_before_retirement(self):
        """Permit retirement only after independent validation under this lease."""
        seq = self.music_sequence
        if (seq is None or seq.unknown or self.unknown or self.lease is None
                or self.music_publication is None or self.music_publication_closed):
            raise ValueError('music has no live, unclosed publication to validate')
        candidate = self.music_publication['candidate']
        readback_path = self.directory / 'music-publication.readback.json'
        retained = _read(readback_path, MAX_EVENT)
        async def observe():
            self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock()
            seq._check_anchors()
            before = await self._snapshot()
            track, context, track_sha = await self._script('timeline', 'music_track_state', {'index': seq.track_index})
            source_params = {'track_index': seq.track_index, 'clip_id': seq.media_id,
                             'timeline_item_id': seq.structural_proof['timeline_item_id']}
            source, source_context, source_sha = await self._script('timeline_item', 'music_get_source_times', source_params)
            after = await self._snapshot()
            if (before != after or after != self.metadata or after != seq.snapshot
                    or context != self.expected_context or source_context != self.expected_context
                    or track != retained['track']['value'] or track_sha != retained['track']['template_sha256']
                    or source != retained['source_time']['value'] or source_sha != retained['source_time']['template_sha256']):
                raise ValueError('music native track or source time changed before session retirement')
            return after
        first = await observe()
        validate_published_recovered_music(self.workspace, self.job, self.digest, candidate, _active_backend=self)
        second = await observe()
        if first != second:
            raise ValueError('music state changed during pre-retirement verification')
        ready_path = self.directory / 'music-publication.retirement-ready.json'
        _event(ready_path, {
            'format': 'montage-recovered-music-retirement-ready-1', 'status': 'independently_verified',
            'job_id': self.job.name, 'plan_sha256': self.digest, 'journal_directory': str(self.directory),
            'music_claim_sha256': self.music_claim['sha256'], 'receipt_path': candidate['receipt_path'],
            'receipt_sha256': _sha(Path(candidate['receipt_path'])),
            'verified_sha256': _sha(self.directory / 'music-publication.verified.json'),
            'readback_sha256': _sha(readback_path), 'snapshot_sha256': hashlib.sha256(canonical(second)).hexdigest(),
            'audio_review': 'audio_not_reviewed', 'final_film': False})
        ready = _read(ready_path)
        prepared = _read(self.directory / 'music-publication.prepared.json', MAX_EVENT)
        self._check_fresh_grade(); self._check_anchors(); self._check_music_claim(); self._check_music_clock(); seq._check_anchors()
        if (ready['receipt_sha256'] != _sha(Path(candidate['receipt_path']))
                or ready['verified_sha256'] != _sha(self.directory / 'music-publication.verified.json')
                or ready['readback_sha256'] != _sha(readback_path)
                or any(_sha(Path(path)) != sha for path, sha in prepared['native_ledger'].items())):
            raise ValueError('music evidence changed before session retirement')
        self.music_publication_closed = True


async def run_recovered_music_steps(backend):
    """Run the guarded native phases; the result is not a published soundtrack.

    The caller owns the live host lease and verified recovered context. An
    interruption leaves the native attempt and session barriers in place.
    """
    backend.begin_music_sequence()
    seq = backend.music_sequence
    await backend._write('project_manager', 'export_recovery_project', {'name': seq.project_name,
        'path': str(seq.backup_path), 'expected_project_id': seq.project_id})
    await backend._write('media_pool', 'safe_import_media', {'paths': [seq.binding['soundtrack_path']]})
    await backend._write('timeline', 'music_add_stereo_track',
                         {'expected_count': seq.snapshot['structure']['tracks']['audio']['track_count']})
    await backend.read_music_track()
    await backend._write('timeline', 'music_append_soundtrack', {'clip_id': seq.media_id,
        'path': seq.binding['soundtrack_path'], 'track_index': seq.track_index,
        'end_frame': seq.binding['timeline_rate']['frames'], 'expected_fps': seq.timeline_fps})
    await backend.read_music_track()
    source = await backend.read_music_source_times()
    grade = await backend.verify_final_music_grade()
    if (seq.phase != 'verified_pending_listening' or source.get('status') != 'soundtrack_source_time_verified'
            or grade.get('status') != 'music_grade_and_parent_verified'):
        raise ValueError('music native phases did not complete their exact evidence')
    return {'status': 'recovered_music_native_evidence_pending_publication',
            'audio_review': 'audio_not_reviewed', 'final_film': False,
            'automatic_retry_allowed': False, 'source_time': source, 'grade_checkpoint': grade}


def validate_recovered_music_ledger(workspace, job, journal, prepared, binding, grade_inputs):
    """Verify a prepared ledger against caller-supplied trusted task bindings.

    This helper does not establish those bindings or recompute FCPXML ranges;
    the future consumer must derive them from the closed task and check the
    initial snapshot and native clock independently before accepting a receipt.
    """
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.resolve_production_actions import compile_production_action
    job = Path(job); journal = Path(journal)
    candidate = prepared['candidate']; ledger = prepared['native_ledger']
    if (not isinstance(ledger, dict) or len(ledger) > 128 or not isinstance(candidate, dict)
            or candidate.get('audio_review') != 'audio_not_reviewed' or candidate.get('final_film') is not False
            or candidate.get('status') != 'soundtrack_applied_pending_listening_render'
            or candidate.get('job_id') != job.name or candidate.get('plan_sha256') != binding.get('plan_sha256')):
        raise ValueError('music prepared ledger identity or scope is invalid')
    count = _read(journal / 'music-track-publication.json', MAX_EVENT).get('native_operations')
    if type(count) is not int or not 7 <= count <= 9:
        raise ValueError('music native operation count is invalid')
    names = {f'operation-{i:04d}.{suffix}.json' for i in range(1, count + 1)
             for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
    if {p.name for p in journal.glob('operation-*.json')} != names or list(journal.glob('*.unknown.json')):
        raise ValueError('music native journal has missing or extra operations')
    keys = [('project_manager', 'export_recovery_project')]
    keys += [('timeline', 'export')] * (count - 6)
    keys += [('project_manager', 'export_recovery_project'), ('media_pool', 'safe_import_media'),
             ('timeline', 'music_add_stereo_track'), ('timeline', 'music_append_soundtrack'),
             ('project_manager', 'export_recovery_project')]
    inputs = prepared['input_binding']; expected_context = {
        'project_id': grade_inputs['project_id'], 'timeline_id': grade_inputs['timeline_ids']['child']}
    if (candidate.get('working_timeline_id') != expected_context['timeline_id']
            or candidate.get('soundtrack_path') != inputs.get('soundtrack_path')
            or candidate.get('original_unchanged') is not True or candidate.get('picture_unchanged') is not True):
        raise ValueError('music candidate differs from its bound picture or soundtrack')
    expected_paths = set(); records = {}; previous = None; clock_paths = set()
    for index, expected_key in enumerate(keys, 1):
        prefix = f'operation-{index:04d}'; parts = {}
        for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority'):
            path = journal / f'{prefix}.{suffix}.json'; expected_paths.add(str(path))
            if ledger.get(str(path)) != _sha(path): raise ValueError('music native operation evidence changed')
            parts[suffix] = _read(path, MAX_EVENT)
        intent = parts['prepared']; done = parts['verified']; observed = parts['observed']; authority = parts['authority']
        if ((intent.get('tool'), intent.get('action')) != expected_key or intent.get('operation_id') != prefix
                or intent.get('expected_context') != expected_context
                or any(intent.get(k) != v for k, v in binding.items())
                or any(parts['dispatched'].get(k) != v or done.get(k) != v for k, v in intent.items())
                or done.get('status') != 'verified' or done.get('value') != observed.get('value')
                or done.get('readback') != observed.get('snapshot')
                or previous is not None and previous != intent.get('preflight')
                or authority.get('operation_id') != prefix or authority.get('job_id') != job.name
                or authority.get('plan_sha256') != binding.get('plan_sha256')
                or authority.get('journal_directory') != str(journal)):
            raise ValueError('music native operation chain differs')
        previous = done['readback']; records[index] = (intent, done)
        if expected_key in {('project_manager', 'export_recovery_project'), ('timeline', 'export')}:
            artifact = done.get('artifact') or {}; path = Path(artifact.get('path', ''))
            root = job / 'live-source-clock-evidence' if expected_key == ('timeline', 'export') else job
            if (not path.is_absolute() or not path.is_relative_to(root) or path.resolve(strict=True) != path
                    or ledger.get(str(path)) != _sha(path) or ledger[str(path)] != artifact.get('sha256')):
                raise ValueError('music native artifact changed or is outside its scope')
            expected_paths.add(str(path))
            if expected_key == ('timeline', 'export'):
                if artifact.get('format') != 'fcpxml': raise ValueError('music clock format changed')
                clock_paths.add(str(path))
    if previous != prepared.get('final_snapshot'):
        raise ValueError('music final native snapshot differs')
    if len(clock_paths) != count - 6:
        raise ValueError('music source-clock exports are not distinct')
    backup_i, import_i, track_i, append_i = count-4, count-3, count-2, count-1
    backup_intent, backup_done = records[backup_i]; backup_path = Path(backup_done['artifact']['path'])
    backup = verify_music_backup(job, backup_path, expected_context['project_id'], backup_intent['preflight'],
                                backup_done['readback'], backup_done['value'])
    if backup['sha256'] != backup_done['artifact']['sha256'] or str(backup_path) != candidate.get('project_backup'):
        raise ValueError('music backup proof differs')
    import_intent, import_done = records[import_i]
    imported = verify_music_import_transition(import_intent['preflight'], import_done['readback'], import_done['value'],
        soundtrack_path=inputs['soundtrack_path'], expected_fps=inputs['timeline_rate']['numerator'] / inputs['timeline_rate']['denominator'])
    track_intent, track_done = records[track_i]
    track = verify_music_track_transition(track_intent['preflight'], track_done['readback'], track_done['value'])
    append_intent, append_done = records[append_i]
    structural = verify_music_append_transition(append_intent['preflight'], append_done['readback'], append_done['value'],
        track_index=track['track_index'], media_id=imported['media_pool_item_id'], soundtrack_path=inputs['soundtrack_path'])
    if (candidate.get('track_index') != track['track_index'] or candidate.get('media_pool_item_id') != imported['media_pool_item_id']
            or candidate.get('timeline_item', {}).get('id') != structural['timeline_item_id']):
        raise ValueError('music candidate differs from the native track or media')
    first_snapshot = records[1][0]['preflight']
    project_name = first_snapshot['project']['name']
    native_fps = float(first_snapshot['inspection']['timeline_frame_rate'])
    expected_fps = inputs.get('timeline_fps')
    if (type(expected_fps) not in (int, float) or not math.isfinite(expected_fps)
            or not math.isfinite(native_fps) or abs(native_fps - expected_fps) > 0.001):
        raise ValueError('music native timeline frame rate differs from its bound plan')
    exact = {
        1: {'name': project_name, 'path': str(journal / 'CurrentGradeReadback.drp'), 'expected_project_id': expected_context['project_id']},
        backup_i: {'name': project_name, 'path': str(backup_path), 'expected_project_id': expected_context['project_id']},
        import_i: {'paths': [inputs['soundtrack_path']]},
        track_i: {'expected_count': track_intent['preflight']['structure']['tracks']['audio']['track_count']},
        append_i: {'clip_id': imported['media_pool_item_id'], 'path': inputs['soundtrack_path'],
                   'track_index': track['track_index'], 'end_frame': inputs['timeline_rate']['frames'], 'expected_fps': expected_fps},
        count: {'name': project_name, 'path': str(journal / 'AfterMusicGradeReadback.drp'),
                'expected_project_id': expected_context['project_id']},
    }
    for index, (intent, done) in records.items():
        params = intent.get('params')
        if index in exact:
            if params != exact[index]: raise ValueError('music native action parameters differ from the bound attempt')
        else:
            artifact_path = Path(done['artifact']['path'])
            if (not isinstance(params, dict) or set(params) != {'path', 'format'} or params['format'] != 'fcpxml'
                    or artifact_path not in (Path(params['path']), Path(params['path']) / 'Info.fcpxml')):
                raise ValueError('music source-clock export target differs from its artifact')
        _, _, template = compile_production_action(intent['tool'], intent['action'], params,
                                                    expected_context, preflight=intent['preflight'])
        if intent.get('template_sha256') != template:
            raise ValueError('music native action fixed template differs')
    for number, name in ((1, 'checkpoint-proof.json'), (count, 'after-music-grade-proof.json')):
        proof_path = journal / name; expected_paths.add(str(proof_path)); saved = _read(proof_path, MAX_EVENT)
        artifact = records[number][1]['artifact']
        if ledger.get(str(proof_path)) != _sha(proof_path) or artifact.get('grade_proof_sha256') != ledger[str(proof_path)]:
            raise ValueError('music grade proof changed')
        fresh = verify_color_checkpoint(workspace, checkpoint={'path': artifact['path'], 'sha256': artifact['sha256']}, **grade_inputs)
        without_stamps = lambda p: {k: v for k, v in p.items() if k != 'input_stamps'}
        if fresh.get('all_grade_bodies_match') is not True or canonical(without_stamps(fresh)) != canonical(without_stamps(saved)):
            raise ValueError('music grade or source-parent proof differs')
    clock = prepared['source_clock_receipt']; clock_path = Path(clock['path']); expected_paths.add(str(clock_path))
    if clock_path.parent != journal or ledger.get(str(clock_path)) != _sha(clock_path) or ledger[str(clock_path)] != clock['sha256']:
        raise ValueError('music clock receipt changed')
    clock_proof = _read(clock_path, MAX_EVENT)
    if (clock_proof.get('format') != 'montage-recovered-source-clock-1' or clock_proof.get('job_id') != job.name
            or clock_proof.get('plan_sha256') != binding.get('plan_sha256')
            or clock_proof.get('timeline_id') != expected_context['timeline_id'] or clock_proof.get('picture_approved') is not False
            or clock_proof.get('grade_checkpoint_sha256') != records[1][1]['artifact']['sha256']
            or [row.get('timeline_item_id') for row in clock_proof.get('ranges', [])] != grade_inputs['expected_items']
            or clock_proof.get('clock', {}).get('xml_path') not in clock_paths
            or clock_proof['clock']['xml_sha256'] != ledger[clock_proof['clock']['xml_path']]):
        raise ValueError('music clock proof differs from the native ledger')
    read_rows = [('music-track-before.json', track_i, 'track_readback'),
                 ('music-track-after.json', append_i, 'final_track_readback'),
                 ('music-source-time.json', append_i, 'source_time'),
                 ('music-track-publication.json', count, 'publication')]
    for name, number, phase in read_rows:
        path = journal / name; expected_paths.add(str(path)); record = _read(path, MAX_EVENT)
        if ledger.get(str(path)) != _sha(path): raise ValueError('music readback evidence changed')
        track_read = phase != 'source_time'
        tool, action = ('timeline', 'music_track_state') if track_read else ('timeline_item', 'music_get_source_times')
        params = ({'index': track['track_index']} if track_read else
                  {'track_index': track['track_index'], 'clip_id': imported['media_pool_item_id'],
                   'timeline_item_id': structural['timeline_item_id']})
        _, _, template = compile_production_action(tool, action, params, expected_context)
        if (record.get('job_id') != job.name or record.get('plan_sha256') != binding.get('plan_sha256')
                or record.get('expected_context') != expected_context or record.get('music_claim_sha256') != prepared['music_claim_sha256']
                or record.get('native_operations') != number or (record.get('tool'), record.get('action'), record.get('params'), record.get('template_sha256')) != (tool, action, params, template)
                or record.get('snapshot_sha256') != hashlib.sha256(canonical(records[number][1]['readback'])).hexdigest()):
            raise ValueError('music readback is not bound to the native operation')
        value = record.get('value')
        if track_read:
            if (record.get('phase') != phase or not isinstance(value, dict) or type(value.get('index')) is not int
                    or value['index'] != track['track_index'] or not isinstance(value.get('sub_type'), str)
                    or value['sub_type'].casefold() != 'stereo' or value.get('enabled') is not True or value.get('locked') is not False):
                raise ValueError('music track readback is not enabled unlocked stereo')
        else:
            verified = verify_music_source_times(structural, value, media_id=imported['media_pool_item_id'], technical_probe=inputs['audio_probe'])
            if record.get('verified') != verified or value['source_start_seconds'] != candidate.get('source_start_seconds') or value['source_end_seconds'] != candidate.get('source_end_seconds'):
                raise ValueError('music source-time proof differs')
    if set(ledger) != expected_paths:
        raise ValueError('music ledger has missing or unrelated evidence')
    def audio_tracks(snapshot):
        return [{'index': row['track_index'], 'items': [
            {'name': item['name'], 'id': item['timeline_item_id'], 'start': item['start'],
             'end': item['end'], 'duration': item['duration']} for item in row['items']]}
            for row in snapshot['structure']['tracks']['audio']['tracks']]
    before_audio = audio_tracks(backup_intent['preflight']); after_audio = audio_tracks(prepared['final_snapshot'])
    item = prepared['final_snapshot']['structure']['tracks']['audio']['tracks'][track['track_index'] - 1]['items'][0]
    time_value = _read(journal / 'music-source-time.json', MAX_EVENT)['value']
    receipt_path = backup_path.parent / 'operation.json'
    expected_candidate = {'job_id': job.name, 'plan_sha256': binding['plan_sha256'],
        'status': 'soundtrack_applied_pending_listening_render', 'receipt_path': str(receipt_path),
        'music_receipt_path': inputs['music_receipt_path'], 'soundtrack_path': inputs['soundtrack_path'],
        'working_timeline_id': expected_context['timeline_id'], 'track_index': track['track_index'],
        'timeline_item': after_audio[track['track_index'] - 1]['items'][0],
        'media_pool_item_id': imported['media_pool_item_id'], 'source_start_frame': 0,
        'source_end_frame': inputs['timeline_rate']['frames'], 'source_end_native': item['native_source_end'],
        'source_start_seconds': time_value['source_start_seconds'], 'source_end_seconds': time_value['source_end_seconds'],
        'source_range_verification': 'native_audio_sample_time', 'project_backup': str(backup_path),
        'native_audio_readback': {'id': structural['timeline_item_id'], 'source_start': item['source_start'],
                                  'source_end_native': item['native_source_end']},
        'before_audio': before_audio, 'after_audio': after_audio, 'original_unchanged': True,
        'picture_unchanged': True, 'audio_review': 'audio_not_reviewed', 'final_film': False,
        'official_music': {'format': 'montage-recovered-music-publication-1',
                           'journal_directory': str(journal), 'music_claim_sha256': prepared['music_claim_sha256']}}
    if candidate != expected_candidate:
        raise ValueError('music receipt differs from the independently reconstructed native evidence')
    return {'status': 'music_ledger_verified', 'audio_review': 'audio_not_reviewed', 'final_film': False}


def validate_published_recovered_music(workspace, job, digest, candidate, *, _active_backend=None, _return_evidence=False, _lease=None):
    """Re-derive task evidence and validate one closed recovered music receipt."""
    from scripts.openmontage_source_clock import verify_source_clock
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend

    workspace = Path(workspace); job = Path(job); plan = job / 'assembly-plan.json'
    held=_lease
    if held is not None:_check_soundtrack_lease(held,workspace,job,digest)
    if _active_backend is not None:
        if _lease is not None:raise ValueError('ambiguous music evidence lease')
        from scripts.resolve_internal_instance import _validate_native_lease
        held=getattr(_active_backend,'_native_lease',None)
        state=_validate_native_lease(held,workspace,job.name,digest,journal=_active_backend.directory,
                                    purpose='apply_recovered_music',context=_active_backend.expected_context)
        if state.backend() is not _active_backend:
            raise ValueError('music native capability belongs to a different backend')
    backend = (RecoveredGradeCheckpointBackend(workspace, str(plan), digest) if held is None else
               RecoveredGradeCheckpointBackend(workspace, str(plan), digest, _lease=held))
    backend._bind_environment()
    if backend.job != job or not isinstance(candidate, dict):
        raise ValueError('music publication task identity differs')
    proof = candidate.get('official_music')
    if (not isinstance(proof, dict) or set(proof) != {'format', 'journal_directory', 'music_claim_sha256'}
            or proof['format'] != 'montage-recovered-music-publication-1'):
        raise ValueError('music publication has no recovered native proof')
    journal = Path(proof['journal_directory']); receipt_path = Path(candidate.get('receipt_path', ''))
    if (journal.parent != job or journal.resolve(strict=True) != journal
            or not re.fullmatch(r'native-official-recovered-music-[0-9a-f]{32}', journal.name)
            or receipt_path.parent.parent != job or receipt_path.name != 'operation.json'
            or not re.fullmatch(r'music-apply-[0-9a-f]{32}', receipt_path.parent.name)
            or receipt_path.resolve(strict=True) != receipt_path):
        raise ValueError('music publication journal or receipt is outside its task')
    pointer = job / 'music-apply-attempt.json'; claim_path = job / 'music-native-attempt.json'
    if (_read(pointer, MAX_EVENT) != candidate or _read(receipt_path, MAX_EVENT) != candidate
            or _sha(claim_path) != proof['music_claim_sha256']):
        raise ValueError('music receipt, pointer or exclusive attempt changed')
    claim = _read(claim_path, MAX_EVENT); binding = _read(journal / 'binding.json')
    if _active_backend is None:
        session_path = journal / 'retired-authority.json'
    else:
        session_path = workspace / 'work' / OFFICIAL_NATIVE_SESSION
        if (_active_backend.job != job or _active_backend.directory != journal or _active_backend.lease is None
                or _active_backend.unknown or _active_backend.context != backend.expected_context
                or os.path.lexists(workspace / 'work' / ACTIVE_NATIVE_WRITE)):
            raise ValueError('music pre-retirement validation requires its live exclusive session')
    retired = _read(session_path); outcome = _read(journal / 'business-result.json')
    prepared_path = journal / 'music-publication.prepared.json'; prepared = _read(prepared_path, MAX_EVENT)
    verified = _read(journal / 'music-publication.verified.json'); readback_path = journal / 'music-publication.readback.json'
    readback = _read(readback_path, MAX_EVENT)
    ready_path = journal / 'music-publication.retirement-ready.json'
    ready = _read(ready_path) if _active_backend is None else None
    watched = (claim_path, pointer, receipt_path, journal / 'binding.json', session_path,
               journal / 'business-result.json', prepared_path, journal / 'music-publication.verified.json', readback_path)
    if ready is not None: watched += (ready_path,)
    pins = {str(path): _sha(path) for path in watched}
    if (binding.get('backend') != OFFICIAL or binding.get('purpose') != 'apply_recovered_music'
            or binding.get('job_id') != job.name or binding.get('plan_sha256') != digest
            or binding.get('assembly_evidence_sha256') != hashlib.sha256(canonical(backend.anchors)).hexdigest()
            or retired.get('format') != 'montage-official-native-session-1'
            or type(retired.get('owner_pid')) is not int or retired['owner_pid'] <= 0
            or _active_backend is not None and retired['owner_pid'] != os.getpid()
            or retired.get('job_id') != job.name or retired.get('plan_sha256') != digest
            or retired.get('journal_directory') != str(journal)
            or claim.get('format') != 'montage-official-music-attempt-1' or claim.get('job_id') != job.name
            or claim.get('plan_sha256') != digest or claim.get('journal_directory') != str(journal)
            or claim.get('output_directory') != str(receipt_path.parent) or claim.get('automatic_retry_allowed') is not False
            or claim.get('audio_review') != 'audio_not_reviewed' or claim.get('final_film') is not False
            or claim.get('input_binding_sha256') != hashlib.sha256(canonical(prepared['input_binding'])).hexdigest()
            or prepared.get('format') != 'montage-recovered-music-publication-prepared-1'
            or prepared.get('candidate') != candidate or prepared.get('music_claim_sha256') != proof['music_claim_sha256']
            or prepared.get('source_anchors_sha256') != hashlib.sha256(canonical(backend.anchors)).hexdigest()
            or verified.get('status') != 'verified_pending_independent_consumer'
            or verified.get('receipt_path') != str(receipt_path) or verified.get('receipt_sha256') != _sha(receipt_path)
            or verified.get('pointer_sha256') != _sha(pointer) or verified.get('prepared_sha256') != _sha(prepared_path)
            or verified.get('readback_sha256') != _sha(readback_path) or verified.get('audio_review') != 'audio_not_reviewed'
            or verified.get('final_film') is not False or outcome.get('status') != candidate.get('status')
            or outcome.get('job_id') != job.name or outcome.get('plan_sha256') != digest
            or outcome.get('receipt_path') != str(receipt_path) or outcome.get('audio_review') != 'audio_not_reviewed'
            or outcome.get('final_film') is not False):
        raise ValueError('music publication is not closed or its provenance differs')
    if ready is not None and (ready.get('format') != 'montage-recovered-music-retirement-ready-1'
            or ready.get('status') != 'independently_verified' or ready.get('job_id') != job.name
            or ready.get('plan_sha256') != digest or ready.get('journal_directory') != str(journal)
            or ready.get('music_claim_sha256') != proof['music_claim_sha256']
            or ready.get('receipt_path') != str(receipt_path) or ready.get('receipt_sha256') != _sha(receipt_path)
            or ready.get('verified_sha256') != _sha(journal / 'music-publication.verified.json')
            or ready.get('readback_sha256') != _sha(readback_path)
            or ready.get('snapshot_sha256') != hashlib.sha256(canonical(prepared['final_snapshot'])).hexdigest()
            or ready.get('audio_review') != 'audio_not_reviewed' or ready.get('final_film') is not False):
        raise ValueError('music session retirement proof differs')
    inputs = bind_official_soundtrack_inputs(workspace, str(plan), digest, candidate['music_receipt_path'],
                                            verification={'claim': claim, 'candidate': candidate}, **({} if held is None else {'_lease':held}))
    if inputs != prepared['input_binding']:
        raise ValueError('music published inputs differ from the currently revalidated task')
    count = outcome.get('native_operations')
    if type(count) is not int or count != readback.get('native_operations'):
        raise ValueError('music publication operation count differs')
    ledger_result = validate_recovered_music_ledger(workspace, job, journal, prepared, binding, backend.grade_inputs)
    first = _read(journal / 'operation-0001.prepared.json', MAX_EVENT)['preflight']
    backend._assert_live(first)
    clock = _read(Path(prepared['source_clock_receipt']['path']), MAX_EVENT)
    structure = first['structure']; rows = structure['tracks']['video']['tracks'][0]['items']
    native = [{'timeline_item_id': row['timeline_item_id'], 'source_start': row['source_start'],
               'source_end': row['native_source_end'], 'right_offset': row['right_offset']} for row in rows]
    clock_data = clock['clock']
    ranges = verify_source_clock(Path(clock_data['xml_path']), backend.receipt['shots'], backend.media, structure,
        float(first['inspection']['timeline_frame_rate']), native,
        audio_clock_evidence=clock_data.get('audio_sample_clocks'))
    if ranges != clock.get('ranges'):
        raise ValueError('music source clock differs from freshly revalidated ranges')
    context = backend.expected_context; snapshot = prepared['final_snapshot']
    track_params = {'index': candidate['track_index']}
    source_params = {'track_index': candidate['track_index'], 'clip_id': candidate['media_pool_item_id'],
                     'timeline_item_id': candidate['timeline_item']['id']}
    _, _, track_template = compile_production_action('timeline', 'music_track_state', track_params, context)
    _, _, time_template = compile_production_action('timeline_item', 'music_get_source_times', source_params, context)
    track = readback.get('track', {}); source = readback.get('source_time', {})
    track_value = track.get('value'); time_value = source.get('value')
    structural = {'status': 'soundtrack_structure_verified', 'timeline_item_id': candidate['timeline_item']['id']}
    time_verified = verify_music_source_times(structural, time_value, media_id=candidate['media_pool_item_id'],
                                              technical_probe=inputs['audio_probe'])
    if (readback.get('format') != 'montage-recovered-music-publication-readback-1'
            or readback.get('job_id') != job.name or readback.get('plan_sha256') != digest
            or readback.get('expected_context') != context or readback.get('music_claim_sha256') != proof['music_claim_sha256']
            or readback.get('snapshot_sha256') != hashlib.sha256(canonical(snapshot)).hexdigest()
            or track.get('params') != track_params or track.get('template_sha256') != track_template
            or not isinstance(track_value, dict) or set(track_value) != {'index', 'sub_type', 'enabled', 'locked'}
            or type(track_value['index']) is not int or track_value['index'] != candidate['track_index']
            or not isinstance(track_value['sub_type'], str) or track_value['sub_type'].casefold() != 'stereo'
            or track_value['enabled'] is not True or track_value['locked'] is not False
            or source.get('params') != source_params or source.get('template_sha256') != time_template
            or source.get('verified') != time_verified or time_value['source_start_seconds'] != candidate['source_start_seconds']
            or time_value['source_end_seconds'] != candidate['source_end_seconds']):
        raise ValueError('music final track or sample-time readback is invalid')
    backend._check_anchors()
    fresh = bind_official_soundtrack_inputs(workspace, str(plan), digest, candidate['music_receipt_path'],
                                            verification={'claim': claim, 'candidate': candidate}, **({} if held is None else {'_lease':held}))
    if (fresh != inputs or any(_sha(Path(path)) != sha for path, sha in pins.items())
            or any(_sha(Path(path)) != sha for path, sha in prepared['native_ledger'].items())):
        raise ValueError('music publication evidence changed during independent validation')
    if _lease is not None:_check_soundtrack_lease(_lease,workspace,job,digest)
    if _active_backend is not None:
        state=_validate_native_lease(held,workspace,job.name,digest,journal=_active_backend.directory,
                                    purpose='apply_recovered_music',context=_active_backend.expected_context)
        if state.backend() is not _active_backend:
            raise ValueError('music native capability owner changed during validation')
    if _return_evidence:
        if _active_backend is not None:
            raise ValueError('music consumer requires a closed retired publication')
        return {'candidate': copy.deepcopy(candidate), 'ledger': ledger_result,
            'final_snapshot': copy.deepcopy(snapshot), 'input_binding': copy.deepcopy(inputs),
            'track_value': copy.deepcopy(track_value), 'source_time_value': copy.deepcopy(time_value),
            'readback_path': str(readback_path), 'readback_sha256': pins[str(readback_path)],
            'anchors': {**backend.anchors, **inputs['anchors'], **prepared['native_ledger'], **pins}}
    return ledger_result


async def apply_recovered_music(workspace, params):
    """Apply one recovered-task soundtrack through the official native backend."""
    from scripts.resolve_official_actions import OfficialActions
    backend = RecoveredMusicBackend(workspace, params['plan_path'], params['plan_sha256'], params['music_receipt_path'])
    async with backend:
        identity = await OfficialActions(backend.client)('connection', 'context')
        context = {key: identity['identity'][key] for key in ('project_id', 'timeline_id')}
        if (identity.get('database_type') != 'Disk' or not identity.get('resolve_version', '').startswith('21.1.')
                or context != backend.expected_context):
            raise ValueError('music requires the current local recovered project and child timeline')
        backend.context = context
        snapshot = await backend._snapshot(); backend._assert_live(snapshot); backend.metadata = snapshot
        await backend.export_grade_checkpoint()
        await backend.verify_source_clock()
        await run_recovered_music_steps(backend)
        prepared = await backend.prepare_music_publication()
        await backend.close_prepared_music_publication()
        await backend.validate_music_before_retirement()
    candidate = prepared['candidate']
    validate_published_recovered_music(workspace, backend.job, params['plan_sha256'], candidate)
    return candidate
