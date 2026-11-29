"""Evidence-bound state for one official delivery job; no native I/O here."""
from __future__ import annotations

import math
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from scripts.resolve_production_actions import DELIVERY_JOB_FIELDS, delivery_restore_timecode
from scripts.resolve_delivery_restart import _reuse_selection_from_state


def delivery_snapshot_matches(after,before,*,allow_rendering=False):
    """Preserve all content; allow only native Deliver/last-frame navigation."""
    if not isinstance(after,dict) or not isinstance(before,dict):return False
    left=dict(after);right=dict(before)
    if allow_rendering:
        if type(left.get('rendering')) is not bool or right.get('rendering') is not False:return False
        left['rendering']=False
    if left==right:return True
    last_picture = delivery_restore_timecode(right)
    if last_picture is not None and _create_view_matches(left, right, last_picture):
        return True
    from scripts.resolve_delivery_restart import _postflight_matches
    return _postflight_matches(left,right)


def _create_view_matches(after, before, restore_timecode):
    if restore_timecode is None:
        return after == before
    return (restore_timecode == delivery_restore_timecode(before)
            and after == {**before, 'view': {**before['view'], 'timecode': restore_timecode}})


def _state_attempt(state):
    from scripts.resolve_delivery_restart import select_delivery_attempt
    selection=select_delivery_attempt(state.job,state.digest)
    if (state.attempt_directory!=Path(selection['attempt_path'])
            or state.attempt_selection!=selection['selection_binding']
            or selection['mode'] in {'restart','restart_after_no_start'} and str(state.output)!=selection['output_path']):
        raise ValueError('delivery state differs from independently selected attempt')
    if (selection['mode'] in {'restart','restart_after_no_start'} and state.directory_identity !=
            selection['selection_binding']['output_directory_identity']):
        raise ValueError('delivery state output directory identity differs from restart proof')
    if (getattr(state,'retained_jobs',[]) != selection.get('retained_jobs',[])
            or getattr(state,'retained_output',None) != selection.get('retained_output')):
        raise ValueError('delivery retained job or output differs from its independent selection')
    return state.attempt_directory


def _binding(state):
    value = {'format': 'montage-official-delivery-attempt-1', 'plan_sha256': state.digest,
        'job_path': str(state.job), 'output_path': str(state.output),
        'directory_identity': state.directory_identity, 'timeline_id': state.timeline_id,
        'timeline_name': state.timeline_name, 'start_frame': state.start_frame,
        'end_frame': state.end_frame, 'fps': state.fps, 'with_audio': state.with_audio}
    if state.attempt_selection is not None:
        value['attempt_selection'] = state.attempt_selection
    if state.restore_timecode is not None:
        value['restore_timecode'] = state.restore_timecode
    return value


class DeliveryJobState:
    """Never replay a create/start and never infer success from render inactivity."""
    def __init__(self, job, digest, output_path, *, timeline_id, timeline_name, start_frame, end_frame, fps, with_audio,
                 _recovery=False, restore_timecode=None):
        self.job = Path(job); self.output = Path(output_path)
        if (self.job.resolve(strict=True) != self.job or self.output.parent.parent != self.job
                or not re.fullmatch(r'final-[0-9a-f]{32}', self.output.parent.name)
                or self.output.name != 'Film.mp4' or self.output.parent.resolve(strict=True) != self.output.parent
                or self.output.resolve() != self.output or (not _recovery and os.path.lexists(self.output))
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or not isinstance(timeline_id, str) or not timeline_id or type(with_audio) is not bool
                or not isinstance(timeline_name, str) or not timeline_name
                or type(start_frame) is not int or type(end_frame) is not int or end_frame <= start_frame
                or type(fps) not in (int, float) or not math.isfinite(fps) or not 1 <= fps <= 240):
            raise ValueError('delivery requires one fresh task-local MP4 and exact timeline settings')
        from scripts.resolve_delivery_restart import select_delivery_attempt
        selection = select_delivery_attempt(self.job, digest)
        self.attempt_directory = Path(selection['attempt_path'])
        self.attempt_selection = selection['selection_binding']
        self.retained_jobs = copy.deepcopy(selection.get('retained_jobs',[]))
        self.retained_output = copy.deepcopy(selection.get('retained_output'))
        if selection['mode'] in {'restart','restart_after_no_start'} and selection['output_path'] != str(self.output):
            raise ValueError('delivery output differs from its independently selected restart')
        self.digest = digest; self.timeline_id = timeline_id; self.timeline_name = timeline_name
        self.start_frame = start_frame; self.end_frame = end_frame; self.fps = fps; self.with_audio = with_audio
        self.restore_timecode = restore_timecode
        self._check_restore_timecode()
        directory_stat = self.output.parent.stat()
        self.directory_identity = {'device': directory_stat.st_dev, 'inode': directory_stat.st_ino}
        if (selection['mode'] in {'restart','restart_after_no_start'} and self.directory_identity !=
                selection['selection_binding']['output_directory_identity']):
            raise ValueError('delivery restart output identity changed during state binding')
        self.bound_job = None
        self.format_verified = False
        self.phase = 'recovery' if _recovery else 'create'; self.job_id = None; self.pending = None

    def _check_restore_timecode(self):
        if self.restore_timecode is not None:
            from scripts.resolve_capture_backend import frame_timecode
            if (not isinstance(self.restore_timecode, str) or self.restore_timecode != frame_timecode(
                    self.end_frame - 1, self.fps, drop=';' in self.restore_timecode)):
                raise ValueError('delivery restore timecode must identify its final picture')

    def create_intent(self):
        if self.phase != 'create' or self.pending is not None or os.path.lexists(self.output):
            raise ValueError('delivery creation is not available or output already exists')
        self.pending = 'create'
        return self._create_parameters()

    def _create_parameters(self):
        value = {'output_directory': str(self.output.parent), 'fps': self.fps, 'with_audio': self.with_audio}
        if self.restore_timecode is not None: value['restore_timecode'] = self.restore_timecode
        if self.retained_jobs: value['retained_jobs'] = copy.deepcopy(self.retained_jobs)
        return value

    def accept_created(self, value):
        if self.phase != 'create' or self.pending != 'create' or not isinstance(value, dict):
            raise ValueError('delivery has no pending create acknowledgement')
        job_id = value.get('job_id'); before = value.get('before_job_ids'); after = value.get('after_job_ids')
        row = value.get('job'); format_binding = value.get('format_binding')
        try: fps = float(row.get('FrameRate')) if isinstance(row, dict) else float('nan')
        except (TypeError, ValueError): fps = float('nan')
        if (value.get('success') is not True or not isinstance(job_id, str) or not job_id
                or not isinstance(before, list) or not isinstance(after, list)
                or any(not isinstance(i, str) or not i for i in before + after)
                or len(before) != len(set(before)) or len(after) != len(set(after))
                or getattr(self,'retained_jobs',[]) and before != [r['row']['JobId'] for r in self.retained_jobs]
                or job_id in before or set(after) != set(before) | {job_id}
                or not isinstance(row, dict) or set(row) != DELIVERY_JOB_FIELDS or row.get('JobId') != job_id
                or any(not isinstance(row.get(key), str) or not row[key] for key in ('VideoCodec', 'VideoFormat'))
                or not isinstance(format_binding, dict) or set(format_binding) != {'format', 'codec', 'format_label', 'codec_label'}
                or format_binding.get('format') != 'mp4' or format_binding.get('codec') != 'H264'
                or not isinstance(format_binding.get('format_label'), str) or not format_binding['format_label']
                or not isinstance(format_binding.get('codec_label'), str) or not format_binding['codec_label']
                or any(len(format_binding[k]) > 128 or '\x00' in format_binding[k] for k in ('format_label', 'codec_label'))
                or row.get('VideoFormat') != format_binding['format_label'] or row.get('VideoCodec') != format_binding['codec_label']
                or row.get('TargetDir') != str(self.output.parent) or row.get('OutputFilename') != self.output.name
                or row.get('TimelineName') != self.timeline_name or row.get('RenderMode') != 'Single clip'
                or type(row.get('MarkIn')) is not int or row['MarkIn'] != self.start_frame
                or type(row.get('MarkOut')) is not int or row['MarkOut'] != self.end_frame - 1
                or type(row.get('FormatWidth')) is not int or row['FormatWidth'] != 1920
                or type(row.get('FormatHeight')) is not int or row['FormatHeight'] != 1080
                or not math.isfinite(fps) or abs(fps - self.fps) > 0.001
                or row.get('IsExportVideo') is not True or row.get('IsExportAudio') is not self.with_audio):
            self.phase = 'unknown'; raise ValueError('created delivery job has no exact unique bound readback')
        self.job_id = job_id; self.bound_job = dict(row); self.format_verified = True
        self.pending = None; self.phase = 'start'

    def check_output_directory(self, *, require_absent=True):
        """Host-only filesystem check; the official script sandbox cannot import os."""
        try:
            info = self.output.parent.stat()
            valid = (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022
                     and self.output.parent.resolve(strict=True) == self.output.parent
                     and {'device': info.st_dev, 'inode': info.st_ino} == self.directory_identity
                     and (not require_absent or not os.path.lexists(self.output)))
        except OSError:
            valid = False
        if not valid:
            raise ValueError('delivery output directory changed or output already exists')

    def check_retained_output(self):
        if not self.retained_output: return
        data = self.retained_output;old = Path(data['path'])
        try:
            info = old.parent.stat()
            valid = (old.name == 'Film.mp4' and old.parent.parent == self.job
                and old.parent != self.output.parent and old.parent.resolve(strict=True) == old.parent
                and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022
                and {'device':info.st_dev,'inode':info.st_ino} == data['directory_identity']
                and not any(old.parent.iterdir()))
        except OSError: valid = False
        if not valid: raise ValueError('retained unused delivery output changed or is no longer empty')

    def _start_parameters(self):
        value = {'job_id':self.job_id,'bound_job':dict(self.bound_job),'directory_identity':dict(self.directory_identity)}
        if self.retained_jobs: value['retained_jobs'] = copy.deepcopy(self.retained_jobs)
        return value

    def start_intent(self):
        if self.phase != 'start' or self.pending is not None or not self.job_id:
            raise ValueError('delivery start is not available or was already attempted')
        self.check_output_directory();self.check_retained_output()
        self.pending = 'start'
        return self._start_parameters()

    def accept_started(self, value):
        if self.phase != 'start' or self.pending != 'start' or value != {'success': True, 'job_id': self.job_id}:
            self.phase = 'unknown'; raise ValueError('delivery start acknowledgement differs from its bound job')
        self.check_output_directory(require_absent=False);self.check_retained_output()
        self.pending = None; self.phase = 'poll'

    def mark_unknown(self):
        if self.pending not in {'create', 'start'}:
            raise ValueError('no dispatched delivery write can be marked unknown')
        self.phase = 'unknown'; self.pending = None

    def status_intent(self):
        if self.phase not in {'poll', 'unknown'} or not self.job_id or not self.bound_job:
            raise ValueError('delivery status has no known job identity')
        value = {'job_id':self.job_id,'bound_job':dict(self.bound_job)}
        if self.retained_jobs:value['retained_jobs']=copy.deepcopy(self.retained_jobs)
        return value

    def observe(self, value):
        if self.phase not in {'poll', 'unknown'} or not self.job_id or not isinstance(value, dict):
            raise ValueError('delivery status has no known job identity')
        status = value.get('status')
        if (value.get('job_id') != self.job_id or type(value.get('rendering')) is not bool
                or not isinstance(status, dict) or set(status) != {'JobStatus', 'CompletionPercentage'}
                or not isinstance(status['JobStatus'], str)):
            raise ValueError('delivery status belongs to another or invalid job')
        percent = status['CompletionPercentage']
        if percent is not None and (type(percent) not in (int, float) or not math.isfinite(percent) or not 0 <= percent <= 100):
            raise ValueError('delivery progress is invalid')
        state = status['JobStatus']
        if state == 'Complete':
            if percent != 100:
                raise ValueError('delivery completion lacks a complete progress readback')
            if value['rendering']:
                return {'status': 'complete_waiting_renderer_idle', 'job_id': self.job_id, 'final_film': False}
            return {'status': 'complete_requires_reconciliation' if self.phase == 'unknown' else 'complete_pending_file_inspection',
                    'job_id': self.job_id, 'final_film': False}
        if state in {'Failed', 'Cancelled'}:
            return {'status': 'failed_requires_inspection', 'job_id': self.job_id, 'final_film': False}
        return {'status': 'pending_or_unrecognized', 'job_id': self.job_id, 'final_film': False}


class DeliveryAttemptJournal:
    """One exclusive delivery attempt. Existing attempts are never reopened for writes.

    The caller must hold the native host lease and global write authority. This
    journal is an additional per-task barrier, not a replacement for either.
    """
    def __init__(self, state):
        from scripts.resolve_production_backend import _event
        if not isinstance(state, DeliveryJobState) or state.phase != 'create' or state.pending is not None:
            raise ValueError('fresh delivery state required')
        self.state = state
        self.directory = _state_attempt(state)
        # A crash at any point leaves this directory as a permanent no-replay claim.
        self.directory.mkdir(mode=0o700)
        fd = os.open(state.job, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
        _event(self.directory / 'binding.json', _binding(state))

    def dispatch_create(self):
        from scripts.resolve_production_backend import _event
        intent = self.state.create_intent()
        try:
            _event(self.directory / 'create-dispatched.json', {'intent': intent, 'automatic_retry_allowed': False})
        except BaseException:
            self.state.mark_unknown(); raise
        return intent

    def accept_created(self, value):
        from scripts.resolve_production_backend import _event
        self.state.accept_created(value)
        try:
            _event(self.directory / 'create-verified.json', {'value': value})
        except BaseException:
            self.state.phase = 'unknown'; raise

    def dispatch_start(self):
        from scripts.resolve_production_backend import _event
        if not (self.directory / 'create-verified.json').is_file():
            raise ValueError('durable verified creation is required before start')
        intent = self.state.start_intent()
        try:
            _event(self.directory / 'start-dispatched.json', {'intent': intent, 'automatic_retry_allowed': False})
        except BaseException:
            self.state.mark_unknown(); raise
        return intent

    def accept_started(self, value):
        from scripts.resolve_production_backend import _event
        self.state.accept_started(value)
        try:
            _event(self.directory / 'start-verified.json', {'value': value})
        except BaseException:
            self.state.phase = 'unknown'; raise


def recover_delivery_for_read_only(job, digest, output_path, *, timeline_id, timeline_name,
                                   start_frame, end_frame, fps, with_audio):
    """Recover an identified job for observation only; never restore write authority.

    Inputs must independently come from the currently verified task and timeline.
    Native reads still require the existing host/session and context checks.
    """
    from scripts.resolve_task_backend import _read
    state = DeliveryJobState(job, digest, output_path, timeline_id=timeline_id, timeline_name=timeline_name,
                             start_frame=start_frame, end_frame=end_frame, fps=fps, with_audio=with_audio,
                             _recovery=True)
    return _recover_delivery_state_for_read_only(state)


def _recover_delivery_state_for_read_only(state):
    """Check an already constructed observation state; never grants a start."""
    from scripts.resolve_task_backend import _read
    directory = _state_attempt(state)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
            or directory.resolve(strict=True) != directory):
        raise ValueError('unsafe delivery journal directory')
    binding = _read(directory / 'binding.json')
    state.restore_timecode = binding.get('restore_timecode')
    state._check_restore_timecode()
    if binding != _binding(state):
        raise ValueError('delivery recovery binding does not match verified task')
    create = {'intent':state._create_parameters(),'automatic_retry_allowed':False}
    if _read(directory / 'create-dispatched.json') != create:
        raise ValueError('delivery create dispatch evidence differs')
    verified = _read(directory / 'create-verified.json')
    if set(verified) != {'value'}:
        raise ValueError('delivery create evidence is invalid')
    state.phase = 'create'; state.pending = 'create'
    state.accept_created(verified['value'])
    start_path = directory / 'start-dispatched.json'
    verified_path = directory / 'start-verified.json'
    if os.path.lexists(start_path):
        intent = state._start_parameters()
        if _read(start_path) != {'intent': intent, 'automatic_retry_allowed': False}:
            raise ValueError('delivery start dispatch evidence differs')
        if os.path.lexists(verified_path) and _read(verified_path) != {'value': {'success': True, 'job_id': state.job_id}}:
            raise ValueError('delivery start acknowledgement differs')
    elif os.path.lexists(verified_path):
        raise ValueError('delivery start acknowledgement lacks dispatch')
    # Even a verified start does not prove that the surrounding authority was
    # retired cleanly; recovery stays read-only until separately reconciled.
    state.phase = 'unknown'; state.pending = None
    return state


def validate_delivery_write_ledger(state, native_journal, expected_context):
    """Recheck create/start records against the existing native authority ledger.

    This validates provenance only. It neither polls Resolve nor retires any
    authority, and does not establish that the rendered output is acceptable.
    """
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import MAX_EVENT
    from scripts.resolve_task_backend import _read, OFFICIAL
    if (not isinstance(state, DeliveryJobState) or state.phase != 'unknown' or not state.job_id
            or not isinstance(expected_context, dict) or set(expected_context) != {'project_id', 'timeline_id'}
            or expected_context.get('timeline_id') != state.timeline_id
            or not isinstance(expected_context.get('project_id'), str) or not expected_context['project_id']):
        raise ValueError('delivery ledger requires a read-only recovered task identity')
    journal = Path(native_journal); attempt = _state_attempt(state)
    if (journal.parent != state.job or journal.resolve(strict=True) != journal
            or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}', journal.name)
            or any(journal.glob('operation-*.unknown.json'))):
        raise ValueError('delivery native journal is outside the task or contains an unknown operation')
    binding = _read(journal / 'binding.json', MAX_EVENT)
    if (binding.get('backend') != OFFICIAL or binding.get('job_id') != state.job.name or binding.get('plan_sha256') != state.digest
            or binding.get('plan_path') != str(state.job / 'assembly-plan.json')
            or binding.get('purpose') != 'deliver_recovered_music'):
        raise ValueError('delivery native journal task binding differs')
    expected = {}
    for name, action in (('create', 'delivery_create_job'), ('start', 'delivery_start_job')):
        dispatch = _read(attempt / (name + '-dispatched.json'), MAX_EVENT)
        ack = _read(attempt / (name + '-verified.json'), MAX_EVENT)
        if (set(dispatch) != {'intent', 'automatic_retry_allowed'} or dispatch['automatic_retry_allowed'] is not False
                or set(ack) != {'value'}):
            raise ValueError('delivery attempt dispatch or acknowledgement is invalid')
        expected[action] = (dispatch['intent'], ack['value'])
    if (expected['delivery_create_job'][0] != state._create_parameters()
            or not isinstance(expected['delivery_create_job'][1], dict)
            or expected['delivery_create_job'][1].get('job_id') != state.job_id
            or expected['delivery_start_job'] != (state._start_parameters(), {'success':True, 'job_id':state.job_id})):
        raise ValueError('delivery attempt does not bind the recovered job')
    paths = list(journal.glob('operation-*.verified.json'))
    if len(paths) > 64:
        raise ValueError('delivery operation ledger exceeds its bound')
    found = {}
    for verified_path in paths:
        verified = _read(verified_path, MAX_EVENT)
        action = verified.get('action')
        if verified.get('tool') != 'render' or action not in expected:
            continue
        prefix = verified_path.name.removesuffix('.verified.json')
        if not re.fullmatch(r'operation-[0-9]{4}', prefix) or action in found:
            raise ValueError('delivery native operation is duplicated or malformed')
        prepared = _read(journal / (prefix + '.prepared.json'), MAX_EVENT)
        dispatched = _read(journal / (prefix + '.dispatched.json'), MAX_EVENT)
        observed = _read(journal / (prefix + '.observed.json'), MAX_EVENT)
        authority = _read(journal / (prefix + '.authority.json'), MAX_EVENT)
        intent, ack = expected[action]
        preflight = prepared.get('preflight')
        if not isinstance(preflight, dict):
            raise ValueError('delivery native operation lacks preflight')
        _, _, template_sha = compile_production_action('render', action, intent, expected_context, preflight=preflight)
        if (prepared.get('operation_id') != prefix or prepared.get('params') != intent
                or prepared.get('expected_context') != expected_context or prepared.get('template_sha256') != template_sha
                or any(prepared.get(k) != v for k, v in binding.items())
                or any(dispatched.get(k) != v or verified.get(k) != v for k, v in prepared.items())
                or type(dispatched.get('dispatched_at')) not in (int, float)
                or not math.isfinite(dispatched['dispatched_at']) or dispatched['dispatched_at'] <= 0
                or verified.get('status') != 'verified' or verified.get('value') != ack
                or set(observed) != {'value', 'snapshot'} or observed.get('value') != ack
                or observed.get('snapshot') != verified.get('readback')
                or authority.get('format') != 'montage-active-native-write-1' or authority.get('backend') != OFFICIAL
                or authority.get('operation_id') != prefix or authority.get('job_id') != state.job.name
                or authority.get('plan_sha256') != state.digest or authority.get('journal_directory') != str(journal)
                or authority.get('expected_context') != expected_context):
            raise ValueError('delivery attempt contradicts its native operation evidence')
        after = verified.get('readback')
        if (not isinstance(after, dict) or preflight.get('context') != expected_context
                or after.get('context') != expected_context or preflight.get('rendering') is not False
                or type(after.get('rendering')) is not bool
                or not delivery_snapshot_matches(after,preflight,allow_rendering=True)
                or action == 'delivery_create_job' and not _create_view_matches(after, preflight, state.restore_timecode)):
            raise ValueError('delivery native operation changed unrelated project state')
        found[action] = prefix
    if set(found) != set(expected) or found['delivery_create_job'] >= found['delivery_start_job']:
        raise ValueError('delivery native create/start sequence is incomplete')
    return {'status':'delivery_write_ledger_consistent_pending_completion', 'job_id':state.job_id,
            'create_operation':found['delivery_create_job'], 'start_operation':found['delivery_start_job'],
            'write_retry_allowed':False, 'final_film':False}


def validate_delivery_completion_ledger(state, native_journal, expected_context):
    """Reconcile completed status and exact bytes without granting final approval."""
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import MAX_EVENT, _sha
    from scripts.resolve_task_backend import _read
    from scripts.resolve_backend import canonical
    writes = validate_delivery_write_ledger(state, native_journal, expected_context)
    attempt = _state_attempt(state)
    paths = sorted(attempt.glob('status-*.json'))
    if not paths or len(paths) > 10000 or [p.name for p in paths] != [f'status-{i:05d}.json' for i in range(1, len(paths) + 1)]:
        raise ValueError('delivery status evidence is missing or discontinuous')
    intent = state.status_intent()
    _, _, template_sha = compile_production_action('render', 'delivery_job_status', intent, expected_context)
    last = None; completion_snapshot_sha256 = None
    for path in paths:
        record = _read(path, MAX_EVENT)
        if (set(record) != {'intent', 'value', 'result', 'template_sha256', 'actual_context',
                            'completion_snapshot', 'completion_snapshot_sha256'}
                or canonical(record['intent']) != canonical(intent) or record['actual_context'] != expected_context
                or record['template_sha256'] != template_sha):
            raise ValueError('delivery status record does not bind the same native job and context')
        observed = state.observe(record['value'])
        recorded = record['result']
        if not isinstance(recorded, dict):
            raise ValueError('delivery status result is invalid')
        normalized = dict(recorded)
        if normalized.get('status') == 'complete_pending_file_inspection':
            normalized['status'] = 'complete_requires_reconciliation'
        if normalized != observed:
            raise ValueError('delivery status result contradicts the native readback')
        snapshot = record['completion_snapshot']; snapshot_sha = record['completion_snapshot_sha256']
        if observed['status'] == 'complete_requires_reconciliation':
            if (not isinstance(snapshot, dict) or snapshot.get('context') != expected_context
                    or snapshot.get('rendering') is not False
                    or hashlib.sha256(canonical(snapshot)).hexdigest() != snapshot_sha):
                raise ValueError('delivery completion snapshot is missing or differs')
            completion_snapshot_sha256 = snapshot_sha
        elif snapshot is not None or snapshot_sha is not None:
            raise ValueError('nonterminal delivery status cannot claim a completion snapshot')
        if last is not None and last['status'] in {'complete_requires_reconciliation', 'failed_requires_inspection'}:
            raise ValueError('delivery status continued after a terminal result')
        last = observed
    if last['status'] != 'complete_requires_reconciliation':
        raise ValueError('delivery job has no idle and 100 percent completion readback')
    technical = _read(attempt / 'technical-inspection.json', MAX_EVENT)
    info = state.output.lstat()
    streams = technical.get('streams')
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_size <= 0 or state.output.resolve(strict=True) != state.output
            or technical.get('status') != 'technical_streams_verified_pending_visual_audio_review'
            or technical.get('job_id') != state.job_id or technical.get('path') != str(state.output)
            or technical.get('size_bytes') != info.st_size or technical.get('sha256') != _sha(state.output)
            or technical.get('decode_status') != 'passed' or technical.get('final_film') is not False
            or not isinstance(streams, dict) or type(streams.get('video_frames')) is not int
            or streams['video_frames'] != state.end_frame - state.start_frame
            or type(streams.get('video_fps')) not in (int, float) or not math.isfinite(streams['video_fps'])
            or abs(streams['video_fps'] - state.fps) > 0.001
            or state.with_audio and (streams.get('audio_codec') != 'aac' or streams.get('audio_sample_rate') != 48000
                                     or streams.get('audio_channels') != 2)):
        raise ValueError('delivery technical inspection or output bytes differ')
    return {'status':'delivery_completion_evidence_consistent_pending_review', 'job_id':state.job_id,
            'output_path':str(state.output), 'output_sha256':technical['sha256'],
            'completion_snapshot_sha256':completion_snapshot_sha256,
            'write_ledger':writes, 'audio_review':'audio_not_reviewed', 'final_film':False}


def validate_delivery_native_chain(state, native_journal, expected_context):
    """Check every native operation, not just the delivery create/start pair."""
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import MAX_EVENT, _sha
    from scripts.resolve_task_backend import _read, OFFICIAL
    writes = validate_delivery_write_ledger(state, native_journal, expected_context)
    journal = Path(native_journal); binding = _read(journal / 'binding.json', MAX_EVENT)
    paths = list(journal.glob('operation-*.json'))
    verified = sorted(journal.glob('operation-*.verified.json'))
    count = len(verified)
    if not 5 <= count <= 7:
        raise ValueError('delivery chain needs initial grade, source clock, create, start and final grade')
    names = {f'operation-{i:04d}.{suffix}.json' for i in range(1, count + 1)
             for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
    if {path.name for path in paths} != names:
        raise ValueError('delivery native chain has a missing, extra or unresolved operation')
    keys = [('project_manager','export_recovery_project')] + [('timeline','export')] * (count - 4) + [
        ('render','delivery_create_job'), ('render','delivery_start_job'), ('project_manager','export_recovery_project')]
    previous = None; artifacts = []
    for i, expected_key in enumerate(keys, 1):
        prefix = f'operation-{i:04d}'
        records = {suffix:_read(journal / f'{prefix}.{suffix}.json', MAX_EVENT)
                   for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
        p, d, o, v, a = (records[k] for k in ('prepared', 'dispatched', 'observed', 'verified', 'authority'))
        before = p.get('preflight'); after = v.get('readback')
        if not isinstance(before, dict) or not isinstance(after, dict):
            raise ValueError('delivery operation has no native snapshot')
        _, _, template = compile_production_action(*expected_key, p.get('params'), expected_context, preflight=before)
        if ((p.get('tool'), p.get('action')) != expected_key or p.get('operation_id') != prefix
                or p.get('expected_context') != expected_context or p.get('template_sha256') != template
                or any(p.get(k) != value for k, value in binding.items())
                or any(d.get(k) != value or v.get(k) != value for k, value in p.items())
                or type(d.get('dispatched_at')) not in (int, float) or not math.isfinite(d['dispatched_at'])
                or d['dispatched_at'] <= 0 or v.get('status') != 'verified'
                or set(o) != {'value','snapshot'} or o['value'] != v.get('value') or o['snapshot'] != after
                or a.get('format') != 'montage-active-native-write-1' or a.get('backend') != OFFICIAL
                or a.get('operation_id') != prefix or a.get('job_id') != state.job.name
                or a.get('plan_sha256') != state.digest or a.get('journal_directory') != str(journal)
                or a.get('expected_context') != expected_context
                or before.get('context') != expected_context or after.get('context') != expected_context
                or type(before.get('rendering')) is not bool or type(after.get('rendering')) is not bool):
            raise ValueError('delivery operation evidence or context is inconsistent')
        if previous is not None:
            if i == count:
                if (before.get('rendering') is not False
                        or not delivery_snapshot_matches(before,{**previous,'rendering':False})):
                    raise ValueError('post-render state differs from the start readback')
            elif previous != before:
                raise ValueError('delivery native operation snapshots are not consecutive')
        if expected_key == ('render','delivery_start_job'):
            if before['rendering'] is not False or not delivery_snapshot_matches(after,before,allow_rendering=True):
                raise ValueError('render start changed unrelated native state')
        elif expected_key == ('render','delivery_create_job'):
            if before['rendering'] is not False or not _create_view_matches(after, before, state.restore_timecode):
                raise ValueError('render create changed unrelated native state')
        elif before != after or before['rendering'] is not False:
            raise ValueError('delivery non-start operation changed native state')
        if expected_key in {('timeline','export'), ('project_manager','export_recovery_project')}:
            artifact = v.get('artifact'); path = Path(artifact.get('path', '')) if isinstance(artifact, dict) else Path('')
            if (not path.is_absolute() or not path.is_relative_to(state.job) or path.resolve(strict=True) != path
                    or not path.is_file() or _sha(path) != artifact.get('sha256')):
                raise ValueError('delivery grade or clock artifact changed')
            if i in (1, count):
                expected_name = 'CurrentGradeReadback.drp' if i == 1 else 'AfterDeliveryGradeReadback.drp'
                proof_name = 'checkpoint-proof.json' if i == 1 else 'after-delivery-grade-proof.json'
                if (path != journal / expected_name or p['params'].get('path') != str(path)
                        or p['params'].get('expected_project_id') != expected_context['project_id']
                        or v['value'] != {'success':True, 'project_id':expected_context['project_id'], 'with_stills_and_luts':True}
                        or artifact.get('with_stills_and_luts') is not True
                        or _sha(journal / proof_name) != artifact.get('grade_proof_sha256')):
                    raise ValueError('delivery grade artifact or proof is not its exact bound export')
            elif (p['params'].get('format') != 'fcpxml'
                  or path != Path(p['params']['path']) and path != Path(p['params']['path']) / 'Info.fcpxml'
                  or v['value'] != {'success':True, 'export_type':'EXPORT_FCPXML_1_10', 'export_subtype':'EXPORT_NONE'}):
                raise ValueError('delivery source-clock export differs from its native acknowledgement')
            artifacts.append({'operation_id':prefix, 'path':str(path), 'sha256':artifact['sha256']})
        previous = after
    if (writes['create_operation'] != f'operation-{count-2:04d}'
            or writes['start_operation'] != f'operation-{count-1:04d}'):
        raise ValueError('delivery write records differ from the complete chain')
    return {'status':'delivery_native_chain_consistent_pending_review', 'operation_count':count,
            'artifacts':artifacts, 'write_ledger':writes, 'final_film':False}


@_reuse_selection_from_state
def independently_inspect_delivery_output(state, native_journal, expected_context, receipt):
    """Re-probe and decode the exact completed output without restoring write authority."""
    from scripts.resolve_production_backend import MAX_EVENT
    from scripts.resolve_task_backend import _read
    ledger = validate_delivery_completion_ledger(state, native_journal, expected_context)
    attempt = _state_attempt(state)
    statuses = sorted(attempt.glob('status-*.json'))
    observation = _read(statuses[-1], MAX_EVENT)['value']
    # The recovered state remains read-only; this detached copy only allows the
    # existing pure completion check to run before local file inspection.
    inspection_state = copy.copy(state)
    inspection_state.phase = 'poll'
    saved = _read(attempt / 'technical-inspection.json', MAX_EVENT)
    recomputed = inspect_completed_delivery(inspection_state, observation, receipt,
                                           verify_picture_pixels='sdr_output_pixels' in saved)
    if (recomputed != saved or recomputed.get('sha256') != ledger['output_sha256']
            or validate_delivery_completion_ledger(state, native_journal, expected_context) != ledger):
        raise ValueError('independent delivery output inspection differs from retained evidence')
    return {'status':'delivery_output_independently_inspected_pending_review', 'job_id':state.job_id,
            'output_sha256':ledger['output_sha256'], 'decode_status':'passed',
            'audio_review':'audio_not_reviewed', 'final_film':False}


def verify_delivery_runtime():
    """Check the same PATH-resolved tools used by inspection before native writes."""
    import shutil
    ffmpeg = shutil.which('ffmpeg'); ffprobe = shutil.which('ffprobe')
    if ffmpeg is None or ffprobe is None:
        raise ValueError('official delivery requires FFmpeg and ffprobe in the app runtime PATH')
    try:
        versions = []
        for name, executable in (('ffmpeg', ffmpeg), ('ffprobe', ffprobe)):
            result = subprocess.run([executable, '-version'], capture_output=True, timeout=20, check=True)
            if len(result.stdout) > 65536:
                raise ValueError('runtime version output too large')
            line = result.stdout.decode('utf-8').splitlines()[0]
            match = re.fullmatch(rf'{name} version ([^ ]+)(?: .*)?', line)
            if match is None:
                raise ValueError('unrecognized runtime version')
            versions.append(match.group(1))
        if versions[0] != versions[1]:
            raise ValueError('FFmpeg and ffprobe versions differ')
        return {'ffmpeg':ffmpeg, 'ffprobe':ffprobe, 'version':versions[0]}
    except (OSError, ValueError, IndexError, UnicodeError, subprocess.SubprocessError) as error:
        raise ValueError('official delivery FFmpeg and ffprobe runtime validation failed') from error


def inspect_completed_delivery(state, observation, receipt, *, verify_picture_pixels=False):
    """Check the exact output bytes and streams; this is not final acceptance."""
    from scripts.openmontage_audio import run_command
    from scripts.openmontage_preview import validate_delivery_streams
    if not isinstance(state, DeliveryJobState) or state.observe(observation)['status'] != 'complete_pending_file_inspection':
        raise ValueError('delivery inspection requires a verified completed job and idle renderer')
    if (not isinstance(receipt, dict) or receipt.get('timeline_fps') != state.fps
            or not isinstance(receipt.get('timeline_items'), list) or not receipt['timeline_items']
            or receipt['timeline_items'][0].get('start') != state.start_frame
            or receipt['timeline_items'][-1].get('end') != state.end_frame):
        raise ValueError('delivery receipt does not match the bound timeline range')
    directory_stat = state.output.parent.stat()
    if (state.output.parent.resolve(strict=True) != state.output.parent
            or {'device': directory_stat.st_dev, 'inode': directory_stat.st_ino} != state.directory_identity):
        raise ValueError('delivery directory identity changed')
    fd = os.open(state.output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1
                or before.st_size <= 0 or identity(state.output.stat()) != identity(before)):
            raise ValueError('delivery output is not a stable private regular file')
        result = run_command(['ffprobe', '-v', 'error', '-show_entries',
            'format=format_name:stream=codec_type,codec_name,width,height,avg_frame_rate,nb_frames,duration,start_time,sample_rate,channels'
            ',color_space,color_primaries,color_transfer,codec_tag_string:stream_tags=timecode',
            '-of', 'json', str(state.output)], timeout=30)
        if len(result.stdout) > 65536:
            raise ValueError('delivery probe output exceeds bound')
        raw = json.loads(result.stdout)
        if (not isinstance(raw, dict) or not isinstance(raw.get('format'), dict)
                or not isinstance(raw['format'].get('format_name'), str)
                or 'mp4' not in raw['format']['format_name'].split(',')
                or not isinstance(raw.get('streams'), list)):
            raise ValueError('delivery output is not an MP4 container')
        media = [stream for stream in raw['streams'] if stream.get('codec_type') in ('video', 'audio')]
        auxiliary = [stream for stream in raw['streams'] if stream.get('codec_type') not in ('video', 'audio')]
        if len(media) != 1 + int(state.with_audio) or len(auxiliary) > 1:
            raise ValueError('delivery output has unexpected media or data tracks')
        streams = validate_delivery_streams(raw, receipt,
            {'start_frame': state.start_frame, 'end_frame': state.end_frame}, state.with_audio)
        video, = [stream for stream in media if stream.get('codec_type') == 'video']
        if auxiliary:
            from fractions import Fraction
            from scripts.resolve_capture_backend import frame_timecode
            timecode_track, = auxiliary
            label = timecode_track.get('tags', {}).get('timecode')
            track_start = float(timecode_track.get('start_time', 'inf'))
            track_duration = float(timecode_track.get('duration', 'inf'))
            if (timecode_track.get('codec_type') != 'data' or timecode_track.get('codec_tag_string') != 'tmcd'
                    or timecode_track.get('nb_frames') != '1' or not isinstance(label, str)
                    or label != video.get('tags', {}).get('timecode')
                    or label != frame_timecode(state.start_frame, state.fps, drop=';' in label)
                    or Fraction(timecode_track.get('avg_frame_rate', '0')) != Fraction(video['avg_frame_rate'])
                    or not math.isfinite(track_start) or abs(track_start) > 0.00001
                    or not math.isfinite(track_duration) or abs(track_duration - streams['video_duration_seconds']) > 0.00001):
                raise ValueError('delivery timecode track does not match the native video frame clock')
            streams['timecode'] = label
        # Stream metadata alone cannot detect a corrupt or truncated picture.
        # Decode is technical verification, not a substitute for human review.
        run_command(['ffmpeg', '-v', 'error', '-xerror', '-i', str(state.output),
                     '-map', '0:v:0', '-map', '0:a?', '-f', 'null', '-'], timeout=300)
        pixel_proof = {}
        if verify_picture_pixels:
            from scripts.openmontage_dji_color import verify_task_sdr_delivery_pixels
            pixel_proof['sdr_output_pixels'] = verify_task_sdr_delivery_pixels(state, receipt, video)
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if identity(os.fstat(fd)) != identity(before) or identity(state.output.stat()) != identity(before):
            raise ValueError('delivery output changed during inspection')
    finally:
        os.close(fd)
    return {'status': 'technical_streams_verified_pending_visual_audio_review', 'job_id': state.job_id,
            'path': str(state.output), 'sha256': digest, 'size_bytes': before.st_size,
            'streams': streams, 'decode_status': 'passed', 'final_film': False, **pixel_proof}


class OfficialDeliveryWriteMixin:
    """Bind delivery writes to the existing backend's native authority journal.

    The concrete backend must implement _delivery_gate(snapshot), including its
    approved picture, soundtrack, source clock, grade and anchor checks. This
    mixin does not itself authorize a task or expose a public render route.
    """
    def _delivery_gate(self, snapshot):
        raise NotImplementedError('a concrete reviewed delivery gate is required')

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if (tool, action) not in {('render', 'delivery_create_job'), ('render', 'delivery_start_job')}:
            return super()._validate(tool, action, params, snapshot, parent_export=parent_export)
        attempt = getattr(self, 'delivery_attempt', None)
        state = attempt.state if isinstance(attempt, DeliveryAttemptJournal) else None
        expected_pending = 'create' if action == 'delivery_create_job' else 'start'
        from scripts.resolve_internal_instance import OFFICIAL_NATIVE_SESSION
        from scripts.resolve_task_backend import _read
        session = _read(self.workspace / 'work' / OFFICIAL_NATIVE_SESSION)
        if (parent_export or state is None or state.pending != expected_pending
                or self.unknown or self.lease is None or self.client is None or self.context != self.expected_context
                or snapshot.get('context') != self.expected_context or snapshot.get('rendering') is not False
                or state.timeline_id != self.expected_context.get('timeline_id')
                or state.job != self.job or state.digest != self.digest
                or session.get('job_id') != self.job.name or session.get('plan_sha256') != self.digest
                or session.get('journal_directory') != str(self.directory) or session.get('owner_pid') != os.getpid()
                or params != getattr(self, '_delivery_dispatched_intent', None)):
            raise ValueError('delivery write lacks its exact pending task and native context')
        self._delivery_gate(snapshot)
        # Recheck after the expensive proof gate, at the final host/native boundary.
        state.check_output_directory();state.check_retained_output()

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        if (tool, action) not in {('render', 'delivery_create_job'), ('render', 'delivery_start_job')}:
            return super()._verify(tool, action, params, value, before, after, parent_export=parent_export)
        self._delivery_gate(before)
        if (parent_export or after.get('context') != self.expected_context
                or type(after.get('rendering')) is not bool
                or not delivery_snapshot_matches(after,before,allow_rendering=True)
                or action == 'delivery_create_job' and not _create_view_matches(after, before, params.get('restore_timecode'))):
            raise ValueError('delivery write changed the bound native snapshot')
        if action == 'delivery_create_job':
            self.delivery_attempt.accept_created(value)
        else:
            self.delivery_attempt.accept_started(value)
        return None

    async def _delivery_write(self, action):
        if action not in {'delivery_create_job', 'delivery_start_job'}:
            raise ValueError('unsupported delivery write')
        if getattr(self, '_delivery_dispatched_intent', None) is not None:
            raise ValueError('delivery write is already pending')
        attempt = self.delivery_attempt
        intent = attempt.dispatch_create() if action == 'delivery_create_job' else attempt.dispatch_start()
        self._delivery_dispatched_intent = intent
        try:
            from scripts.resolve_production_backend import OfficialProductionBackend
            return await OfficialProductionBackend._write(self, 'render', action, intent)
        except BaseException:
            self.unknown = True
            if attempt.state.pending in {'create', 'start'}:
                attempt.state.mark_unknown()
            else:
                attempt.state.phase = 'unknown'
            raise
        finally:
            self._delivery_dispatched_intent = None


def bind_recovered_music_delivery(workspace, plan_path, digest):
    """Revalidate published picture and music evidence before a later live gate.

    This is a historical evidence binding only: a fresh live grade, source
    clock, track and snapshot are still required under the native host lease.
    """
    from scripts.openmontage_preview import checked_picture, load_job
    from scripts.resolve_backend import canonical
    from scripts.resolve_music_publication import validated_music_publication
    from scripts.resolve_production_backend import MAX_EVENT, _sha
    from scripts.resolve_task_backend import _read
    workspace = Path(workspace)
    job, plan, receipt = load_job(workspace, plan_path, digest)
    if job.resolve(strict=True) != job or Path(plan_path) != job / 'assembly-plan.json':
        raise ValueError('delivery plan must be the canonical current task plan')
    from scripts.resolve_delivery_restart import select_delivery_attempt
    selection = select_delivery_attempt(job, digest)
    if os.path.lexists(job / 'final-current.json') or os.path.lexists(selection['attempt_path']):
        raise ValueError('an existing delivery attempt requires inspection, not a new render')
    picture = checked_picture(job, receipt)
    if not isinstance(picture, dict):
        raise ValueError('delivery requires a verified current picture review')
    picture_pointer = _read(job / 'picture-check-current.json')
    picture_path = Path(picture_pointer.get('receipt_path', ''))
    if (picture_pointer.get('plan_sha256') != digest or picture_path.parent != job
            or picture_path.resolve(strict=True) != picture_path or _read(picture_path, MAX_EVENT) != picture):
        raise ValueError('delivery picture pointer is not the verified current review')
    candidate_path = job / 'music-apply-attempt.json'
    candidate = _read(candidate_path, MAX_EVENT)
    if (candidate.get('status') != 'soundtrack_applied_pending_listening_render'
            or candidate.get('working_timeline_id') != receipt['working_timeline']['id']):
        raise ValueError('delivery requires the exact published soundtrack on the working timeline')
    publication = validated_music_publication(workspace, job, digest, candidate)
    snapshot = publication['final_snapshot']
    if (not isinstance(snapshot, dict) or snapshot.get('context') != {
            'project_id': receipt['project']['id'], 'timeline_id': receipt['working_timeline']['id']}
            or snapshot.get('rendering') is not False or publication['candidate'] != candidate):
        raise ValueError('published soundtrack snapshot differs from delivery target')
    paths = (Path(plan_path), job / 'resolve-receipt.json', job / 'picture-check-current.json',
             picture_path, candidate_path)
    anchors = {**publication['anchors'], **selection['anchors'], **{str(path): _sha(path) for path in paths}}
    if (_read(candidate_path, MAX_EVENT) != candidate or _read(picture_path, MAX_EVENT) != picture
            or any(_sha(Path(path)) != sha for path, sha in anchors.items())):
        raise ValueError('delivery evidence changed while binding')
    return {'format': 'montage-recovered-delivery-binding-1', 'job_id': job.name,
            'plan_sha256': digest, 'timeline_id': receipt['working_timeline']['id'],
            'snapshot_sha256': hashlib.sha256(canonical(snapshot)).hexdigest(),
            'picture_sha256': hashlib.sha256(canonical(picture)).hexdigest(),
            'music_ledger': publication['ledger'], 'anchors': anchors, 'attempt_selection': selection,
            'music_publication': {k: v for k, v in publication.items() if k != 'anchors'}, 'fresh_live_proof': False,
            'audio_review': 'audio_not_reviewed', 'final_film': False}
