"""Private recovered-music delivery attachment; public render is not enabled."""
from __future__ import annotations

import hashlib
import asyncio
import copy
import math
import os
import re
from pathlib import Path
import stat
import sys
import time
import uuid

from scripts.resolve_delivery_restart import selected_delivery_directory, select_delivery_attempt, _reuse_selection_from_plan, _delivery_selection_scope
from scripts.resolve_backend import canonical
from scripts.resolve_delivery_backend import (OfficialDeliveryWriteMixin, bind_recovered_music_delivery,
    delivery_snapshot_matches, _state_attempt, DeliveryJobState, DeliveryAttemptJournal, inspect_completed_delivery, recover_delivery_for_read_only,
    validate_delivery_completion_ledger, validate_delivery_native_chain, independently_inspect_delivery_output)
from scripts.resolve_production_backend import MAX_EVENT, _event, _sha, OfficialProductionBackend
from scripts.resolve_production_actions import delivery_restore_timecode
from scripts.resolve_recovered_timeline_backend import RecoveredSourceClockBackend
from scripts.resolve_task_backend import _read, OFFICIAL


def _owned_delivery_read(function):
    """Keep borrowed native identity on its exact owning thread and task."""
    from functools import wraps
    @wraps(function)
    def checked(workspace,plan_path,digest,*args,**kwargs):
        token=kwargs.get('_lease')
        def check():
            if token is not None:
                from scripts.resolve_color_lineage import validate_color_read_lease
                state=validate_color_read_lease(token,Path(workspace),Path(plan_path).parent.name,digest)
                if state.purpose!='deliver_recovered_music':
                    raise ValueError('delivery evidence requires its exact delivery purpose')
        check()
        result=function(workspace,plan_path,digest,*args,**kwargs)
        check()
        return result
    return checked


class RecoveredMusicDeliveryBackend(OfficialDeliveryWriteMixin, RecoveredSourceClockBackend):
    """Attach to the closed music result without treating old proof as live."""
    def __init__(self, workspace, plan_path, digest):
        delivery = bind_recovered_music_delivery(workspace, plan_path, digest)
        super().__init__(workspace, plan_path, digest)
        self.purpose = 'deliver_recovered_music'
        self.directory = self.job / ('native-official-recovered-delivery-' + uuid.uuid4().hex)
        candidate = _read(self.job / 'music-apply-attempt.json', MAX_EVENT)
        publication = delivery['music_publication']
        snapshot = publication['final_snapshot']
        if (delivery['job_id'] != self.job.name or delivery['timeline_id'] != self.work_id
                or not isinstance(snapshot, dict)
                or hashlib.sha256(canonical(snapshot)).hexdigest() != delivery['snapshot_sha256']
                or snapshot.get('context') != self.expected_context
                or any(_sha(Path(path)) != sha for path, sha in delivery['anchors'].items())):
            raise ValueError('delivery music snapshot differs from the verified task')
        self.delivery_binding = delivery
        self.delivery_snapshot = snapshot
        inputs = publication['input_binding']
        published_readback = Path(publication['readback_path'])
        if _sha(published_readback) != publication['readback_sha256']:
            raise ValueError('published soundtrack native readback changed')
        self.delivery_audio = {'path':inputs['soundtrack_path'], 'sha256':inputs['soundtrack_sha256'],
            'media_id':candidate['media_pool_item_id'], 'item_id':candidate['timeline_item']['id'],
            'track_index':candidate['track_index'],
            'published_readback':str(published_readback), 'published_readback_sha256':publication['readback_sha256'],
            'published_track_value':publication['track_value'], 'published_source_time_value':publication['source_time_value']}
        self.delivery_track_proof = None
        self.delivery_track_proof_sha256 = None
        self.delivery_attempt = None
        self.delivery_status_count = 0
        self.delivery_terminal = False
        self.delivery_completion = None
        self.delivery_technical = None
        self.delivery_prepared = None
        self.delivery_validated = None
        self.delivery_publication_ready = None
        self.delivery_candidate = None
        self.delivery_retirement_ready = None
        self.delivery_post_grade_intent = None
        self.delivery_post_grade_proof = None

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if ((tool, action) == ('project_manager', 'export_recovery_project')
                and self.delivery_post_grade_intent is not None):
            self._delivery_gate(snapshot)
            target = self.directory / 'AfterDeliveryGradeReadback.drp'
            if (parent_export or self.delivery_technical is None or self.delivery_post_grade_proof is not None
                    or params != self.delivery_post_grade_intent
                    or params != {'name':self.receipt['project']['name'], 'path':str(target),
                                  'expected_project_id':self.owned_project_id}
                    or target.resolve() != target or target.exists() or target.is_symlink()):
                raise ValueError('post-delivery grade export is not the one bound fresh target')
            return
        return super()._validate(tool, action, params, snapshot, parent_export=parent_export)

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        if ((tool, action) == ('project_manager', 'export_recovery_project')
                and self.delivery_post_grade_intent is not None):
            self._delivery_gate(before)
            if parent_export or params != self.delivery_post_grade_intent:
                raise ValueError('post-delivery grade readback target differs')
            artifact, proof = self._verify_grade_export(tool, action, params, value, before, after,
                                                        proof_name='after-delivery-grade-proof.json')
            self.delivery_post_grade_proof = proof
            return artifact
        return super()._verify(tool, action, params, value, before, after, parent_export=parent_export)

    def _assert_live(self, snapshot):
        baseline = getattr(self, 'delivery_snapshot', None)
        if baseline is None:
            return super()._assert_live(snapshot)
        if (snapshot.get('context') != self.expected_context or snapshot.get('rendering') is not False
                or not isinstance(snapshot.get('view'), dict)
                or {k:v for k,v in snapshot.items() if k != 'view'} !=
                   {k:v for k,v in baseline.items() if k != 'view'}):
            raise ValueError('live recovered delivery differs from the published music snapshot')

    def _delivery_gate(self, snapshot):
        self._check_anchors(); self._check_fresh_grade(); self._assert_live(snapshot); self._check_delivery_audio()
        if (not delivery_snapshot_matches(snapshot,self.metadata) or not self.verified_clock_receipt
                or not isinstance(self.delivery_track_proof, dict)):
            raise ValueError('delivery requires fresh source clock and soundtrack track proof in this session')
        clock = self.verified_clock_receipt
        path = Path(clock['path'])
        if path.parent != self.directory or _sha(path) != clock['sha256']:
            raise ValueError('delivery source-clock receipt changed')
        proof = _read(path, MAX_EVENT)
        clock_data = proof.get('clock')
        if (proof.get('format') != 'montage-recovered-source-clock-1'
                or proof.get('job_id') != self.job.name or proof.get('plan_sha256') != self.digest
                or proof.get('timeline_id') != self.work_id
                or proof.get('grade_checkpoint_sha256') != self.grade_proof['checkpoint_sha256']
                or proof.get('picture_approved') is not False or not isinstance(clock_data, dict)
                or not isinstance(proof.get('ranges'), list) or len(proof['ranges']) != len(self.receipt['shots'])
                or [row.get('timeline_item_id') for row in proof['ranges']] != [row['id'] for row in self.receipt['timeline_items']]):
            raise ValueError('delivery source-clock proof differs from current task and grade')
        xml = Path(clock_data.get('xml_path', ''))
        if (not xml.is_absolute() or not xml.is_relative_to(self.job / 'live-source-clock-evidence')
                or xml.resolve(strict=True) != xml or _sha(xml) != clock_data.get('xml_sha256')):
            raise ValueError('delivery source-clock XML changed or escaped the task')
        matches = []
        for operation_path in self.directory.glob('operation-*.verified.json'):
            operation = _read(operation_path, MAX_EVENT)
            if (operation.get('tool'), operation.get('action')) == ('timeline', 'export') and operation.get('artifact', {}).get('path') == str(xml):
                matches.append(operation)
        if (len(matches) != 1 or matches[0].get('status') != 'verified'
                or matches[0]['artifact'].get('sha256') != clock_data['xml_sha256']):
            raise ValueError('delivery source-clock XML is not the verified native export')
        if any(_sha(Path(path)) != sha for path, sha in self.delivery_binding['anchors'].items()):
            raise ValueError('delivery picture or music evidence changed')
        track = self.delivery_track_proof
        if (track.get('snapshot_sha256') != hashlib.sha256(canonical(self.metadata)).hexdigest()
                or track.get('context') != self.expected_context
                or _read(self.directory / 'delivery-track-readback.json', MAX_EVENT) != track
                or _sha(self.directory / 'delivery-track-readback.json') != self.delivery_track_proof_sha256
                or _sha(Path(track['published_readback_path'])) != track.get('published_readback_sha256')):
            raise ValueError('fresh soundtrack track proof changed')

    def _check_delivery_audio(self):
        """Bind the one published local soundtrack to this live snapshot."""
        audio = self.delivery_audio; path = Path(audio['path'])
        if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file()
                or path.is_symlink() or not stat.S_ISREG(path.stat().st_mode) or path.stat().st_uid != os.getuid()
                or path.stat().st_nlink != 1 or _sha(path) != audio['sha256']):
            raise ValueError('delivery soundtrack bytes or identity changed')
        if _sha(Path(audio['published_readback'])) != audio['published_readback_sha256']:
            raise ValueError('delivery soundtrack published readback changed')
        inventory = self.metadata['inventory']['clips']
        rows = [row for row in inventory if row.get('id') == audio['media_id'] and row.get('file_path') == str(path)]
        tracks = self.metadata['structure']['tracks']['audio']['tracks']
        if (len(rows) != 1 or sum(row.get('id') == audio['media_id'] for row in inventory) != 1
                or sum(row.get('file_path') == str(path) for row in inventory) != 1
                or str(path) in self.media or type(audio['track_index']) is not int
                or not 1 <= audio['track_index'] <= len(tracks)):
            raise ValueError('delivery soundtrack native media binding changed')
        track = tracks[audio['track_index'] - 1]; items = track.get('items')
        if (track.get('track_index') != audio['track_index'] or not isinstance(items, list) or len(items) != 1
                or items[0].get('timeline_item_id') != audio['item_id']
                or items[0].get('media_pool_item_id') != audio['media_id']
                or items[0].get('file_path') != str(path)):
            raise ValueError('delivery soundtrack track binding changed')
        try: fps = float(rows[0]['fps'])
        except (KeyError, TypeError, ValueError): raise ValueError('delivery soundtrack frame rate unavailable') from None
        if type(rows[0]['fps']) is bool or not math.isfinite(fps) or fps <= 0:
            raise ValueError('delivery soundtrack frame rate invalid')
        return copy.deepcopy(rows[0])

    def _source_clock_inputs(self):
        audio_row = self._check_delivery_audio()
        audio = self.delivery_audio
        structure = copy.deepcopy(self.metadata['structure'])
        for track in structure['tracks']['audio']['tracks']:
            for item in track['items']:
                if item.get('timeline_item_id') != audio['item_id']:
                    raise ValueError('delivery clock contains an unbound audio item')
                item['file_exists'] = True
        media = {**self.media, audio['path']:audio_row}
        async def clock_call(tool, action, params=None):
            key = tool, action
            if key in {('timeline_item','get_unique_id'), ('timeline_item','get_source_start_time'),
                       ('timeline_item','get_source_end_time')} and params and params.get('track_type') == 'audio':
                locator = {'track_type':'audio', 'track_index':audio['track_index'], 'item_index':0}
                if params != locator:
                    raise ValueError('delivery clock audio locator is outside the verified soundtrack')
                if action == 'get_unique_id':
                    return {'id':audio['item_id']}
                before = await self._snapshot(); self._assert_live(before)
                if before != self.metadata:
                    raise ValueError('delivery audio changed before source-time read')
                args = {'track_index':audio['track_index'], 'clip_id':audio['media_id'], 'timeline_item_id':audio['item_id']}
                value, context, _ = await self._script('timeline_item','music_get_source_times',args)
                self._check_delivery_audio()
                published = audio['published_source_time_value']
                if context != self.expected_context or value != published or await self._snapshot() != before:
                    raise ValueError('delivery source-time read differs from the published soundtrack')
                return {'time':value['source_start_seconds' if action == 'get_source_start_time' else 'source_end_seconds']}
            return await self(tool, action, params)
        return structure, media, clock_call

    async def verify_source_clock(self):
        self._check_delivery_audio()
        result = await super().verify_source_clock()
        self._check_delivery_audio()
        return result

    async def verify_delivery_track(self):
        """Re-read the published track and source times under this live lease."""
        self._check_fresh_grade(); self._check_delivery_audio()
        if self.verified_clock_receipt is None or self.delivery_track_proof is not None:
            raise ValueError('delivery track read requires one fresh source-clock proof')
        before = await self._snapshot()
        self._assert_live(before)
        candidate = _read(self.job / 'music-apply-attempt.json', MAX_EVENT)
        readback_path = Path(self.delivery_audio['published_readback'])
        digest = self.delivery_audio['published_readback_sha256']
        track_params = {'index': candidate['track_index']}
        source_params = {'track_index': candidate['track_index'], 'clip_id': candidate['media_pool_item_id'],
                         'timeline_item_id': candidate['timeline_item']['id']}
        track, track_context, track_template = await self._script('timeline', 'music_track_state', track_params)
        source, source_context, source_template = await self._script('timeline_item', 'music_get_source_times', source_params)
        after = await self._snapshot()
        if (before != after or before != self.metadata or track_context != self.expected_context
                or source_context != self.expected_context or track != self.delivery_audio['published_track_value']
                or source != self.delivery_audio['published_source_time_value'] or _sha(readback_path) != digest):
            raise ValueError('current soundtrack track or source timing differs from published evidence')
        self._check_fresh_grade(); self._check_anchors(); self._check_delivery_audio()
        proof = {'format':'montage-delivery-track-readback-1', 'job_id':self.job.name, 'plan_sha256':self.digest,
            'context': self.expected_context,
            'snapshot_sha256': hashlib.sha256(canonical(before)).hexdigest(),
            'published_readback_path': str(readback_path), 'published_readback_sha256': digest,
            'track_params':track_params, 'source_params':source_params,
            'track_template_sha256':track_template, 'source_template_sha256':source_template,
            'track': track, 'source_time': source, 'audio_review':'audio_not_reviewed'}
        try:
            path = self.directory / 'delivery-track-readback.json'
            _event(path, proof)
            self.delivery_track_proof_sha256 = _sha(path)
            self.delivery_track_proof = proof
        except BaseException:
            self.unknown = True
            raise
        return {'status': 'fresh_delivery_track_verified', 'audio_review': 'audio_not_reviewed', 'final_film': False}

    def begin_delivery(self):
        """Claim one output only after the complete same-session evidence gate."""
        with _delivery_selection_scope(self.job,self.digest):
            if self.delivery_attempt is not None or self.metadata is None:
                raise ValueError('delivery attempt already exists or live metadata is unavailable')
            self._delivery_gate(self.metadata)
            structure = self.metadata['structure']
            selection = select_delivery_attempt(self.job, self.digest)
            if selection != self.delivery_binding['attempt_selection']:
                raise ValueError('delivery attempt selection changed after binding')
            if selection['mode'] in {'restart','restart_after_no_start'}:
                output_dir = Path(selection['output_path']).parent
                if list(output_dir.iterdir()):
                    raise ValueError('restart output directory must remain empty before create')
            else:
                output_dir = self.job / ('final-' + uuid.uuid4().hex)
                output_dir.mkdir(mode=0o700)
            state = DeliveryJobState(self.job, self.digest, output_dir / 'Film.mp4',
                timeline_id=self.work_id, timeline_name=structure['name'], start_frame=structure['start_frame'],
                end_frame=structure['end_frame'], fps=self.receipt['timeline_fps'], with_audio=True,
                restore_timecode=delivery_restore_timecode(self.metadata))
            self.delivery_attempt = DeliveryAttemptJournal(state)
            return {'status': 'delivery_attempt_claimed', 'automatic_retry_allowed': False, 'final_film': False}

    async def create_delivery_job(self):
        if self.delivery_attempt is None:
            raise ValueError('delivery attempt was not claimed')
        return await self._delivery_write('delivery_create_job')

    async def start_delivery_job(self):
        if self.delivery_attempt is None:
            raise ValueError('delivery attempt was not claimed')
        if not self.delivery_attempt.state.format_verified:
            raise ValueError('native MP4 job codec readback mapping requires verification before start')
        return await self._delivery_write('delivery_start_job')

    async def poll_delivery_job(self):
        if (self.delivery_attempt is None or self.unknown or self.delivery_status_count >= 10000
                or getattr(self, 'delivery_terminal', False)):
            raise ValueError('delivery status requires the active bounded attempt')
        state = self.delivery_attempt.state
        intent = state.status_intent()
        value, context, template_sha = await self._script('render', 'delivery_job_status', intent)
        if context != self.expected_context:
            raise ValueError('delivery status native context changed')
        result = state.observe(value)
        completion_snapshot = None
        if result['status'] == 'complete_pending_file_inspection':
            snapshot = await self._snapshot()
            self._delivery_gate(snapshot)
            completion_snapshot = snapshot
        self.delivery_status_count += 1
        try:
            _event(self.delivery_attempt.directory / ('status-%05d.json' % self.delivery_status_count),
                   {'intent': intent, 'value': value, 'result': result, 'template_sha256': template_sha,
                    'actual_context':context, 'completion_snapshot':completion_snapshot,
                    'completion_snapshot_sha256':hashlib.sha256(canonical(completion_snapshot)).hexdigest()
                        if completion_snapshot is not None else None})
        except BaseException:
            self.unknown = True
            raise
        if result['status'] == 'complete_pending_file_inspection':
            self.delivery_completion = value
        if result['status'] in {'complete_pending_file_inspection', 'failed_requires_inspection'}:
            self.delivery_terminal = True
        return result

    async def inspect_delivery_file(self):
        if self.delivery_attempt is None or self.delivery_completion is None or self.delivery_technical is not None:
            raise ValueError('delivery file inspection needs one completed current job')
        result = await asyncio.to_thread(inspect_completed_delivery, self.delivery_attempt.state,
                                         self.delivery_completion, self.receipt, verify_picture_pixels=True)
        _event(self.delivery_attempt.directory / 'technical-inspection.json', result)
        self.delivery_technical = result
        return result

    async def verify_post_delivery_grade(self):
        """Recheck retained grade bodies and parent through a new full DRP."""
        if (self.delivery_technical is None or self.delivery_post_grade_intent is not None
                or self.delivery_post_grade_proof is not None or self.unknown):
            raise ValueError('post-delivery grade check requires one inspected current render')
        snapshot = await self._snapshot(); self._delivery_gate(snapshot)
        self.delivery_post_grade_intent = {'name':self.receipt['project']['name'],
            'path':str(self.directory / 'AfterDeliveryGradeReadback.drp'),
            'expected_project_id':self.owned_project_id}
        await OfficialProductionBackend._write(self, 'project_manager', 'export_recovery_project',
                                               self.delivery_post_grade_intent)
        if self.delivery_post_grade_proof is None:
            raise ValueError('post-delivery grade proof was not verified')
        self._delivery_gate(await self._snapshot())
        return {'status':'post_delivery_grade_and_parent_verified', 'final_film':False,
                'audio_review':'audio_not_reviewed'}

    async def prepare_delivery_evidence(self):
        """Close evidence locally; final acceptance and session retirement remain separate."""
        if (self.delivery_attempt is None or self.delivery_technical is None or self.delivery_prepared is not None
                or self.delivery_post_grade_proof is None
                or self.unknown):
            raise ValueError('delivery evidence requires one inspected current attempt')
        snapshot = await self._snapshot(); self._delivery_gate(snapshot)
        state = self.delivery_attempt.state
        recovered = recover_delivery_for_read_only(state.job, state.digest, state.output,
            timeline_id=state.timeline_id, timeline_name=state.timeline_name, start_frame=state.start_frame,
            end_frame=state.end_frame, fps=state.fps, with_audio=state.with_audio)
        ledger = await asyncio.to_thread(validate_delivery_completion_ledger, recovered, self.directory, self.expected_context)
        independent_output = await asyncio.to_thread(independently_inspect_delivery_output, recovered, self.directory,
                                                     self.expected_context, self.receipt)
        independent_grade = verify_delivery_grade_evidence(self.workspace,
                                                    str(self.plan_path), self.digest, recovered, self.directory, _lease=self._native_lease)
        independent_clock = verify_delivery_source_clock_evidence(self.workspace,
            str(self.plan_path), self.digest, recovered, self.directory, self.verified_clock_receipt, _lease=self._native_lease)
        chain = independent_grade['native_chain']
        if (ledger['output_sha256'] != self.delivery_technical['sha256']
                or independent_output['output_sha256'] != ledger['output_sha256']
                or ledger['job_id'] != state.job_id
                or ledger['completion_snapshot_sha256'] != hashlib.sha256(canonical(snapshot)).hexdigest()
                or await self._snapshot() != snapshot):
            raise ValueError('delivery output or live state changed while preparing evidence')
        self._delivery_gate(snapshot)
        proof_path = self.directory / 'after-delivery-grade-proof.json'
        operation = _read(self.directory / f'operation-{self.sequence:04d}.verified.json', MAX_EVENT)
        authority = _read(self.directory / f'operation-{self.sequence:04d}.authority.json', MAX_EVENT)
        artifact = operation.get('artifact', {})
        if (operation.get('action') != 'export_recovery_project' or operation.get('status') != 'verified'
                or operation.get('tool') != 'project_manager' or operation.get('expected_context') != self.expected_context
                or operation.get('preflight') != snapshot or operation.get('readback') != snapshot
                or authority.get('format') != 'montage-active-native-write-1' or authority.get('backend') != OFFICIAL
                or authority.get('operation_id') != f'operation-{self.sequence:04d}'
                or authority.get('job_id') != self.job.name or authority.get('plan_sha256') != self.digest
                or authority.get('journal_directory') != str(self.directory)
                or authority.get('expected_context') != self.expected_context
                or artifact.get('path') != self.delivery_post_grade_intent['path']
                or _sha(Path(artifact['path'])) != artifact.get('sha256')
                or _sha(proof_path) != artifact.get('grade_proof_sha256')
                or _read(proof_path, MAX_EVENT) != self.delivery_post_grade_proof
                or self.delivery_post_grade_proof.get('all_grade_bodies_match') is not True):
            raise ValueError('post-delivery grade and parent evidence changed')
        record = {'format':'montage-recovered-delivery-evidence-1', 'job_id':self.job.name,
            'plan_sha256':self.digest, 'context':self.expected_context,
            'snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest(),
            'delivery_ledger':ledger, 'native_chain':chain, 'independent_grade':independent_grade,
            'independent_output':independent_output, 'independent_source_clock':independent_clock,
            'post_delivery_grade_artifact':artifact,
            'input_binding':copy.deepcopy(self.delivery_binding),
            'source_clock_receipt':copy.deepcopy(self.verified_clock_receipt),
            'track_readback':{'path':str(self.directory / 'delivery-track-readback.json'),
                              'sha256':self.delivery_track_proof_sha256},
            'audio_review':'audio_not_reviewed', 'final_film':False,
            'native_authority_retirement_ready':False}
        _event(self.delivery_attempt.directory / 'evidence-prepared.json', record)
        self.delivery_prepared = record
        return copy.deepcopy(record)

    async def validate_delivery_preparation(self):
        """Recheck prepared evidence against the still-owned native session."""
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        if (self.delivery_attempt is None or self.delivery_prepared is None or self.delivery_validated is not None
                or self.lease is None or self.client is None or self.unknown or self.context != self.expected_context):
            raise ValueError('delivery validation requires its active exclusive session')
        session_path = self.workspace / 'work' / OFFICIAL_NATIVE_SESSION
        active_path = self.workspace / 'work' / ACTIVE_NATIVE_WRITE
        session = _read(session_path, MAX_EVENT); session_sha = _sha(session_path)
        if (os.path.lexists(active_path) or session.get('format') != 'montage-official-native-session-1'
                or session.get('job_id') != self.job.name or session.get('plan_sha256') != self.digest
                or session.get('journal_directory') != str(self.directory) or session.get('owner_pid') != os.getpid()):
            raise ValueError('delivery native authority is unresolved or belongs to another session')
        prepared_path = self.delivery_attempt.directory / 'evidence-prepared.json'
        saved = _read(prepared_path, MAX_EVENT); prepared_sha = _sha(prepared_path)
        snapshot = await self._snapshot(); self._delivery_gate(snapshot)
        if (saved != self.delivery_prepared or saved.get('job_id') != self.job.name
                or saved.get('plan_sha256') != self.digest or saved.get('context') != self.expected_context
                or saved.get('snapshot_sha256') != hashlib.sha256(canonical(snapshot)).hexdigest()
                or saved.get('input_binding') != self.delivery_binding
                or saved.get('source_clock_receipt') != self.verified_clock_receipt
                or saved.get('track_readback') != {'path':str(self.directory/'delivery-track-readback.json'),
                                                    'sha256':self.delivery_track_proof_sha256}
                or saved.get('audio_review') != 'audio_not_reviewed' or saved.get('final_film') is not False
                or saved.get('native_authority_retirement_ready') is not False):
            raise ValueError('prepared delivery evidence differs from the active task')
        state = self.delivery_attempt.state
        recovered = recover_delivery_for_read_only(state.job, state.digest, state.output,
            timeline_id=state.timeline_id, timeline_name=state.timeline_name, start_frame=state.start_frame,
            end_frame=state.end_frame, fps=state.fps, with_audio=state.with_audio)
        ledger = await asyncio.to_thread(validate_delivery_completion_ledger, recovered, self.directory, self.expected_context)
        grade = verify_delivery_grade_evidence(self.workspace, str(self.plan_path),
                                        self.digest, recovered, self.directory, _lease=self._native_lease)
        clock = verify_delivery_source_clock_evidence(self.workspace, str(self.plan_path),
                                        self.digest, recovered, self.directory, self.verified_clock_receipt, _lease=self._native_lease)
        output = await asyncio.to_thread(independently_inspect_delivery_output, recovered, self.directory,
                                         self.expected_context, self.receipt)
        if (ledger != saved.get('delivery_ledger') or grade != saved.get('independent_grade')
                or grade.get('native_chain') != saved.get('native_chain') or clock != saved.get('independent_source_clock')
                or output != saved.get('independent_output') or _sha(prepared_path) != prepared_sha
                or _sha(session_path) != session_sha or os.path.lexists(active_path)
                or await self._snapshot() != snapshot):
            raise ValueError('delivery evidence or native authority changed during independent validation')
        self._delivery_gate(snapshot)
        result = {'format':'montage-recovered-delivery-validation-1', 'job_id':self.job.name,
            'plan_sha256':self.digest, 'native_journal':str(self.directory), 'session_sha256':session_sha,
            'prepared_path':str(prepared_path), 'prepared_sha256':prepared_sha,
            'status':'independently_validated_pending_publication', 'audio_review':'audio_not_reviewed',
            'final_film':False, 'native_authority_retirement_ready':False}
        _event(self.delivery_attempt.directory/'evidence-validated.json', result)
        self.delivery_validated = result
        return copy.deepcopy(result)

    async def verify_delivery_for_publication(self):
        """Independently recheck retained evidence under the same live lease."""
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        if (self.delivery_attempt is None or self.delivery_validated is None or self.delivery_publication_ready is not None
                or self.lease is None or self.client is None or self.unknown or self.context != self.expected_context):
            raise ValueError('delivery publication verification requires its current live session')
        validation_path = self.delivery_attempt.directory/'evidence-validated.json'
        session_path = self.workspace/'work'/OFFICIAL_NATIVE_SESSION
        active_path = self.workspace/'work'/ACTIVE_NATIVE_WRITE
        validation = _read(validation_path, MAX_EVENT); session = _read(session_path, MAX_EVENT)
        validation_sha = _sha(validation_path); session_sha = _sha(session_path)
        if (validation != self.delivery_validated or validation.get('session_sha256') != session_sha
                or session.get('job_id') != self.job.name or session.get('plan_sha256') != self.digest
                or session.get('journal_directory') != str(self.directory) or session.get('owner_pid') != os.getpid()
                or os.path.lexists(active_path)):
            raise ValueError('delivery session or validated evidence changed before publication')
        before = await self._snapshot(); self._delivery_gate(before)
        result = verify_retained_delivery_preparation(self.workspace,
                                         str(self.plan_path), self.digest, self.directory, _lease=self._native_lease)
        after = await self._snapshot(); self._delivery_gate(after)
        if (before != after or result.get('status') != 'retained_delivery_independently_verified'
                or result.get('session_state') != 'active'
                or result.get('job_id') != self.delivery_attempt.state.job_id
                or result.get('output_sha256') != self.delivery_technical['sha256']
                or result.get('session_sha256') != session_sha or result.get('final_film') is not False
                or result.get('native_authority_retirement_ready') is not False
                or _sha(validation_path) != validation_sha or _sha(session_path) != session_sha
                or os.path.lexists(active_path)):
            raise ValueError('delivery state or evidence changed during publication verification')
        ready = {'format':'montage-delivery-publication-ready-1', 'job_id':self.job.name,
            'plan_sha256':self.digest, 'native_journal':str(self.directory),
            'validation_sha256':validation_sha, 'session_sha256':session_sha,
            'snapshot_sha256':hashlib.sha256(canonical(after)).hexdigest(), 'independent_result':result,
            'status':'verified_pending_publication', 'audio_review':'audio_not_reviewed',
            'native_authority_retirement_ready':False, 'final_film':False}
        _event(self.delivery_attempt.directory/'publication-ready.json', ready)
        self.delivery_publication_ready = ready
        return copy.deepcopy(ready)

    async def prepare_delivery_receipt(self):
        """Prepare one task-local candidate; this does not publish or retire a session."""
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        if (self.delivery_attempt is None or self.delivery_publication_ready is None
                or self.delivery_candidate is not None or self.lease is None or self.client is None or self.unknown):
            raise ValueError('delivery receipt requires one verified current publication basis')
        attempt = self.delivery_attempt.directory; state = self.delivery_attempt.state
        ready_path = attempt/'publication-ready.json'; validation_path = attempt/'evidence-validated.json'
        prepared_path = attempt/'evidence-prepared.json'; session_path = self.workspace/'work'/OFFICIAL_NATIVE_SESSION
        ready = _read(ready_path, MAX_EVENT); session = _read(session_path, MAX_EVENT)
        before = await self._snapshot(); self._delivery_gate(before)
        output = state.output; info = output.lstat(); receipt_path = output.parent/'operation.json'
        if (ready != self.delivery_publication_ready or ready.get('status') != 'verified_pending_publication'
                or ready.get('final_film') is not False or ready.get('native_authority_retirement_ready') is not False
                or ready.get('validation_sha256') != _sha(validation_path) or ready.get('session_sha256') != _sha(session_path)
                or session.get('job_id') != self.job.name or session.get('plan_sha256') != self.digest
                or session.get('journal_directory') != str(self.directory) or session.get('owner_pid') != os.getpid()
                or os.path.lexists(self.workspace/'work'/ACTIVE_NATIVE_WRITE) or os.path.lexists(receipt_path)
                or os.path.lexists(self.job/'final-current.json') or os.path.lexists(self.job/'final-review-current.json')
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size <= 0
                or output.resolve(strict=True) != output or _sha(output) != self.delivery_technical['sha256']
                or ready.get('snapshot_sha256') != hashlib.sha256(canonical(before)).hexdigest()):
            raise ValueError('delivery candidate target, evidence or native authority changed')
        candidate = {'job_id':self.job.name, 'plan_sha256':self.digest, 'receipt_path':str(receipt_path),
            'status':'rendered_pending_review', 'audio_mode':'prepared_music', 'audio_review':'audio_not_reviewed',
            'output_path':str(output), 'output_size':info.st_size, 'output_mtime_ns':info.st_mtime_ns,
            'final_film':False, 'official_delivery':{'format':'montage-recovered-delivery-publication-1',
                'native_journal':str(self.directory), 'attempt_directory':str(attempt), 'output_sha256':_sha(output),
                'prepared_sha256':_sha(prepared_path), 'validation_sha256':_sha(validation_path),
                'readiness_sha256':_sha(ready_path)}}
        latest = output.lstat()
        if (await self._snapshot() != before or (latest.st_dev,latest.st_ino,latest.st_size,latest.st_mtime_ns,latest.st_ctime_ns) !=
                (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
                or _sha(output) != candidate['official_delivery']['output_sha256']):
            raise ValueError('delivery timeline or output changed while preparing its candidate')
        self._delivery_gate(before)
        _event(attempt/'publication-candidate.json', candidate)
        self.delivery_candidate = candidate
        return copy.deepcopy(candidate)

    async def validate_delivery_retirement(self):
        """Authorize only this successful session to retire, without publishing."""
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        if (self.delivery_candidate is None or self.delivery_retirement_ready is not None or self.unknown
                or self.lease is None or self.client is None or self.context != self.expected_context):
            raise ValueError('delivery retirement requires its current verified candidate and live lease')
        attempt = self.delivery_attempt.directory; session_path = self.workspace/'work'/OFFICIAL_NATIVE_SESSION
        session = _read(session_path, MAX_EVENT); session_sha = _sha(session_path)
        if (session.get('format') != 'montage-official-native-session-1' or session.get('job_id') != self.job.name
                or session.get('plan_sha256') != self.digest or session.get('journal_directory') != str(self.directory)
                or session.get('owner_pid') != os.getpid() or os.path.lexists(self.workspace/'work'/ACTIVE_NATIVE_WRITE)):
            raise ValueError('delivery retirement session is not the exact owned authority')
        snapshot = await self._snapshot(); self._delivery_gate(snapshot)
        verification = verify_delivery_receipt_candidate(self.workspace,
                                               str(self.plan_path), self.digest, self.directory, _lease=self._native_lease)
        paths = {name:attempt/name for name in ('evidence-prepared.json','evidence-validated.json',
                                                'publication-ready.json','publication-candidate.json')}
        hashes = {name:_sha(path) for name,path in paths.items()}
        if (_read(paths['publication-candidate.json'], MAX_EVENT) != self.delivery_candidate
                or verification.get('status') != 'delivery_receipt_candidate_verified_pending_publication'
                or verification.get('candidate_sha256') != hashes['publication-candidate.json']
                or verification.get('output_sha256') != self.delivery_technical['sha256']
                or verification.get('final_film') is not False
                or _sha(session_path) != session_sha or os.path.lexists(self.workspace/'work'/ACTIVE_NATIVE_WRITE)
                or await self._snapshot() != snapshot):
            raise ValueError('delivery candidate or session changed during retirement verification')
        self._delivery_gate(snapshot)
        ready = {'format':'montage-delivery-retirement-ready-1','job_id':self.job.name,'plan_sha256':self.digest,
            'native_journal':str(self.directory),'session_sha256':session_sha,'files':hashes,
            'output_path':str(self.delivery_attempt.state.output),'output_sha256':verification['output_sha256'],
            'snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest(),
            'status':'verified_for_session_retirement_pending_publication','final_film':False,
            'audio_review':'audio_not_reviewed'}
        _event(attempt/'retirement-ready.json', ready)
        self.delivery_retirement_ready = ready
        return copy.deepcopy(ready)

    async def __aexit__(self, *exc):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
        if self.delivery_attempt is None:
            return await super().__aexit__(*exc)
        if not exc or exc[0] is not None or self.delivery_retirement_ready is None:
            self.unknown = True
            return await super().__aexit__(*exc)
        try:
            ready = self.delivery_retirement_ready; attempt = self.delivery_attempt.directory
            session_path = self.workspace/'work'/OFFICIAL_NATIVE_SESSION
            active_path = self.workspace/'work'/ACTIVE_NATIVE_WRITE
            session = _read(session_path, MAX_EVENT)
            snapshot = await self._snapshot(); self._delivery_gate(snapshot)
            if (_read(attempt/'retirement-ready.json', MAX_EVENT) != ready
                    or ready.get('format') != 'montage-delivery-retirement-ready-1'
                    or ready.get('status') != 'verified_for_session_retirement_pending_publication'
                    or ready.get('audio_review') != 'audio_not_reviewed' or ready.get('final_film') is not False
                    or ready.get('job_id') != self.job.name or ready.get('plan_sha256') != self.digest
                    or ready.get('native_journal') != str(self.directory)
                    or ready.get('session_sha256') != _sha(session_path)
                    or ready.get('snapshot_sha256') != hashlib.sha256(canonical(snapshot)).hexdigest()
                    or session.get('owner_pid') != os.getpid() or session.get('journal_directory') != str(self.directory)
                    or session.get('job_id') != self.job.name or session.get('plan_sha256') != self.digest
                    or os.path.lexists(active_path) or os.path.lexists(self.directory/'retired-authority.json')
                    or any(_sha(attempt/name) != sha for name,sha in ready['files'].items())
                    or _sha(Path(ready['output_path'])) != ready['output_sha256']
                    or any(_sha(Path(path)) != sha for path,sha in self.sources.items())):
                raise ValueError('delivery authority or verified evidence changed before session close')
            # Close the client before the final session check; the parent then
            # retires the marker without another await or additional RPC.
            await self.client.close(); self.client = None
            if (_sha(session_path) != ready['session_sha256'] or os.path.lexists(active_path)
                    or any(_sha(attempt/name) != sha for name,sha in ready['files'].items())
                    or _sha(Path(ready['output_path'])) != ready['output_sha256']
                    or any(_sha(Path(path)) != sha for path,sha in self.sources.items())):
                raise ValueError('delivery authority or evidence changed while the native client closed')
        except BaseException:
            self.unknown = True
            failure = sys.exc_info()
            await super().__aexit__(*failure)
            raise
        result = await super().__aexit__(*exc)
        for directory in (self.workspace/'work', self.directory):
            fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW)
            try: os.fsync(fd)
            finally: os.close(fd)
        if _sha(self.directory/'retired-authority.json') != ready['session_sha256']:
            raise ValueError('retired delivery authority does not match verified session')
        return result


async def prepare_recovered_music_delivery(workspace, params):
    """Run one private delivery attempt through evidence preparation.

    No public routing or final publication is implied. An unfinished or even
    prepared attempt retains its native session authority for reconciliation.
    """
    if (not isinstance(params, dict) or set(params) != {'plan_path', 'plan_sha256', 'audio_mode'}
            or params['audio_mode'] != 'prepared_music'):
        raise ValueError('recovered delivery requires one prepared-music task')
    from scripts.resolve_delivery_backend import verify_delivery_runtime
    await asyncio.to_thread(verify_delivery_runtime)
    backend = RecoveredMusicDeliveryBackend(workspace, params['plan_path'], params['plan_sha256'])
    async with backend:
        await backend('resolve_control', 'launch')
        await backend.export_grade_checkpoint()
        await backend.verify_source_clock()
        await backend.verify_delivery_track()
        backend.begin_delivery()
        await backend.create_delivery_job()
        await backend.start_delivery_job()
        deadline = time.monotonic() + 900
        while True:
            result = await backend.poll_delivery_job()
            if result['status'] == 'complete_pending_file_inspection':
                break
            if result['status'] == 'failed_requires_inspection':
                raise ValueError('official delivery job failed; inspect its retained attempt')
            if time.monotonic() >= deadline:
                raise TimeoutError('official delivery job remains unresolved; inspect its retained attempt')
            await asyncio.sleep(1)
        await backend.inspect_delivery_file()
        await backend.verify_post_delivery_grade()
        evidence = await backend.prepare_delivery_evidence()
        validation = await backend.validate_delivery_preparation()
        readiness = await backend.verify_delivery_for_publication()
        candidate = await backend.prepare_delivery_receipt()
        retirement = await backend.validate_delivery_retirement()
    if _sha(backend.directory/'retired-authority.json') != retirement['session_sha256']:
        raise ValueError('delivery session retirement did not preserve its exact authority')
    return {'status':'delivery_session_retired_pending_publication', 'evidence':evidence,
            'validation':validation, 'readiness':readiness, 'candidate':candidate,
            'audio_review':'audio_not_reviewed', 'final_film':False, 'native_session_retired':True}


@_owned_delivery_read
def verify_delivery_grade_evidence(workspace, plan_path, digest, state, native_journal, *, _lease=None):
    """Independently recompute both DRP proofs from the recovered task inputs.

    This is offline verification only; it grants neither session retirement nor
    a visual/audio approval and does not claim unrelated project parameters.
    """
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    backend = RecoveredGradeCheckpointBackend(workspace, plan_path, digest, **({} if _lease is None else {'_lease':_lease}))
    items = backend.receipt.get('timeline_items')
    if (not isinstance(state, DeliveryJobState) or state.phase != 'unknown' or state.job != backend.job
            or state.digest != digest or state.timeline_id != backend.work_id or state.with_audio is not True
            or not isinstance(items, list) or not items or state.start_frame != items[0]['start']
            or state.end_frame != items[-1]['end'] or state.fps != backend.receipt['timeline_fps']):
        raise ValueError('delivery grade verification is outside the recovered task and timeline')
    chain = validate_delivery_native_chain(state, native_journal, backend.expected_context)
    journal = Path(native_journal); artifacts = chain['artifacts']; count = chain['operation_count']
    if (len(artifacts) < 3 or artifacts[0]['operation_id'] != 'operation-0001'
            or artifacts[-1]['operation_id'] != f'operation-{count:04d}'):
        raise ValueError('delivery grade chain has no exact first and last DRP')
    results = []
    for artifact, filename in ((artifacts[0], 'checkpoint-proof.json'),
                               (artifacts[-1], 'after-delivery-grade-proof.json')):
        path = Path(artifact['path']); saved_path = journal / filename
        if _sha(path) != artifact['sha256']:
            raise ValueError('delivery grade export changed before independent verification')
        saved = _read(saved_path, MAX_EVENT)
        fresh = verify_color_checkpoint(workspace, checkpoint={'path':str(path), 'sha256':artifact['sha256']},
                                        **backend.grade_inputs)
        # File identity stamps are separately checked by the verifier. Their
        # path-specific values are not grade content and may differ on replay.
        without_stamps = lambda proof: {k:v for k,v in proof.items() if k != 'input_stamps'}
        if (not isinstance(fresh, dict) or fresh.get('all_grade_bodies_match') is not True
                or canonical(without_stamps(fresh)) != canonical(without_stamps(saved))
                or _sha(path) != artifact['sha256']):
            raise ValueError('independent delivery grade proof differs from its retained evidence')
        results.append({'path':str(path), 'sha256':artifact['sha256'],
                        'proof_path':str(saved_path), 'proof_sha256':_sha(saved_path)})
    backend._check_anchors()
    return {'status':'delivery_grade_evidence_independently_verified', 'job_id':state.job_id,
            'exports':results, 'native_chain':chain, 'other_master_timeline_parameters_verified':False,
            'global_project_parameters_verified':False, 'final_film':False}


def verify_delivery_audio_sample_clock(audio_path, media_id, item_id, clocks, native_times):
    """Remeasure any retained PCM sample evidence against the bound audio readback."""
    from scripts.openmontage_source_clock import pcm_sample_clock
    if (not isinstance(audio_path, str) or not isinstance(media_id, str) or not media_id
            or not isinstance(item_id, str) or not item_id or not isinstance(clocks, dict)
            or not isinstance(native_times, dict) or native_times.get('media_pool_item_id') != media_id
            or native_times.get('timeline_item_id') != item_id
            or any(type(native_times.get(k)) not in (int, float) or not math.isfinite(native_times[k])
                   for k in ('source_start_seconds', 'source_end_seconds'))
            or native_times['source_end_seconds'] <= native_times['source_start_seconds']):
        raise ValueError('delivery audio sample-clock identity differs')
    if not clocks:
        return {'status':'audio_sample_clock_not_required', 'final_film':False}
    if set(clocks) != {item_id} or not isinstance(clocks[item_id], dict):
        raise ValueError('delivery sample-clock evidence contains an unrelated item')
    recorded = clocks[item_id]
    measured = pcm_sample_clock(Path(audio_path))
    if (any(recorded.get(key) != value for key, value in measured.items())
            or recorded.get('file_path') != audio_path or recorded.get('media_pool_item_id') != media_id
            or recorded.get('timeline_item_id') != item_id
            or recorded.get('native_source_start_seconds') != native_times.get('source_start_seconds')
            or recorded.get('native_source_end_seconds') != native_times.get('source_end_seconds')):
        raise ValueError('delivery PCM sample clock or native source times changed')
    return {'status':'delivery_audio_sample_clock_independently_verified', 'file_sha256':measured['file_sha256'],
            'sample_frames':measured['sample_frames'], 'audio_review':'audio_not_reviewed', 'final_film':False}


@_reuse_selection_from_plan
@_owned_delivery_read
def verify_delivery_source_clock_evidence(workspace, plan_path, digest, state, native_journal, clock_receipt, *, _lease=None):
    """Independently rederive the exact video and prepared-audio source clock."""
    from scripts.openmontage_source_clock import verify_source_clock
    from scripts.resolve_music_publication import validated_music_publication
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    backend = RecoveredGradeCheckpointBackend(workspace, plan_path, digest, **({} if _lease is None else {'_lease':_lease}))
    if (not isinstance(state, DeliveryJobState) or state.phase != 'unknown' or state.job != backend.job
            or state.digest != digest or state.timeline_id != backend.work_id or state.with_audio is not True):
        raise ValueError('delivery clock verification is outside the recovered task')
    journal = Path(native_journal)
    chain = validate_delivery_native_chain(state, journal, backend.expected_context)
    ledger = validate_delivery_completion_ledger(state, journal, backend.expected_context)
    statuses = sorted(_state_attempt(state).glob('status-*.json'))
    snapshot = _read(statuses[-1], MAX_EVENT)['completion_snapshot']
    if hashlib.sha256(canonical(snapshot)).hexdigest() != ledger['completion_snapshot_sha256']:
        raise ValueError('delivery clock snapshot differs from completed job')
    candidate = _read(state.job / 'music-apply-attempt.json', MAX_EVENT)
    publication = validated_music_publication(Path(workspace), state.job, digest, candidate, **({} if _lease is None else {'_lease':_lease}))
    published_snapshot = publication['final_snapshot']
    if ({k:v for k,v in snapshot.items() if k != 'view'} !=
            {k:v for k,v in published_snapshot.items() if k != 'view'}):
        raise ValueError('delivery clock timeline differs from the published soundtrack state')
    if (not isinstance(clock_receipt, dict) or set(clock_receipt) != {'path','sha256'}
            or Path(clock_receipt['path']).parent != journal or _sha(Path(clock_receipt['path'])) != clock_receipt['sha256']):
        raise ValueError('delivery clock receipt changed or is outside its native session')
    clock = _read(Path(clock_receipt['path']), MAX_EVENT); data = clock.get('clock')
    if (clock.get('format') != 'montage-recovered-source-clock-1' or clock.get('job_id') != state.job.name
            or clock.get('plan_sha256') != digest or clock.get('timeline_id') != state.timeline_id
            or clock.get('picture_approved') is not False or not isinstance(data, dict)
            or clock.get('grade_checkpoint_sha256') != chain['artifacts'][0]['sha256']):
        raise ValueError('delivery clock receipt does not bind its initial grade')
    xml = Path(data.get('xml_path', ''))
    clock_artifacts = [row for row in chain['artifacts'] if row['path'] == str(xml)]
    if (not xml.is_absolute() or not xml.is_relative_to(state.job/'live-source-clock-evidence')
            or xml.resolve(strict=True) != xml or len(clock_artifacts) != 1
            or _sha(xml) != data.get('xml_sha256') or clock_artifacts[0]['sha256'] != data['xml_sha256']):
        raise ValueError('delivery clock XML does not match the verified native export')
    track_path = journal/'delivery-track-readback.json'; track = _read(track_path, MAX_EVENT)
    published_path = Path(publication['readback_path'])
    track_params = {'index':candidate['track_index']}
    source_params = {'track_index':candidate['track_index'],'clip_id':candidate['media_pool_item_id'],
                     'timeline_item_id':candidate['timeline_item']['id']}
    _, _, track_sha = compile_production_action('timeline','music_track_state',track_params,backend.expected_context)
    _, _, source_sha = compile_production_action('timeline_item','music_get_source_times',source_params,backend.expected_context)
    initial = _read(journal/'operation-0001.prepared.json', MAX_EVENT).get('preflight')
    if (not delivery_snapshot_matches(snapshot,initial)
            or track.get('snapshot_sha256') != hashlib.sha256(canonical(initial)).hexdigest()
            or track.get('format') != 'montage-delivery-track-readback-1' or track.get('job_id') != state.job.name
            or track.get('plan_sha256') != digest or track.get('context') != backend.expected_context
            or track.get('published_readback_path') != str(published_path)
            or track.get('published_readback_sha256') != _sha(published_path)
            or publication['readback_sha256'] != track['published_readback_sha256']
            or track.get('track_params') != track_params or track.get('source_params') != source_params
            or track.get('track_template_sha256') != track_sha or track.get('source_template_sha256') != source_sha
            or track.get('track') != publication['track_value']
            or track.get('source_time') != publication['source_time_value']
            or track.get('audio_review') != 'audio_not_reviewed'):
        raise ValueError('delivery fresh audio readback differs from independently published evidence')
    inputs = publication['input_binding']; audio_path = inputs['soundtrack_path']
    if (candidate.get('soundtrack_path') != audio_path or _sha(Path(audio_path)) != inputs['soundtrack_sha256']):
        raise ValueError('delivery soundtrack bytes differ from their verified publication')
    inventory = snapshot['inventory']['clips']; audio_id = candidate['media_pool_item_id']
    matching = [row for row in inventory if row.get('file_path') == audio_path and row.get('id') == audio_id]
    if (len(matching) != 1 or sum(row.get('file_path') == audio_path for row in inventory) != 1
            or sum(row.get('id') == audio_id for row in inventory) != 1 or audio_path in backend.media):
        raise ValueError('delivery clock soundtrack media inventory is ambiguous')
    structure = copy.deepcopy(snapshot['structure'])
    audio_items = [item for group in structure['tracks']['audio']['tracks'] for item in group['items']]
    if (len(audio_items) != 1 or audio_items[0].get('timeline_item_id') != candidate['timeline_item']['id']
            or audio_items[0].get('media_pool_item_id') != audio_id or audio_items[0].get('file_path') != audio_path):
        raise ValueError('delivery clock soundtrack item is not the published item')
    audio_items[0]['file_exists'] = True
    audio_clocks = data.get('audio_sample_clocks')
    audio_proof = verify_delivery_audio_sample_clock(audio_path, audio_id, candidate['timeline_item']['id'],
                                                      audio_clocks, track['source_time'])
    watched_paths = (statuses[-1], state.job/'music-apply-attempt.json', published_path, track_path, Path(clock_receipt['path']))
    watched = {**publication['anchors'], **{str(path):_sha(path) for path in watched_paths}}
    if (_read(statuses[-1], MAX_EVENT).get('completion_snapshot') != snapshot
            or _read(state.job/'music-apply-attempt.json', MAX_EVENT) != candidate
            or _read(track_path, MAX_EVENT) != track
            or _read(Path(clock_receipt['path']), MAX_EVENT) != clock
            or watched[str(Path(clock_receipt['path']))] != clock_receipt['sha256']):
        raise ValueError('delivery clock evidence changed while binding')
    video_tracks = structure['tracks']['video']['tracks']
    if len(video_tracks) != 1:
        raise ValueError('delivery clock video track coverage changed')
    native = [{'timeline_item_id':r['timeline_item_id'], 'source_start':r['source_start'],
               'source_end':r['native_source_end'], 'right_offset':r['right_offset']} for r in video_tracks[0]['items']]
    ranges = verify_source_clock(xml, backend.receipt['shots'], {**backend.media,audio_path:matching[0]}, structure,
                                 float(snapshot['inspection']['timeline_frame_rate']), native,
                                 audio_clock_evidence=audio_clocks)
    if (ranges != clock.get('ranges') or _sha(xml) != data['xml_sha256']
            or _sha(Path(audio_path)) != inputs['soundtrack_sha256']
            or any(_sha(Path(path)) != sha for path, sha in watched.items())):
        raise ValueError('independent delivery source clock differs from retained evidence')
    backend._check_anchors()
    for path, sha in backend.sources.items():
        if _sha(Path(path)) != sha:
            raise ValueError('source media changed during delivery clock verification')
    return {'status':'delivery_source_clock_independently_verified', 'clock_xml_sha256':data['xml_sha256'],
            'track_readback_sha256':_sha(track_path), 'audio_sample_clock':audio_proof,
            'audio_review':'audio_not_reviewed', 'final_film':False}


@_reuse_selection_from_plan
@_owned_delivery_read
def verify_retained_delivery_preparation(workspace, plan_path, digest, native_journal, *, repeat_decode=True, _lease=None):
    """Independently recheck retained evidence without changing native authority."""
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    workspace = Path(workspace); backend = RecoveredGradeCheckpointBackend(workspace, plan_path, digest, **({} if _lease is None else {'_lease':_lease}))
    job = backend.job; journal = Path(native_journal); attempt = selected_delivery_directory(job, digest)
    if (journal.parent != job or journal.resolve(strict=True) != journal
            or attempt.resolve(strict=True) != attempt or not attempt.is_dir()):
        raise ValueError('delivery evidence paths are outside the recovered task')
    prepared_path = attempt/'evidence-prepared.json'; validation_path = attempt/'evidence-validated.json'
    prepared = _read(prepared_path, MAX_EVENT); validation = _read(validation_path, MAX_EVENT)
    retired_path = journal/'retired-authority.json'
    retired = os.path.lexists(retired_path)
    session_path = retired_path if retired else workspace/'work'/OFFICIAL_NATIVE_SESSION
    if not retired and os.path.lexists(workspace/'work'/ACTIVE_NATIVE_WRITE):
        raise ValueError('a native write remains unresolved; delivery evidence cannot close it')
    retirement = None
    if retired:
        retirement = _read(attempt/'retirement-ready.json', MAX_EVENT)
    session = _read(session_path, MAX_EVENT)
    watched = {str(path):_sha(path) for path in (prepared_path, validation_path, session_path)}
    if (validation.get('format') != 'montage-recovered-delivery-validation-1'
            or validation.get('job_id') != job.name or validation.get('plan_sha256') != digest
            or validation.get('native_journal') != str(journal) or validation.get('prepared_path') != str(prepared_path)
            or validation.get('prepared_sha256') != watched[str(prepared_path)]
            or validation.get('session_sha256') != watched[str(session_path)]
            or validation.get('status') != 'independently_validated_pending_publication'
            or validation.get('audio_review') != 'audio_not_reviewed' or validation.get('final_film') is not False
            or validation.get('native_authority_retirement_ready') is not False
            or session.get('format') != 'montage-official-native-session-1' or session.get('job_id') != job.name
            or session.get('plan_sha256') != digest or session.get('journal_directory') != str(journal)
            or type(session.get('owner_pid')) is not int or session['owner_pid'] <= 0):
        raise ValueError('retained delivery evidence does not bind its original native session')
    if retired:
        file_names = {'evidence-prepared.json','evidence-validated.json','publication-ready.json','publication-candidate.json'}
        if (retirement.get('format') != 'montage-delivery-retirement-ready-1'
                or retirement.get('status') != 'verified_for_session_retirement_pending_publication'
                or retirement.get('job_id') != job.name or retirement.get('plan_sha256') != digest
                or retirement.get('native_journal') != str(journal) or retirement.get('session_sha256') != watched[str(session_path)]
                or retirement.get('audio_review') != 'audio_not_reviewed' or retirement.get('final_film') is not False
                or not isinstance(retirement.get('files'), dict) or set(retirement['files']) != file_names
                or any(_sha(attempt/name) != sha for name,sha in retirement['files'].items())):
            raise ValueError('retired delivery session lacks exact pre-retirement evidence')
        watched[str(attempt/'retirement-ready.json')] = _sha(attempt/'retirement-ready.json')
    receipt = backend.receipt; items = receipt['timeline_items']; context = backend.expected_context
    binding = _read(attempt/'binding.json', MAX_EVENT)
    state = recover_delivery_for_read_only(job, digest, binding.get('output_path', ''),
        timeline_id=backend.work_id, timeline_name=receipt['working_timeline']['name'],
        start_frame=items[0]['start'], end_frame=items[-1]['end'], fps=receipt['timeline_fps'], with_audio=True)
    inputs = prepared.get('input_binding')
    if (prepared.get('format') != 'montage-recovered-delivery-evidence-1' or prepared.get('job_id') != job.name
            or prepared.get('plan_sha256') != digest or prepared.get('context') != context
            or prepared.get('audio_review') != 'audio_not_reviewed' or prepared.get('final_film') is not False
            or prepared.get('native_authority_retirement_ready') is not False
            or not isinstance(inputs, dict) or inputs.get('format') != 'montage-recovered-delivery-binding-1'
            or inputs.get('job_id') != job.name or inputs.get('plan_sha256') != digest
            or inputs.get('timeline_id') != backend.work_id or inputs.get('fresh_live_proof') is not False
            or not isinstance(inputs.get('anchors'), dict)
            or not {str(Path(plan_path)), str(job/'resolve-receipt.json'), str(job/'picture-check-current.json'),
                    str(job/'music-apply-attempt.json')} <= set(inputs['anchors'])
            or any(not isinstance(path, str) or not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha)
                   for path, sha in inputs['anchors'].items())
            or any(_sha(Path(path)) != sha for path, sha in inputs['anchors'].items())):
        raise ValueError('delivery prepared inputs differ from the recovered task')
    ledger = validate_delivery_completion_ledger(state, journal, context)
    grade = verify_delivery_grade_evidence(workspace, plan_path, digest, state, journal, **({} if _lease is None else {'_lease':_lease}))
    clock = verify_delivery_source_clock_evidence(workspace, plan_path, digest, state, journal,
                                                   prepared.get('source_clock_receipt'), **({} if _lease is None else {'_lease':_lease}))
    if repeat_decode:
        output = independently_inspect_delivery_output(state, journal, context, receipt)
    else:
        # A published, retired session already has a full independent decode.
        # Rehash the exact output and all publication pointers on every read;
        # do not decode the same unchanged bytes on every job-list refresh.
        if not retired:
            raise ValueError('delivery output cannot reuse decode before session retirement')
        closure_path = attempt/'publication-verified.json'; candidate_path = attempt/'publication-candidate.json'
        pointer = job/'final-current.json'
        closure = _read(closure_path, MAX_EVENT); candidate = _read(candidate_path, MAX_EVENT)
        receipt_path = Path(candidate.get('receipt_path', ''))
        if (not retired or receipt_path.parent.parent != job or receipt_path.name != 'operation.json'
                or _read(pointer, MAX_EVENT) != candidate or _read(receipt_path, MAX_EVENT) != candidate
                or closure.get('format') != 'montage-recovered-delivery-publication-verified-1'
                or closure.get('status') != 'published_pending_full_review' or closure.get('job_id') != job.name
                or closure.get('plan_sha256') != digest or closure.get('candidate_sha256') != _sha(candidate_path)
                or closure.get('receipt_sha256') != _sha(receipt_path) or closure.get('pointer_sha256') != _sha(pointer)
                or closure.get('retired_authority_sha256') != watched[str(session_path)]
                or closure.get('retirement_ready_sha256') != watched[str(attempt/'retirement-ready.json')]
                or closure.get('output_sha256') != ledger['output_sha256'] or closure.get('final_film') is not False):
            raise ValueError('delivery output cannot reuse decode without a closed publication')
        for path in (closure_path, candidate_path, pointer, receipt_path): watched[str(path)] = _sha(path)
        output = {'status':'delivery_output_independently_inspected_pending_review', 'job_id':state.job_id,
                  'output_sha256':ledger['output_sha256'], 'decode_status':'passed',
                  'audio_review':'audio_not_reviewed', 'final_film':False}
    track_path = journal/'delivery-track-readback.json'
    if (ledger != prepared.get('delivery_ledger') or grade != prepared.get('independent_grade')
            or grade.get('native_chain') != prepared.get('native_chain') or clock != prepared.get('independent_source_clock')
            or output != prepared.get('independent_output')
            or prepared.get('track_readback') != {'path':str(track_path),'sha256':_sha(track_path)}
            or prepared.get('snapshot_sha256') != ledger.get('completion_snapshot_sha256')
            or not retired and os.path.lexists(workspace/'work'/ACTIVE_NATIVE_WRITE)
            or retired and (retirement.get('output_path') != ledger.get('output_path')
                            or retirement.get('output_sha256') != ledger.get('output_sha256')
                            or retirement.get('snapshot_sha256') != ledger.get('completion_snapshot_sha256'))
            or any(_sha(Path(path)) != sha for path, sha in watched.items())
            or any(_sha(Path(path)) != sha for path, sha in inputs['anchors'].items())):
        raise ValueError('independent delivery evidence changed or failed to rederive')
    backend._check_anchors()
    return {'status':'retained_delivery_independently_verified', 'session_state':'retired' if retired else 'active',
            'job_id':state.job_id, 'output_path':ledger['output_path'], 'output_sha256':ledger['output_sha256'],
            'session_sha256':watched[str(session_path)], 'audio_review':'audio_not_reviewed',
            'native_authority_retirement_ready':False, 'final_film':False}


@_reuse_selection_from_plan
@_owned_delivery_read
def verify_delivery_receipt_candidate(workspace, plan_path, digest, native_journal, *, repeat_decode=True, _lease=None):
    """Independently verify a candidate without publishing it or retiring authority."""
    job = Path(plan_path).parent; journal = Path(native_journal); attempt = selected_delivery_directory(job, digest)
    candidate_path = attempt/'publication-candidate.json'; ready_path = attempt/'publication-ready.json'
    prepared_path = attempt/'evidence-prepared.json'; validation_path = attempt/'evidence-validated.json'
    candidate = _read(candidate_path, MAX_EVENT); ready = _read(ready_path, MAX_EVENT)
    watched = {str(path):_sha(path) for path in (candidate_path, ready_path, prepared_path, validation_path)}
    independent = verify_retained_delivery_preparation(workspace, plan_path, digest, journal, repeat_decode=repeat_decode, **({} if _lease is None else {'_lease':_lease}))
    output = Path(candidate.get('output_path', '')); receipt_path = output.parent/'operation.json'
    expected_official = {'format':'montage-recovered-delivery-publication-1', 'native_journal':str(journal),
        'attempt_directory':str(attempt), 'output_sha256':independent['output_sha256'],
        'prepared_sha256':watched[str(prepared_path)], 'validation_sha256':watched[str(validation_path)],
        'readiness_sha256':watched[str(ready_path)]}
    info = output.lstat()
    if (set(candidate) != {'job_id','plan_sha256','receipt_path','status','audio_mode','audio_review',
                           'output_path','output_size','output_mtime_ns','final_film','official_delivery'}
            or candidate.get('job_id') != job.name or candidate.get('plan_sha256') != digest
            or candidate.get('receipt_path') != str(receipt_path) or output.parent.parent != job
            or output.name != 'Film.mp4' or output.resolve(strict=True) != output
            or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or type(candidate.get('output_size')) is not int or candidate['output_size'] != info.st_size
            or type(candidate.get('output_mtime_ns')) is not int or candidate['output_mtime_ns'] != info.st_mtime_ns
            or candidate.get('status') != 'rendered_pending_review' or candidate.get('audio_mode') != 'prepared_music'
            or candidate.get('audio_review') != 'audio_not_reviewed' or candidate.get('final_film') is not False
            or candidate.get('official_delivery') != expected_official
            or independent.get('output_path') != str(output) or _sha(output) != independent['output_sha256']
            or ready.get('format') != 'montage-delivery-publication-ready-1' or ready.get('job_id') != job.name
            or ready.get('plan_sha256') != digest or ready.get('native_journal') != str(journal)
            or ready.get('validation_sha256') != watched[str(validation_path)]
            or ready.get('session_sha256') != independent.get('session_sha256')
            or not isinstance(ready.get('independent_result'), dict)
            or {k:v for k,v in ready['independent_result'].items() if k != 'session_state'} !=
               {k:v for k,v in independent.items() if k != 'session_state'}
            or ready['independent_result'].get('session_state') != 'active'
            or ready.get('status') != 'verified_pending_publication'
            or ready.get('audio_review') != 'audio_not_reviewed' or ready.get('final_film') is not False
            or ready.get('native_authority_retirement_ready') is not False
            or any(_sha(Path(path)) != sha for path, sha in watched.items())):
        raise ValueError('delivery receipt candidate differs from independently verified evidence')
    return {'status':'delivery_receipt_candidate_verified_pending_publication',
            'receipt_path':str(receipt_path), 'candidate_path':str(candidate_path),
            'candidate_sha256':watched[str(candidate_path)], 'output_path':str(output),
            'output_sha256':independent['output_sha256'], 'audio_review':'audio_not_reviewed',
            'native_authority_retirement_ready':False, 'final_film':False}


def validate_published_recovered_delivery(workspace, job, digest, candidate):
    """Accept only a closed receipt whose archived authority and source evidence reverify."""
    job = Path(job); plan = job/'assembly-plan.json'
    if not isinstance(candidate, dict) or not isinstance(candidate.get('official_delivery'), dict):
        raise ValueError('official delivery receipt lacks its recovered native proof')
    proof = candidate['official_delivery']; journal = Path(proof.get('native_journal', ''))
    attempt = selected_delivery_directory(job, digest); receipt_path = Path(candidate.get('receipt_path', ''))
    if (journal.parent != job or journal.resolve(strict=True) != journal
            or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}', journal.name)
            or proof.get('attempt_directory') != str(attempt) or attempt.resolve(strict=True) != attempt
            or receipt_path.parent.parent != job or receipt_path.name != 'operation.json'):
        raise ValueError('official delivery receipt is outside its bound task')
    closure_path = attempt/'publication-verified.json'; pointer = job/'final-current.json'
    closure = _read(closure_path, MAX_EVENT); saved_candidate = _read(attempt/'publication-candidate.json', MAX_EVENT)
    retired = journal/'retired-authority.json'; retirement = attempt/'retirement-ready.json'
    paths = (closure_path, pointer, receipt_path, retired, retirement, attempt/'publication-candidate.json')
    watched = {str(path):_sha(path) for path in paths}
    if (saved_candidate != candidate or _read(pointer, MAX_EVENT) != candidate or _read(receipt_path, MAX_EVENT) != candidate
            or closure.get('format') != 'montage-recovered-delivery-publication-verified-1'
            or closure.get('status') != 'published_pending_full_review' or closure.get('job_id') != job.name
            or closure.get('plan_sha256') != digest or closure.get('receipt_path') != str(receipt_path)
            or closure.get('receipt_sha256') != watched[str(receipt_path)]
            or closure.get('pointer_sha256') != watched[str(pointer)]
            or closure.get('candidate_sha256') != watched[str(attempt/'publication-candidate.json')]
            or closure.get('retired_authority_sha256') != watched[str(retired)]
            or closure.get('retirement_ready_sha256') != watched[str(retirement)]
            or closure.get('audio_review') != 'audio_not_reviewed' or closure.get('final_film') is not False):
        raise ValueError('official delivery publication is incomplete or changed')
    verified = verify_delivery_receipt_candidate(workspace, str(plan), digest, journal, repeat_decode=False)
    if (verified.get('receipt_path') != str(receipt_path) or verified.get('candidate_sha256') != closure['candidate_sha256']
            or verified.get('output_sha256') != closure.get('output_sha256')
            or any(_sha(Path(path)) != sha for path,sha in watched.items())):
        raise ValueError('official delivery publication no longer matches its verified candidate')
    return {'status':'official_delivery_verified_pending_full_review', 'receipt_path':str(receipt_path),
            'output_path':verified['output_path'], 'output_sha256':verified['output_sha256'],
            'audio_review':'audio_not_reviewed', 'final_film':False}


def publish_recovered_delivery(workspace, plan_path, digest, native_journal):
    """Publish one verified retired-session candidate; never replace an existing receipt."""
    return _publish_recovered_delivery(workspace, plan_path, digest, native_journal, resume=False)


def recover_recovered_delivery_publication(workspace, plan_path, digest, native_journal):
    """Finish only a matching interrupted local publication; never call Resolve."""
    return _publish_recovered_delivery(workspace, plan_path, digest, native_journal, resume=True)


def delivery_publication_recovery_state(job, digest):
    """Project an incomplete attempt without claiming that output is valid."""
    job = Path(job); attempt = selected_delivery_directory(job, digest)
    if not os.path.lexists(attempt):
        return None
    blocked = 'publication_recovery_blocked'
    try:
        if attempt.resolve(strict=True) != attempt or not attempt.is_dir():
            return blocked
        closure = attempt/'publication-verified.json'; pointer = job/'final-current.json'
        if os.path.lexists(closure) and os.path.lexists(pointer):
            return None  # The normal official receipt validator remains authoritative.
        candidate_path = attempt/'publication-candidate.json'; ready_path = attempt/'retirement-ready.json'
        if not candidate_path.is_file() or not ready_path.is_file() or os.path.lexists(job/'final-review-current.json'):
            return blocked
        candidate = _read(candidate_path, MAX_EVENT); ready = _read(ready_path, MAX_EVENT)
        journal = Path(ready.get('native_journal', '')); retired = journal/'retired-authority.json'
        output = Path(candidate.get('output_path', '')); receipt_path = Path(candidate.get('receipt_path', ''))
        names = {'evidence-prepared.json','evidence-validated.json','publication-ready.json','publication-candidate.json'}
        if (journal.parent != job or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name)
                or journal.resolve(strict=True) != journal or not retired.is_file() or retired.is_symlink()
                or ready.get('format') != 'montage-delivery-retirement-ready-1'
                or ready.get('status') != 'verified_for_session_retirement_pending_publication'
                or ready.get('job_id') != job.name or ready.get('plan_sha256') != digest
                or ready.get('session_sha256') != _sha(retired) or ready.get('final_film') is not False
                or not isinstance(ready.get('files'),dict) or set(ready['files']) != names
                or any(_sha(attempt/name) != sha for name,sha in ready['files'].items())
                or candidate.get('job_id') != job.name or candidate.get('plan_sha256') != digest
                or candidate.get('status') != 'rendered_pending_review' or candidate.get('audio_mode') != 'prepared_music'
                or candidate.get('final_film') is not False or output.parent.parent != job
                or output.name != 'Film.mp4' or receipt_path != output.parent/'operation.json'
                or candidate.get('official_delivery',{}).get('native_journal') != str(journal)):
            return blocked
        present = (os.path.lexists(receipt_path), os.path.lexists(pointer), os.path.lexists(closure))
        if present not in {(False,False,False), (True,False,False), (True,True,False)}:
            return blocked
        if any(os.path.lexists(path) and _read(path, MAX_EVENT) != candidate for path in (receipt_path,pointer)):
            return blocked
        return 'publication_recovery_pending'
    except (OSError, ValueError, KeyError, TypeError):
        return blocked


def _publish_recovered_delivery(workspace, plan_path, digest, native_journal, *, resume):
    workspace = Path(workspace); job = Path(plan_path).parent; journal = Path(native_journal)
    verified = verify_delivery_receipt_candidate(workspace, plan_path, digest, journal)
    attempt = selected_delivery_directory(job, digest); candidate_path = attempt/'publication-candidate.json'
    candidate = _read(candidate_path, MAX_EVENT); receipt_path = Path(verified['receipt_path'])
    pointer = job/'final-current.json'; retired = journal/'retired-authority.json'; ready = attempt/'retirement-ready.json'
    closure_path = attempt/'publication-verified.json'
    if (not retired.is_file() or retired.is_symlink() or os.path.lexists(job/'final-review-current.json')
            or _sha(candidate_path) != verified['candidate_sha256']
            or _sha(retired) != _read(ready, MAX_EVENT).get('session_sha256')):
        raise ValueError('delivery publication requires an unmodified retired session and review state')
    present = tuple(os.path.lexists(path) for path in (receipt_path, pointer, closure_path))
    if not resume and any(present):
        raise ValueError('delivery publication already exists; inspect or explicitly recover it')
    if resume and present not in {(False,False,False), (True,False,False), (True,True,False), (True,True,True)}:
        raise ValueError('interrupted delivery publication has an inconsistent file sequence')
    for path in (receipt_path, pointer):
        if os.path.lexists(path):
            if _read(path, MAX_EVENT) != candidate:
                raise ValueError('existing delivery publication differs from the verified candidate')
        else:
            _event(path, candidate)
    closure = {'format':'montage-recovered-delivery-publication-verified-1',
        'status':'published_pending_full_review', 'job_id':job.name, 'plan_sha256':digest,
        'receipt_path':str(receipt_path), 'receipt_sha256':_sha(receipt_path), 'pointer_sha256':_sha(pointer),
        'candidate_sha256':_sha(candidate_path), 'retired_authority_sha256':_sha(retired),
        'retirement_ready_sha256':_sha(ready), 'output_sha256':verified['output_sha256'],
        'audio_review':'audio_not_reviewed', 'final_film':False}
    if os.path.lexists(closure_path):
        if _read(closure_path, MAX_EVENT) != closure:
            raise ValueError('existing delivery publication closure differs from verified evidence')
    else:
        _event(closure_path, closure)
    validate_published_recovered_delivery(workspace, job, digest, candidate)
    return candidate
