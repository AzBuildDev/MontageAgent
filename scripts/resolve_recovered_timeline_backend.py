"""Read-only attachment to a closed completed or recovered color child.

The stored checkpoint is an as-of observation, not a current grade proof.
This adapter deliberately permits no native writes or file exports; capture and
review must gain their own fresh grade/source-clock proof before being routed.
"""
from __future__ import annotations

import copy
import asyncio
import os
from pathlib import Path
import re
import uuid

from scripts.openmontage_preview import load_job
from scripts.resolve_production_actions import ProductionActionError, compile_production_action
from scripts.resolve_production_backend import OfficialProductionBackend, MAX_EVENT, _drp_artifact, _event, _sha
from scripts.resolve_task_backend import _read, OFFICIAL
from scripts.resolve_timeline_backend import OfficialTimelineBackend


class RecoveredTimelineBackend(OfficialTimelineBackend):
    """Bind the recovered task without pretending it is a new assembly."""

    def __init__(self, workspace, plan_path, digest, *, _lease=None):
        OfficialProductionBackend.__init__(self, workspace, plan_path, digest)
        job, plan, receipt = load_job(self.workspace, str(self.plan_path), digest)
        if job != self.job or plan != self.plan:
            raise ValueError('recovered attachment task identity changed')
        from scripts.resolve_color_lineage import bind_color_lineage
        binding = bind_color_lineage(self.workspace, job, plan, digest, receipt, _lease=_lease)
        self.color_binding = binding
        if (binding.get('format') not in {'montage-recovered-color-child-binding-1',
                                          'montage-completed-color-child-binding-1'}
                or binding.get('job_id') != job.name
                or binding.get('write_authorized') is not False
                or binding.get('visual_verified') is not False
                or binding.get('current_live_verified') is not False
                or binding.get('sources') != self.sources):
            raise ValueError('recovered attachment has no exact closed checkpoint binding')
        roles = binding['registered_timeline_ids']
        if (set(roles) != {'source', 'parent', 'child'}
                or any(not isinstance(v, str) or not v for v in roles.values())
                or len(set(roles.values())) != 3):
            raise ValueError('recovered attachment timeline roles are ambiguous')
        self.receipt = receipt
        self.baseline = copy.deepcopy(binding['baseline'])
        self.expected_context = dict(binding['context'])
        self.owned_project_id = self.expected_context.get('project_id')
        self.source_id = roles['parent']
        self.work_id = roles['child']
        if (not isinstance(self.owned_project_id, str) or not self.owned_project_id
                or self.expected_context != {'project_id': receipt['project']['id'], 'timeline_id': self.work_id}
                or receipt['source_timeline']['id'] != self.source_id
                or receipt['working_timeline']['id'] != self.work_id):
            raise ValueError('recovered attachment context does not match its timeline roles')
        self.source_baseline = copy.deepcopy(binding['source_baseline']['structure'])
        self.registered_timeline_ids = dict(roles)
        self.preserved_assembly_id = binding.get('preserved_assembly_id')
        self.anchors = dict(binding['anchors'])
        self.source_stamps = {}
        self.metadata = None
        self.failed_read_count = 0
        self.purpose = 'inspect_recovered_child'
        self.directory = self.job / ('native-official-recovered-inspection-' + uuid.uuid4().hex)
        self.assembly = None
        self.media = self._check_inventory(self.baseline)
        self._assert_live(self.baseline)

    def _snapshot_params(self):
        return {'full': True, 'inspection': True, 'view': True,
                'source_color': True, 'grades': True, 'gallery': True}

    def _bind_environment(self):
        from scripts.resolve_pending_quarantine import PUBLICATION, validate_environment_publication
        from scripts.resolve_capture_continuation import PENDING, INHERITED, SEAL, validate_capture_continuation
        inherited=any(os.path.lexists(self.job/name) for name in (PENDING,INHERITED,SEAL))
        own=os.path.lexists(self.job/PUBLICATION)
        if (own or inherited) and self.color_binding['format']=='montage-completed-color-child-binding-1':
            raise ValueError('ordinary completed color cannot inherit a recovery environment')
        if own and inherited:raise ValueError('recovered task has ambiguous environment roots')
        if inherited or own:
            value=(validate_capture_continuation(self.workspace,self.plan_path,self.digest) if inherited else
                   validate_environment_publication(self.workspace,self.plan_path,self.digest))
            self.baseline=value['baseline']
            self.anchors.update(value['anchors'])
            # This is the pre-music base environment, not a fresh delivery
            # snapshot. Derived adapters validate their own live state later.
            RecoveredTimelineBackend._assert_live(self,self.baseline)

    def _check_scope(self, snapshot):
        rows = snapshot.get('timelines')
        if (snapshot.get('context', {}).get('project_id') != self.owned_project_id
                or not isinstance(rows, list) or rows != self.baseline.get('timelines')
                or {row.get('id') for row in rows} != set(self.registered_timeline_ids.values()) |
                   ({self.preserved_assembly_id} if self.preserved_assembly_id else set())
                or self._check_inventory(snapshot) != self.media):
            raise ValueError('recovered project, timelines or media inventory changed')

    def _assert_live(self, snapshot):
        self._check_scope(snapshot)
        view = snapshot.get('view')
        if (not isinstance(view, dict) or set(view) != {'page', 'timecode'}
                or view['page'] not in {'media', 'cut', 'edit', 'fusion', 'color', 'fairlight', 'deliver'}
                or not isinstance(view['timecode'], str) or not view['timecode']
                or snapshot.get('rendering') is not False or snapshot.get('context') != self.expected_context
                or {k: v for k, v in snapshot.items() if k != 'view'}
                   != {k: v for k, v in self.baseline.items() if k != 'view'}):
            raise ValueError('recovered child differs from its checkpoint observation')

    async def _write(self, *args, **kwargs):
        raise ProductionActionError('recovered attachment is read-only; fresh grade and clock proof required')

    async def __call__(self, tool, action, params=None):
        key = (tool, action)
        custom = key == ('timeline', 'get_setting') and isinstance(params, dict) and params.get('name') == 'useCustomSettings'
        if key not in {('project_manager', 'project_settings_snapshot'),
                       ('timeline_item_color', 'grade_boundary_report')} and not custom:
            return await super().__call__(tool, action, params)
        params = {} if params is None else params
        compile_production_action(tool, action, params, self.context)
        if self.context != self.expected_context or self.metadata is None or self.unknown:
            raise ValueError('recovered grade metadata requires the verified current child')
        if key == ('project_manager', 'project_settings_snapshot'):
            return {'settings': copy.deepcopy(self.metadata['settings']), 'project': copy.deepcopy(self.metadata['project'])}
        if custom:
            return {'settings': self.metadata['source_color']['timeline_settings']['useCustomSettings']}
        if params['track_type'] != 'video' or params['track_index'] != 1:
            raise ProductionActionError('recovered grade metadata reads only the bound video track')
        rows = self.metadata['structure']['tracks']['video']['tracks'][0]['items']
        if params['item_index'] >= len(rows):
            raise ValueError('recovered grade locator is outside the current cut')
        return copy.deepcopy(self.metadata['grades'][rows[params['item_index']]['timeline_item_id']])


class RecoveredGradeCheckpointBackend(RecoveredTimelineBackend):
    """One new full-project export to verify retained grades, under the host lease."""

    def __init__(self, workspace, plan_path, digest, *, _lease=None):
        super().__init__(workspace, plan_path, digest, _lease=_lease)
        self.purpose = 'verify_recovered_grade_checkpoint'
        self.directory = self.job / ('native-official-recovered-grade-check-' + uuid.uuid4().hex)
        self.export_intent = None
        self.grade_proof = None
        if self.color_binding['format']=='montage-completed-color-child-binding-1':
            self.grade_inputs=copy.deepcopy(self.color_binding['grade_inputs'])
            return
        recovery_path = self.job / 'source-color-recovery.json'
        recovery = _read(recovery_path, MAX_EVENT)
        if _sha(recovery_path) != self.anchors.get(str(recovery_path)):
            raise ValueError('recovered grade evidence changed after validation')
        self.grade_inputs = self._grade_inputs(recovery['checkpoint_proof'])

    def _grade_inputs(self, proof):
        hashes = proof['input_sha256']
        if (proof.get('project_id') != self.owned_project_id
                or proof.get('timeline_ids') != self.registered_timeline_ids
                or proof.get('all_grade_bodies_match') is not True):
            raise ValueError('checkpoint grade proof has the wrong recovered identity')

        def unique_input(sha):
            paths = [p for p, digest in hashes.items() if digest == sha]
            if not paths or any(self.anchors.get(p) != sha for p in paths):
                raise ValueError('checkpoint grade input is missing or unbound')
            return {'path': sorted(paths)[0], 'sha256': sha}

        rows = proof['grade_bindings']
        ids = [r['timeline_item_id'] for r in rows]
        timeline_items = [r['id'] for r in self.receipt['timeline_items']]
        if ids != timeline_items or len(set(ids)) != len(ids):
            raise ValueError('checkpoint grade proof does not cover the recovered timeline')
        versions = [self.baseline['grades'][i]['item']['versions']['current'] for i in ids]
        if (not versions or any(v != versions[0] for v in versions)
                or versions[0].get('versionType') != 0):
            raise ValueError('checkpoint grade versions do not agree')
        exports = [{**unique_input(r['grade_export_sha256']), 'timeline_item_id': r['timeline_item_id']}
                   for r in rows]
        return {'original_backup': unique_input(proof['original_backup_sha256']),
                'project_id': self.owned_project_id, 'timeline_ids': dict(self.registered_timeline_ids),
                'expected_items': ids, 'expected_version_name': versions[0]['versionName'],
                'grade_exports': exports}

    async def _script(self, tool, action, params, **kwargs):
        result = await super()._script(tool, action, params, **kwargs)
        if (tool, action) == ('project_manager', 'export_recovery_project') and result[0].get('success') is True:
            path = Path(params['path']); previous = None; stable = 0
            for _ in range(50):
                current = (path.stat().st_size, path.stat().st_mtime_ns) if path.is_file() else None
                stable = stable + 1 if current is not None and current == previous else 0
                if stable >= 2: break
                previous = current
                await asyncio.sleep(.1)
            else:
                raise ValueError('recovered grade checkpoint did not settle')
        return result

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if (tool, action) != ('project_manager', 'export_recovery_project') or parent_export:
            raise ProductionActionError('grade checkpoint permits only its one full project export')
        self._check_anchors(); self._assert_live(snapshot)
        if self.metadata is None or snapshot != self.metadata or params != self.export_intent or self.sequence:
            raise ValueError('grade checkpoint differs from its one current bound export')
        target = Path(params['path'])
        if (target != self.directory / 'CurrentGradeReadback.drp' or target.resolve() != target
                or target.parent.resolve(strict=True) != target.parent or os.path.lexists(target)
                or params['name'] != self.receipt['project']['name']
                or params['expected_project_id'] != self.owned_project_id):
            raise ValueError('grade checkpoint target or project is outside the recovered task')
        for name, stamp in self.source_stamps.items():
            s = Path(name).stat()
            if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) != stamp:
                raise ValueError('source changed during recovered grade checkpoint')

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        artifact, proof = self._verify_grade_export(tool, action, params, value, before, after,
                                                    proof_name='checkpoint-proof.json')
        self.grade_proof = proof
        return artifact

    def _verify_grade_export(self, tool, action, params, value, before, after, *, proof_name):
        if ((tool, action) != ('project_manager', 'export_recovery_project') or before != after
                or value != {'success': True, 'project_id': self.owned_project_id, 'with_stills_and_luts': True}):
            raise ValueError('recovered grade export lacks an exact native ACK and state readback')
        path = Path(params['path']); info = path.stat()
        if (path.resolve(strict=True) != path or info.st_uid != os.getuid() or info.st_nlink != 1
                or not 0 < info.st_size <= 128 * 1024 * 1024):
            raise ValueError('recovered grade checkpoint is not an owned bounded artifact')
        artifact = _drp_artifact(path, self.owned_project_id)
        from scripts.resolve_color_checkpoint import verify_color_checkpoint
        proof = verify_color_checkpoint(self.workspace,
            checkpoint={'path': str(path), 'sha256': artifact['sha256']}, **self.grade_inputs)
        self._check_anchors()
        for name, stamp in self.source_stamps.items():
            s = Path(name).stat()
            if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) != stamp:
                raise ValueError('source changed while verifying the recovered grade checkpoint')
        if proof.get('all_grade_bodies_match') is not True or _sha(path) != artifact['sha256']:
            raise ValueError('current checkpoint grade bodies differ from the retained proof')
        proof_path = self.directory / proof_name
        _event(proof_path, proof)
        return ({**artifact, 'with_stills_and_luts': True,
                 'grade_proof_sha256': _sha(proof_path), 'restore_import_tested': False}, proof)

    async def export_grade_checkpoint(self):
        if self.metadata is None or self.export_intent is not None:
            raise ValueError('grade checkpoint needs one verified live snapshot')
        self.export_intent = {'name': self.receipt['project']['name'],
            'path': str(self.directory / 'CurrentGradeReadback.drp'),
            'expected_project_id': self.owned_project_id}
        return await OfficialProductionBackend._write(self, 'project_manager', 'export_recovery_project', self.export_intent)


class RecoveredSourceClockBackend(RecoveredGradeCheckpointBackend):
    """Verify a fresh child source clock after a grade check in the same lease."""

    def __init__(self, workspace, plan_path, digest):
        super().__init__(workspace, plan_path, digest)
        self.clock_exports = 0
        self.verified_clock_receipt = None

    def _check_fresh_grade(self):
        if (self.lease is None or self.context != self.expected_context or self.unknown
                or self.grade_proof is None or self.sequence < 1):
            raise ValueError('a fresh verified grade checkpoint in this session is required')
        operation = _read(self.directory / 'operation-0001.verified.json', MAX_EVENT)
        authority = _read(self.directory / 'operation-0001.authority.json', MAX_EVENT)
        artifact = operation.get('artifact', {})
        proof_path = self.directory / 'checkpoint-proof.json'
        checkpoint = self.directory / 'CurrentGradeReadback.drp'
        if (operation.get('status') != 'verified'
                or (operation.get('tool'), operation.get('action')) != ('project_manager', 'export_recovery_project')
                or operation.get('job_id') != self.job.name or operation.get('plan_sha256') != self.digest
                or operation.get('expected_context') != self.expected_context
                or operation.get('readback') != operation.get('preflight')
                or operation.get('client_code_sha256') != self.binding.get('client_code_sha256')
                or authority.get('operation_id') != 'operation-0001'
                or authority.get('job_id') != self.job.name or authority.get('plan_sha256') != self.digest
                or authority.get('journal_directory') != str(self.directory)
                or artifact.get('path') != str(checkpoint) or _sha(checkpoint) != artifact.get('sha256')
                or _sha(proof_path) != artifact.get('grade_proof_sha256')
                or _read(proof_path, MAX_EVENT) != self.grade_proof
                or self.grade_proof.get('all_grade_bodies_match') is not True):
            raise ValueError('fresh recovered grade checkpoint evidence changed')

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if (tool, action) == ('project_manager', 'export_recovery_project'):
            return super()._validate(tool, action, params, snapshot, parent_export=parent_export)
        if (tool, action) != ('timeline', 'export') or parent_export:
            raise ProductionActionError('recovered source-clock capability permits only scoped exports')
        self._check_fresh_grade()
        if self.clock_exports >= 3:
            raise ValueError('recovered source clock export limit reached')
        if not isinstance(params, dict) or set(params) != {'path', 'format'} or params['format'] != 'fcpxml':
            raise ValueError('recovered clock export requires exact FCPXML parameters')
        return OfficialTimelineBackend._validate(self, tool, action, params, snapshot, parent_export=False)

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        if (tool, action) == ('project_manager', 'export_recovery_project'):
            return super()._verify(tool, action, params, value, before, after, parent_export=parent_export)
        if (tool, action) != ('timeline', 'export'):
            raise ProductionActionError('recovered clock action has no native postcondition')
        self._check_fresh_grade()
        artifact = OfficialProductionBackend._verify(self, tool, action, params, value, before, after,
                                                     parent_export=parent_export)
        path = Path(artifact['path']); info = path.stat()
        if (info.st_uid != os.getuid() or info.st_nlink != 1 or path.resolve(strict=True) != path):
            raise ValueError('recovered source clock is not an owned local artifact')
        return artifact

    async def _write(self, tool, action, params, *, parent_export=False):
        if (tool, action) != ('timeline', 'export'):
            raise ProductionActionError('recovered clock cannot dispatch another native write')
        result = await OfficialProductionBackend._write(self, tool, action, params, parent_export=parent_export)
        self.metadata = _read(self.directory / f'operation-{self.sequence:04d}.verified.json', MAX_EVENT)['readback']
        self.clock_exports += 1
        return result

    def _source_clock_inputs(self):
        return self.metadata['structure'], self.media, self

    async def verify_source_clock(self):
        from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY, capture_source_clock
        self._check_fresh_grade()
        if (self.receipt.get('source_clock_validation', {}).get('policy') != SOURCE_CLOCK_POLICY
                or self.metadata is None):
            raise ValueError('recovered task has no supported source-clock policy')
        structure, media, clock_call = self._source_clock_inputs()
        tracks = structure['tracks']['video']['tracks']
        if len(tracks) != 1:
            raise ValueError('recovered source clock requires one video track')
        rows = tracks[0]['items']
        native = [{'timeline_item_id': r['timeline_item_id'], 'source_start': r['source_start'],
                   'source_end': r['native_source_end'], 'right_offset': r['right_offset']} for r in rows]
        qc, proof = await capture_source_clock(clock_call, self.job / 'live-source-clock-evidence',
            self.receipt['shots'], media, structure,
            self.metadata['inspection']['timeline_frame_rate'], native)
        self._check_fresh_grade(); self._check_anchors()
        op = _read(self.directory / f'operation-{self.sequence:04d}.verified.json', MAX_EVENT)
        if (op.get('action') != 'export' or op.get('artifact', {}).get('path') != proof['xml_path']
                or op['artifact'].get('sha256') != proof['xml_sha256'] or len(qc) != len(self.receipt['shots'])):
            raise ValueError('recovered source clock does not match its verified export')
        path = self.directory / ('source-clock-proof-' + uuid.uuid4().hex + '.json')
        _event(path, {'format': 'montage-recovered-source-clock-1', 'job_id': self.job.name,
                      'plan_sha256': self.digest, 'timeline_id': self.work_id,
                      'grade_checkpoint_sha256': self.grade_proof['checkpoint_sha256'],
                      'clock': proof, 'ranges': qc, 'picture_approved': False})
        self.verified_clock_receipt = {'path': str(path), 'sha256': _sha(path)}
        return {'status': 'recovered_source_clock_verified', 'receipt_path': str(path),
                'receipt_sha256': self.verified_clock_receipt['sha256'], 'clock': proof, 'ranges': qc,
                'picture_approved': False}


from scripts.resolve_capture_backend import OfficialCaptureBackend
from scripts.resolve_backend import canonical
import hashlib


class RecoveredCaptureBackend(OfficialCaptureBackend, RecoveredSourceClockBackend):
    """Capture implementation under a fresh grade/clock session; not yet published."""

    def __init__(self, workspace, plan_path, digest):
        super().__init__(workspace, plan_path, digest)
        journals = list(self.job.glob('native-official-capture-*'))
        if (os.path.lexists(self.job/'recovered-capture-failure.json') or len(journals) > 64
                or any(list(journal.glob('*.unknown.json')) for journal in journals)):
            raise ValueError('failed recovered capture requires an independent new task; no replay')
        self.verified_frame_exports = 0
        self.final_grade_intent = None
        self.final_grade_proof = None
        self.capture_publication = None
        from scripts.resolve_owned_capture import capture_origin
        self._capture_origin = capture_origin(self)
        self._owned_capture_commit = None

    async def _snapshot(self, *, expected=None, full=None):
        return await OfficialTimelineBackend._snapshot(self, expected=expected, full=full)

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if (tool, action) == ('project_manager', 'export_recovery_project'):
            if self.final_grade_intent is not None:
                self._check_fresh_grade(); self._check_anchors(); self._assert_live(snapshot)
                target = self.directory / 'AfterCaptureGradeReadback.drp'
                if (params != self.final_grade_intent or snapshot != self.metadata
                        or self.original_view != snapshot['view'] or self.clock_exports != 3
                        or self.verified_frame_exports != 3 * len(self.receipt['shots'])
                        or target.resolve() != target or os.path.lexists(target)
                        or params != {'name': self.receipt['project']['name'], 'path': str(target),
                                      'expected_project_id': self.owned_project_id}):
                    raise ValueError('post-capture grade export is outside its one restored capture')
                for name, stamp in self.source_stamps.items():
                    s = Path(name).stat()
                    if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) != stamp:
                        raise ValueError('source changed before post-capture grade verification')
                return
            return RecoveredGradeCheckpointBackend._validate(self, tool, action, params, snapshot,
                                                             parent_export=parent_export)
        self._check_fresh_grade()
        if (tool, action) in {('resolve_control', 'open_page'), ('timeline', 'capture_frame')}:
            clock = self.verified_clock_receipt
            if (not isinstance(clock, dict) or set(clock) != {'path', 'sha256'}
                    or Path(clock['path']).parent != self.directory or _sha(Path(clock['path'])) != clock['sha256']):
                raise ValueError('recovered capture requires a verified source clock in this session')
            evidence = _read(Path(clock['path']), MAX_EVENT)
            if (evidence.get('format') != 'montage-recovered-source-clock-1'
                    or evidence.get('job_id') != self.job.name or evidence.get('plan_sha256') != self.digest
                    or evidence.get('timeline_id') != self.work_id
                    or evidence.get('grade_checkpoint_sha256') != self.grade_proof['checkpoint_sha256']
                    or evidence.get('picture_approved') is not False
                    or len(evidence.get('ranges', [])) != len(self.receipt['shots'])
                    or _sha(Path(evidence['clock']['xml_path'])) != evidence['clock']['xml_sha256']):
                raise ValueError('recovered source-clock evidence changed before capture')
        return OfficialCaptureBackend._validate(self, tool, action, params, snapshot, parent_export=parent_export)

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        if (tool, action) == ('project_manager', 'export_recovery_project'):
            if self.final_grade_intent is not None:
                self._check_fresh_grade()
                artifact, proof = self._verify_grade_export(tool, action, params, value, before, after,
                                                             proof_name='after-capture-grade-proof.json')
                self.final_grade_proof = proof
                return artifact
            return RecoveredGradeCheckpointBackend._verify(self, tool, action, params, value, before, after,
                                                           parent_export=parent_export)
        self._check_fresh_grade()
        return OfficialCaptureBackend._verify(self, tool, action, params, value, before, after,
                                              parent_export=parent_export)

    async def _write(self, tool, action, params, *, parent_export=False):
        if (tool, action) == ('timeline', 'export'):
            return await RecoveredSourceClockBackend._write(self, tool, action, params,
                                                            parent_export=parent_export)
        if (tool, action) not in {('resolve_control', 'open_page'), ('timeline', 'capture_frame')}:
            raise ProductionActionError('recovered capture cannot dispatch this native write')
        result = await OfficialProductionBackend._write(self, tool, action, params, parent_export=parent_export)
        self.metadata = _read(self.directory / f'operation-{self.sequence:04d}.verified.json', MAX_EVENT)['readback']
        if (tool, action) == ('timeline', 'capture_frame'):
            self.verified_frame_exports += 1
        return result

    def _bound_frames(self, result):
        frames = result.get('frames'); candidates = result.get('review_candidates')
        if (result.get('job_id') != self.job.name or result.get('plan_sha256') != self.digest
                or result.get('status') != 'frames_ready_for_review' or result.get('final_film') is not False
                or not isinstance(frames, list) or len(frames) != 3 * len(self.receipt['shots'])
                or not isinstance(candidates, list) or len(candidates) != len(self.receipt['shots'])
                or result.get('frame_capture_receipt') != str(self.capture_output.parent / 'operation.json')):
            raise ValueError('capture result does not cover the recovered task')
        records = []
        for index in range(1, self.sequence + 1):
            record = _read(self.directory / f'operation-{index:04d}.verified.json', MAX_EVENT)
            if (record.get('tool'), record.get('action')) == ('timeline', 'capture_frame'):
                authority = _read(self.directory / f'operation-{index:04d}.authority.json', MAX_EVENT)
                if (record.get('status') != 'verified' or record.get('job_id') != self.job.name
                        or record.get('plan_sha256') != self.digest or record.get('expected_context') != self.expected_context
                        or record.get('readback') != record.get('preflight')
                        or authority.get('operation_id') != f'operation-{index:04d}'
                        or authority.get('job_id') != self.job.name or authority.get('plan_sha256') != self.digest
                        or authority.get('journal_directory') != str(self.directory)):
                    raise ValueError('captured frame operation did not close on this task')
                records.append(record)
        if len(records) != len(frames):
            raise ValueError('captured frame ledger does not cover the result')
        bound = {}
        for index, (frame, record) in enumerate(zip(frames, records)):
            params = record['params']; artifact = record['artifact']['output']; path = Path(frame['path'])
            candidate = candidates[index // 3]
            if (path.parent != self.capture_output or str(path) != params['path'] or str(path) != artifact['path']
                    or frame.get('cut_index') != index // 3 + 1 or frame.get('record_frame') != params['record_frame']
                    or params['timeline_item_id'] != candidate['timeline_item_id']
                    or _sha(path) != artifact['sha256'] or str(path) in bound):
                raise ValueError('captured frame bytes or target differ from native ledger')
            bound[str(path)] = artifact['sha256']
        return bound

    async def before_capture_publish(self, result, *, _publication=None):
        if _publication is not None:
            from scripts.resolve_internal_instance import _validate_native_lease
            state=_validate_native_lease(getattr(self,'_native_lease',None),self.workspace,self.job.name,self.digest,
                journal=self.directory,purpose='capture_picture',context=self.expected_context)
            if state.backend() is not self:raise ValueError('capture publication has a different lease owner')
        self._check_fresh_grade(); self._check_anchors()
        if (self.capture_publication is not None or self.final_grade_intent is not None
                or self.metadata is None or self.original_view != self.metadata['view']
                or self.clock_exports != 3 or self.verified_frame_exports != 3 * len(self.receipt['shots'])):
            raise ValueError('capture has not restored view and completed its required frame/clock scope')
        frames = self._bound_frames(result)
        self.final_grade_intent = {'name': self.receipt['project']['name'],
            'path': str(self.directory / 'AfterCaptureGradeReadback.drp'),
            'expected_project_id': self.owned_project_id}
        await OfficialProductionBackend._write(self, 'project_manager', 'export_recovery_project', self.final_grade_intent)
        if self.final_grade_proof is None:
            raise ValueError('capture has no post-capture grade proof')
        self._check_fresh_grade(); self._check_anchors()
        if self._bound_frames(result) != frames:
            raise ValueError('captured frames changed during the final grade check')
        self.capture_publication = {'result_sha256': hashlib.sha256(canonical(result)).hexdigest(),
            'frame_sha256': frames, 'grade_before_sha256': self.grade_proof['checkpoint_sha256'],
            'grade_after_sha256': self.final_grade_proof['checkpoint_sha256'],
            'source_clock_receipt': dict(self.verified_clock_receipt), 'picture_approved': False}
        _event(self.directory / 'capture-publication.prepared.json', self.capture_publication)
        if _publication is None:
            raise ValueError('owned capture requires the exact publisher proposal')
        from scripts.resolve_owned_capture import prepare_owned_capture
        return prepare_owned_capture(self,result,_publication)

    def verify_capture_publication(self, result):
        try:return self._verify_capture_publication(result)
        except BaseException as error:
            if getattr(self,'_owned_capture_commit',None) is not None:
                from scripts.resolve_owned_capture import _failed
                _failed(self,error)
            raise

    def _verify_capture_publication(self, result):
        if self.capture_publication is None or self.final_grade_proof is None:
            raise ValueError('capture publication was not guarded')
        from scripts.resolve_owned_capture import verify_owned_capture
        verify_owned_capture(self,result)
        self._check_fresh_grade(); self._check_anchors()
        receipt = Path(result['receipt_path'])
        if (receipt != self.capture_output.parent / 'operation.json' or _read(receipt, MAX_EVENT) != result
                or self._bound_frames(result) != self.capture_publication['frame_sha256']
                or hashlib.sha256(canonical({k:v for k,v in result.items() if k != 'receipt_path'})).hexdigest()
                   != self.capture_publication['result_sha256']):
            raise ValueError('published capture differs from the guarded result')
        pointer = self.job / 'preview-current.json'
        published = _read(pointer, MAX_EVENT)
        if any(published.get(k) != v for k, v in result.items() if k != 'picture_preview'):
            raise ValueError('capture current pointer differs from the guarded result')
        final = _read(self.directory / f'operation-{self.sequence:04d}.verified.json', MAX_EVENT)
        authority = _read(self.directory / f'operation-{self.sequence:04d}.authority.json', MAX_EVENT)
        artifact = final.get('artifact', {}); proof_path = self.directory / 'after-capture-grade-proof.json'
        if (final.get('status') != 'verified' or (final.get('tool'), final.get('action')) !=
                ('project_manager', 'export_recovery_project') or final.get('params') != self.final_grade_intent
                or final.get('expected_context') != self.expected_context or final.get('readback') != final.get('preflight')
                or authority.get('operation_id') != f'operation-{self.sequence:04d}'
                or authority.get('job_id') != self.job.name or authority.get('plan_sha256') != self.digest
                or authority.get('journal_directory') != str(self.directory)
                or artifact.get('path') != self.final_grade_intent['path']
                or _sha(Path(artifact['path'])) != artifact.get('sha256')
                or _sha(proof_path) != artifact.get('grade_proof_sha256')
                or _read(proof_path, MAX_EVENT) != self.final_grade_proof):
            raise ValueError('post-capture grade proof does not close the guarded session')
        _event(self.directory / 'capture-publication.verified.json', {'status':'verified',
            'prepared_sha256':_sha(self.directory / 'capture-publication.prepared.json'),
            'receipt_path':str(receipt), 'receipt_sha256':_sha(receipt), 'pointer_sha256':_sha(pointer),
            'grade_after_proof_sha256':_sha(self.directory / 'after-capture-grade-proof.json')})


async def capture_recovered_timeline(workspace, plan_path, digest):
    """Private integration seam. Public routing waits for recovery-review validation."""
    from scripts.resolve_internal_transport import execute_business_with_call
    from scripts.resolve_official_actions import OfficialActions
    async with RecoveredCaptureBackend(workspace, plan_path, digest) as backend:
        identity = await OfficialActions(backend.client)('connection', 'context')
        context = {k: identity['identity'][k] for k in ('project_id', 'timeline_id')}
        if (identity.get('database_type') != 'Disk' or not identity.get('resolve_version', '').startswith('21.1.')
                or context != backend.expected_context):
            raise ValueError('recovered capture requires the current local project and child timeline')
        backend.context = context
        snapshot = await backend._snapshot(); backend._assert_live(snapshot)
        backend.metadata = snapshot; backend.original_view = copy.deepcopy(snapshot['view'])
        await backend.export_grade_checkpoint()
        await backend.verify_source_clock()
        result = await execute_business_with_call(backend, Path(workspace), 'capture_picture',
            {'plan_path': plan_path, 'plan_sha256': digest}, capture_publication_guard=backend.before_capture_publish)
        try:
            backend.verify_capture_publication(result)
            _event(backend.directory/'business-result.json', {'status':'frames_ready_for_review', 'result':result,
                'native_operations':backend.sequence, 'plan_sha256':digest, 'picture_verified':False,
                'final_film':False, 'original_view':backend.original_view, 'restored_view':backend.metadata['view'],
                'grade_before_sha256':backend.grade_proof['checkpoint_sha256'],
                'grade_after_sha256':backend.final_grade_proof['checkpoint_sha256'],
                'capture_publication_verified_sha256':_sha(backend.directory/'capture-publication.verified.json')})
        except BaseException as error:
            from scripts.resolve_owned_capture import _failed
            _failed(backend,error);raise
    if not (backend.directory/'retired-authority.json').is_file():
        raise ValueError('recovered capture did not retire its native session')
    pointer = _read(backend.job/'preview-current.json', MAX_EVENT)
    validate_recovered_capture_publication(backend.job, digest, pointer)
    return result


def validate_recovered_capture_publication(job, digest, pointer):
    """Accept only a closed guarded capture for the exact current preview."""
    job = Path(job); pointer_path = job/'preview-current.json'
    receipt_path = Path(pointer.get('frame_capture_receipt', ''))
    if (job.resolve(strict=True) != job or not receipt_path.is_absolute()
            or receipt_path.parent.parent != job or receipt_path.name != 'operation.json'
            or receipt_path.resolve(strict=True) != receipt_path
            or pointer.get('job_id') != job.name or pointer.get('plan_sha256') != digest
            or pointer.get('status') != 'frames_ready_for_review'):
        raise ValueError('recovered capture pointer has the wrong task or receipt')
    receipt = _read(receipt_path, MAX_EVENT)
    if any(pointer.get(k) != v for k, v in receipt.items() if k != 'picture_preview'):
        raise ValueError('recovered capture pointer differs from its receipt')
    candidates = list(job.glob('native-official-capture-*'))
    if len(candidates) > 64:
        raise ValueError('recovered capture journal inventory exceeds bound')
    matches = []
    for journal in candidates:
        if journal.is_symlink() or not journal.is_dir() or journal.resolve() != journal:
            continue
        outcome = journal/'business-result.json'
        if outcome.is_file() and _read(outcome, MAX_EVENT).get('result') == receipt:
            matches.append(journal)
    if len(matches) != 1:
        raise ValueError('recovered capture requires one closed native journal')
    journal = matches[0]
    binding = _read(journal/'binding.json', MAX_EVENT)
    retired = _read(journal/'retired-authority.json', MAX_EVENT)
    outcome = _read(journal/'business-result.json', MAX_EVENT)
    prepared = _read(journal/'capture-publication.prepared.json', MAX_EVENT)
    verified = _read(journal/'capture-publication.verified.json', MAX_EVENT)
    count = outcome.get('native_operations')
    if (binding.get('job_id') != job.name or binding.get('plan_sha256') != digest
            or binding.get('backend') != OFFICIAL or binding.get('purpose') != 'capture_picture' or retired.get('job_id') != job.name
            or retired.get('plan_sha256') != digest or retired.get('journal_directory') != str(journal)
            or outcome.get('status') != 'frames_ready_for_review' or outcome.get('picture_verified') is not False
            or outcome.get('final_film') is not False or outcome.get('original_view') != outcome.get('restored_view')
            or type(count) is not int or not 1 <= count <= 64 or list(journal.glob('*.unknown.json'))
            or verified.get('status') != 'verified' or verified.get('receipt_path') != str(receipt_path)
            or verified.get('receipt_sha256') != _sha(receipt_path) or verified.get('pointer_sha256') != _sha(pointer_path)
            or verified.get('prepared_sha256') != _sha(journal/'capture-publication.prepared.json')
            or outcome.get('capture_publication_verified_sha256') != _sha(journal/'capture-publication.verified.json')
            or prepared.get('picture_approved') is not False
            or prepared.get('result_sha256') != hashlib.sha256(canonical({k:v for k,v in receipt.items() if k != 'receipt_path'})).hexdigest()):
        raise ValueError('recovered capture publication is incomplete or changed')
    expected_records = {f'operation-{i:04d}.{suffix}.json' for i in range(1, count + 1)
                        for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
    if {p.name for p in journal.glob('operation-*.json')} != expected_records:
        raise ValueError('recovered capture operation inventory is incomplete or has extra records')
    task_receipt = _read(job/'resolve-receipt.json', MAX_EVENT)
    frames = receipt.get('frames'); anchors = prepared.get('frame_sha256')
    candidates = receipt.get('review_candidates')
    if (not isinstance(frames, list) or not isinstance(anchors, dict) or not frames
            or len(frames) != 3 * len(task_receipt['shots']) or len(frames) != len(anchors)
            or {f['path'] for f in frames} != set(anchors) or not isinstance(candidates, list)
            or [c.get('timeline_item_id') for c in candidates] != [r['id'] for r in task_receipt['timeline_items']]):
        raise ValueError('recovered capture frame coverage is incomplete')
    for name, sha in anchors.items():
        path = Path(name)
        if (path.parent != receipt_path.parent/'frames' or path.resolve(strict=True) != path or _sha(path) != sha):
            raise ValueError('recovered capture frame changed')
    clock = prepared.get('source_clock_receipt', {})
    clock_path = Path(clock.get('path', ''))
    if (clock_path.parent != journal or clock_path.resolve(strict=True) != clock_path
            or _sha(clock_path) != clock.get('sha256')):
        raise ValueError('recovered capture source clock changed')
    clock_data = _read(clock_path, MAX_EVENT)
    if (clock_data.get('format') != 'montage-recovered-source-clock-1'
            or clock_data.get('job_id') != job.name or clock_data.get('plan_sha256') != digest
            or clock_data.get('picture_approved') is not False
            or len(clock_data.get('ranges', [])) != len(task_receipt['shots'])
            or _sha(Path(clock_data['clock']['xml_path'])) != clock_data['clock']['xml_sha256']):
        raise ValueError('recovered capture source-clock proof is inconsistent')
    before = _read(journal/'checkpoint-proof.json', MAX_EVENT)
    after = _read(journal/'after-capture-grade-proof.json', MAX_EVENT)
    if (before.get('all_grade_bodies_match') is not True or after.get('all_grade_bodies_match') is not True
            or before.get('checkpoint_sha256') != prepared.get('grade_before_sha256')
            or after.get('checkpoint_sha256') != prepared.get('grade_after_sha256')
            or _sha(journal/'CurrentGradeReadback.drp') != before['checkpoint_sha256']
            or _sha(journal/'AfterCaptureGradeReadback.drp') != after['checkpoint_sha256']
            or _sha(journal/'after-capture-grade-proof.json') != verified.get('grade_after_proof_sha256')):
        raise ValueError('recovered capture grade bracket changed')
    context = {'project_id':task_receipt['project']['id'], 'timeline_id':task_receipt['working_timeline']['id']}
    expected_ids = [row['id'] for row in task_receipt['timeline_items']]
    if (clock_data.get('timeline_id') != context['timeline_id']
            or clock_data.get('grade_checkpoint_sha256') != before['checkpoint_sha256']
            or before.get('timeline_ids', {}).get('child') != context['timeline_id']
            or after.get('timeline_ids') != before.get('timeline_ids')
            or after.get('original_backup_sha256') != before.get('original_backup_sha256')
            or [row['timeline_item_id'] for row in before.get('grade_bindings', [])] != expected_ids
            or [row['timeline_item_id'] for row in after.get('grade_bindings', [])] != expected_ids
            or len(before.get('timeline_grade_body_proofs', [])) != 3
            or len(after.get('timeline_grade_body_proofs', [])) != 3):
        raise ValueError('recovered clock and grade proof identify different timelines')
    counts = {'grade':0, 'clock':0, 'frame':0, 'page':0}; previous = None; frame_paths = []; clock_indices = []
    for index in range(1, count + 1):
        prefix = f'operation-{index:04d}'
        records = {suffix:_read(journal/f'{prefix}.{suffix}.json', MAX_EVENT)
                   for suffix in ('prepared','dispatched','observed','verified','authority')}
        intent, observed, done, authority = (records[k] for k in ('prepared','observed','verified','authority'))
        if (intent.get('operation_id') != prefix or intent.get('expected_context') != context
                or any(intent.get(k) != v for k,v in binding.items())
                or any(records['dispatched'].get(k) != v or done.get(k) != v for k,v in intent.items())
                or done.get('status') != 'verified' or done.get('value') != observed.get('value')
                or done.get('readback') != observed.get('snapshot')
                or previous is not None and previous != intent.get('preflight')
                or authority.get('operation_id') != prefix or authority.get('job_id') != job.name
                or authority.get('plan_sha256') != digest or authority.get('journal_directory') != str(journal)
                or authority.get('expected_context') != context):
            raise ValueError('recovered capture native operation chain is incomplete')
        previous = done['readback']; key = (intent.get('tool'), intent.get('action'))
        if key == ('project_manager', 'export_recovery_project'): counts['grade'] += 1
        elif key == ('timeline', 'export'):
            counts['clock'] += 1; clock_indices.append(index)
            output = done.get('artifact', {}); path = Path(output.get('path', ''))
            if (not path.is_relative_to(job/'live-source-clock-evidence') or path.resolve(strict=True) != path
                    or output.get('format') != 'fcpxml' or _sha(path) != output.get('sha256')):
                raise ValueError('recovered clock operation has no bound native export')
        elif key == ('timeline', 'capture_frame'): counts['frame'] += 1
        elif key == ('resolve_control', 'open_page'): counts['page'] += 1
        else: raise ValueError('recovered capture journal has an unrelated operation')
        if key == ('timeline', 'capture_frame'):
            output = done.get('artifact', {}).get('output', {})
            index_in_frames = counts['frame'] - 1
            frame = frames[index_in_frames]; candidate = receipt['review_candidates'][index_in_frames // 3]
            params = intent['params']
            if (anchors.get(output.get('path')) != output.get('sha256')
                    or output.get('path') != frame.get('path') or params.get('path') != frame.get('path')
                    or params.get('record_frame') != frame.get('record_frame')
                    or frame.get('cut_index') != index_in_frames // 3 + 1
                    or params.get('timeline_item_id') != candidate.get('timeline_item_id')
                    or done.get('readback') != intent.get('preflight')):
                raise ValueError('recovered native frame is outside the guarded result')
            frame_paths.append(output['path'])
        if key in {('timeline', 'export'), ('project_manager', 'export_recovery_project')} and done.get('readback') != intent.get('preflight'):
            raise ValueError('recovered export changed the observed native state')
        if index == 1 and (key != ('project_manager', 'export_recovery_project')
                or done.get('artifact', {}).get('grade_proof_sha256') != _sha(journal/'checkpoint-proof.json')):
            raise ValueError('recovered capture has no initial grade checkpoint')
        if index == count and (key != ('project_manager', 'export_recovery_project')
                or done.get('artifact', {}).get('grade_proof_sha256') != _sha(journal/'after-capture-grade-proof.json')):
            raise ValueError('recovered capture has no final grade checkpoint')
    if (counts != {'grade':2, 'clock':3, 'frame':len(frames), 'page':counts['page']}
            or counts['page'] not in (0,2) or len(set(frame_paths)) != len(frames)
            or set(frame_paths) != set(anchors) or clock_indices[0] != 2
            or clock_indices[-1] != count - 1):
        raise ValueError('recovered capture operation coverage changed')
    return {'journal_directory':str(journal), 'receipt_path':str(receipt_path),
            'frame_count':len(frames), 'picture_approved':False}


def bind_recovered_capture_for_review(job, digest):
    """Bind a closed recovered capture for a later, separately guarded review.

    This verifies bytes and native capture provenance, not what the frames show.
    It neither publishes a review nor grants picture approval.
    """
    job = Path(job)
    pointer_path = job / 'preview-current.json'
    pointer = _read(pointer_path, MAX_EVENT)
    proof = validate_recovered_capture_publication(job, digest, pointer)
    receipt_path = Path(proof['receipt_path'])
    receipt = _read(receipt_path, MAX_EVENT)
    frames = receipt.get('frames')
    if (proof.get('picture_approved') is not False or not isinstance(frames, list)
            or len(frames) != proof.get('frame_count')):
        raise ValueError('recovered review capture does not cover the validated frames')
    anchors = {str(pointer_path): _sha(pointer_path), str(receipt_path): _sha(receipt_path)}
    for frame in frames:
        path = Path(frame['path'])
        if (path.parent != receipt_path.parent / 'frames' or path.resolve(strict=True) != path
                or str(path) in anchors):
            raise ValueError('recovered review frame path is outside the bound capture')
        anchors[str(path)] = _sha(path)
    if (validate_recovered_capture_publication(job, digest, _read(pointer_path, MAX_EVENT)) != proof
            or any(_sha(Path(name)) != sha for name, sha in anchors.items())):
        raise ValueError('recovered capture changed while binding review inputs')
    return {'format': 'montage-recovered-review-capture-binding-1', 'job_id': job.name,
            'plan_sha256': digest, 'capture_proof': proof, 'anchors': anchors,
            'picture_approved': False}


def check_recovered_capture_for_review(job, digest, binding):
    """Reject changed capture evidence at a later review boundary."""
    if (not isinstance(binding, dict) or binding.get('picture_approved') is not False
            or binding.get('format') != 'montage-recovered-review-capture-binding-1'):
        raise ValueError('recovered review binding is invalid')
    if bind_recovered_capture_for_review(job, digest) != binding:
        raise ValueError('recovered capture changed during picture review')


def validate_recovered_review_observations(capture, checked, receipt):
    """Bind each explicit geometry and color observation to its captured frame."""
    frames = capture.get('frames'); candidates = checked.get('candidates'); items = receipt.get('timeline_items')
    method = checked.get('review_method')
    if (not isinstance(frames, list) or not isinstance(candidates, list) or not isinstance(items, list)
            or len(candidates) != len(items) or len(frames) != 3 * len(items)
            or method not in {'explicit_frame_observations', 'explicitly_adopted_ai_observations'}
            or checked.get('source_color_review') != method):
        raise ValueError('recovered review observation coverage is incomplete')
    flags = ('orientation_correct', 'mirror_checked', 'framing_acceptable', 'color_acceptable')
    seen = set()
    for index, (candidate, item) in enumerate(zip(candidates, items), 1):
        rows = frames[(index - 1) * 3:index * 3]
        expected = [{'absolute_path': row.get('path'), 'record_frame': row.get('record_frame')} for row in rows]
        observations = candidate.get('frame_observations')
        if (candidate.get('timeline_item_id') != item.get('id')
                or any(row.get('cut_index') != index for row in rows)
                or candidate.get('frames') != expected or not isinstance(observations, list)
                or len(observations) != 3):
            raise ValueError('recovered review frame identities differ from capture')
        for row, observation in zip(rows, observations):
            if (not isinstance(observation, dict) or set(observation) != {'path', 'observation', *flags}
                    or observation['path'] != row.get('path') or observation['path'] in seen
                    or any(observation[flag] is not True for flag in flags)
                    or not isinstance(observation['observation'], str)
                    or not observation['observation'].strip() or len(observation['observation']) > 2000):
                raise ValueError('recovered review needs a complete explicit observation for each frame')
            seen.add(observation['path'])


class RecoveredReviewBackend(RecoveredSourceClockBackend):
    """Prepare a recovered picture review with fresh same-session evidence.

    This attachment cannot publish an approval; the later publication guard
    must independently bind its records and verify the final native state.
    """
    def __init__(self, workspace, plan_path, digest):
        super().__init__(workspace, plan_path, digest)
        self.purpose = 'prepare_recovered_picture_review'
        self.directory = self.job / ('native-official-recovered-review-' + uuid.uuid4().hex)
        from scripts.resolve_color_review_binding import open_color_capture_scope
        self.review_capture_binding,self._capture_read_scope = open_color_capture_scope(self)
        self.final_review_grade_intent = None
        self.final_review_grade_proof = None
        self.expected_review_publication = None

    def _check_anchors(self):
        super()._check_anchors()
        binding = getattr(self, 'review_capture_binding', None)
        if binding is not None:
            from scripts.resolve_color_review_binding import check_color_capture_scope,check_color_capture_for_review
            scope=getattr(self,'_capture_read_scope',None)
            if scope is not None:check_color_capture_scope(self,scope)
            else:check_color_capture_for_review(self.job,self.digest,binding)

    def _check_review_clock(self):
        clock = self.verified_clock_receipt
        if (not isinstance(clock, dict) or set(clock) != {'path', 'sha256'}
                or Path(clock['path']).parent != self.directory or _sha(Path(clock['path'])) != clock['sha256']):
            raise ValueError('recovered review clock receipt changed')
        evidence = _read(Path(clock['path']), MAX_EVENT)
        if (evidence.get('format') != 'montage-recovered-source-clock-1'
                or evidence.get('job_id') != self.job.name or evidence.get('plan_sha256') != self.digest
                or evidence.get('timeline_id') != self.work_id or evidence.get('picture_approved') is not False
                or evidence.get('grade_checkpoint_sha256') != self.grade_proof['checkpoint_sha256']
                or len(evidence.get('ranges', [])) != len(self.receipt['shots'])
                or _sha(Path(evidence['clock']['xml_path'])) != evidence['clock']['xml_sha256']):
            raise ValueError('recovered review clock is not bound to its grade and timeline')

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if ((tool, action) == ('project_manager', 'export_recovery_project')
                and self.final_review_grade_intent is not None):
            self._check_fresh_grade(); self._check_review_clock(); self._check_anchors(); self._assert_live(snapshot)
            target = self.directory / 'AfterReviewGradeReadback.drp'
            if (parent_export or snapshot != self.metadata or params != self.final_review_grade_intent
                    or self.final_review_grade_proof is not None or not 1 <= self.clock_exports <= 3
                    or target.resolve() != target or os.path.lexists(target)
                    or params != {'name': self.receipt['project']['name'], 'path': str(target),
                                  'expected_project_id': self.owned_project_id}):
                raise ValueError('final review grade export is outside its one bound review')
            for name, stamp in self.source_stamps.items():
                s = Path(name).stat()
                if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) != stamp:
                    raise ValueError('source changed before final review grade verification')
            return
        return super()._validate(tool, action, params, snapshot, parent_export=parent_export)

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        if ((tool, action) == ('project_manager', 'export_recovery_project')
                and self.final_review_grade_intent is not None):
            self._check_fresh_grade(); self._check_review_clock()
            artifact, proof = self._verify_grade_export(tool, action, params, value, before, after,
                                                         proof_name='after-review-grade-proof.json')
            self.final_review_grade_proof = proof
            return artifact
        return super()._verify(tool, action, params, value, before, after, parent_export=parent_export)

    async def prepare_review(self):
        if (self.context != self.expected_context or self.metadata is None
                or self.lease is None or self.unknown or self.sequence != 0):
            raise ValueError('recovered review needs a fresh, current native lease')
        self._assert_live(self.metadata); self._check_anchors()
        await self.export_grade_checkpoint()
        clock = await self.verify_source_clock()
        self._check_fresh_grade(); self._check_anchors(); self._assert_live(self.metadata)
        if (clock.get('status') != 'recovered_source_clock_verified'
                or self.verified_clock_receipt is None):
            raise ValueError('recovered review source clock is not verified')
        self._check_review_clock()
        return {'status': 'recovered_review_inputs_verified', 'picture_approved': False,
                'grade_checkpoint_sha256': self.grade_proof['checkpoint_sha256'],
                'source_clock': dict(self.verified_clock_receipt),
                'capture_binding': copy.deepcopy(self.review_capture_binding)}

    async def verify_final_review_grade(self):
        self._check_fresh_grade(); self._check_review_clock(); self._check_anchors()
        if self.metadata is None or self.final_review_grade_intent is not None:
            raise ValueError('final review grade can only be requested once')
        self._assert_live(self.metadata)
        self.final_review_grade_intent = {'name': self.receipt['project']['name'],
            'path': str(self.directory / 'AfterReviewGradeReadback.drp'),
            'expected_project_id': self.owned_project_id}
        await OfficialProductionBackend._write(self, 'project_manager', 'export_recovery_project',
                                                self.final_review_grade_intent)
        if not isinstance(self.final_review_grade_proof, dict) or self.final_review_grade_proof.get('all_grade_bodies_match') is not True:
            raise ValueError('final review grade has no verified checkpoint proof')
        return {'status': 'final_review_grade_verified', 'picture_approved': False,
                'checkpoint_sha256': self.final_review_grade_proof['checkpoint_sha256']}

    async def before_review_publish(self, path, checked):
        """Prepare a review receipt only after its complete local evidence closes."""
        path = Path(path)
        if (path.parent != self.job or not re.fullmatch(r'picture-check-[0-9a-f]{32}\.json', path.name)
                or os.path.lexists(path) or self.expected_review_publication is not None
                or checked.get('plan_sha256') != self.digest or checked.get('timeline_id') != self.work_id
                or checked.get('status') != 'repaired_frames_verified'
                or checked.get('candidate_count') != len(self.receipt['shots'])
                or len(checked.get('candidates', [])) != len(self.receipt['shots'])):
            raise ValueError('recovered review publication is outside its bound task')
        capture_path = Path(self.review_capture_binding['capture_proof']['receipt_path'])
        validate_recovered_review_observations(_read(capture_path, MAX_EVENT), checked, self.receipt)
        self._check_fresh_grade(); self._check_review_clock(); self._check_anchors()
        current = await self._snapshot(); self._assert_live(current)
        if current != self.metadata:
            raise ValueError('recovered picture changed before review publication')
        await self.verify_final_review_grade()
        current = await self._snapshot(); self._assert_live(current)
        if current != self.metadata or not 3 <= self.sequence <= 5:
            raise ValueError('recovered review native state or operation count changed')
        expected_records = {f'operation-{i:04d}.{suffix}.json' for i in range(1, self.sequence + 1)
                            for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
        if {p.name for p in self.directory.glob('operation-*.json')} != expected_records:
            raise ValueError('recovered review operation inventory is incomplete or has extra records')
        ledger = {}; previous = None; counts = {'grade': 0, 'clock': 0}; grade_proof_hashes = {}
        for index in range(1, self.sequence + 1):
            prefix = f'operation-{index:04d}'
            records = {}
            for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority'):
                record_path = self.directory / f'{prefix}.{suffix}.json'
                records[suffix] = _read(record_path, MAX_EVENT)
                ledger[str(record_path)] = _sha(record_path)
            intent = records['prepared']; done = records['verified']; observed = records['observed']
            authority = records['authority']; key = (intent.get('tool'), intent.get('action'))
            if (intent.get('operation_id') != prefix or intent.get('expected_context') != self.expected_context
                    or any(intent.get(k) != v for k, v in self.binding.items())
                    or any(records['dispatched'].get(k) != v or done.get(k) != v for k, v in intent.items())
                    or done.get('status') != 'verified' or done.get('value') != observed.get('value')
                    or done.get('readback') != observed.get('snapshot') or done.get('readback') != intent.get('preflight')
                    or previous is not None and previous != intent.get('preflight')
                    or authority.get('operation_id') != prefix or authority.get('job_id') != self.job.name
                    or authority.get('plan_sha256') != self.digest or authority.get('journal_directory') != str(self.directory)):
                raise ValueError('recovered review native operation chain is incomplete')
            previous = done['readback']; artifact = done.get('artifact') or {}
            if key == ('project_manager', 'export_recovery_project'):
                counts['grade'] += 1
                expected = self.directory / ('CurrentGradeReadback.drp' if index == 1 else 'AfterReviewGradeReadback.drp')
                if (index not in (1, self.sequence) or Path(artifact.get('path', '')) != expected
                        or _sha(expected) != artifact.get('sha256')):
                    raise ValueError('recovered review grade checkpoint changed')
                grade_proof_hashes[index] = artifact.get('grade_proof_sha256')
            elif key == ('timeline', 'export'):
                counts['clock'] += 1; artifact_path = Path(artifact.get('path', ''))
                if (not artifact_path.is_relative_to(self.job / 'live-source-clock-evidence')
                        or artifact_path.resolve(strict=True) != artifact_path or artifact.get('format') != 'fcpxml'
                        or _sha(artifact_path) != artifact.get('sha256')):
                    raise ValueError('recovered review clock artifact changed')
            else:
                raise ValueError('recovered review includes an unrelated native operation')
            ledger[str(artifact['path'])] = artifact['sha256']
        if counts != {'grade': 2, 'clock': self.clock_exports} or previous != current:
            raise ValueError('recovered review grade or clock scope is incomplete')
        for index, name, expected_proof in ((1, 'checkpoint-proof.json', self.grade_proof),
                                             (self.sequence, 'after-review-grade-proof.json', self.final_review_grade_proof)):
            proof_path = self.directory / name
            digest = _sha(proof_path)
            if (digest != grade_proof_hashes.get(index)
                    or canonical(_read(proof_path, MAX_EVENT)) != canonical(expected_proof)):
                raise ValueError('recovered review grade proof changed')
            ledger[str(proof_path)] = digest
        self._check_anchors(); self._check_review_clock(); self._check_fresh_grade()
        proof = {'format': 'montage-recovered-picture-review-1', 'journal_directory': str(self.directory),
                 'capture_receipt_sha256': self.review_capture_binding['anchors'][self.review_capture_binding['capture_proof']['receipt_path']]}
        self.expected_review_publication = {**copy.deepcopy(checked), 'official_review': proof}
        _event(self.directory / 'publication.prepared.json', {'receipt_path': str(path),
            'checked': self.expected_review_publication, 'capture_binding': self.review_capture_binding,
            'source_anchors_sha256': hashlib.sha256(canonical(self.anchors)).hexdigest(),
            'source_clock_receipt': dict(self.verified_clock_receipt),
            'native_ledger': ledger, 'native_snapshot': current, 'plan_sha256': self.digest})
        return proof

    async def verify_review_publication(self, result):
        """Close a written receipt only while all guarded inputs are unchanged."""
        if not isinstance(result, dict) or set(result) != {'status', 'receipt_path', 'final_film'}:
            raise ValueError('recovered review result is malformed')
        path = Path(result['receipt_path']); pointer = self.job / 'picture-check-current.json'
        if (path.parent != self.job or path.resolve(strict=True) != path
                or not re.fullmatch(r'picture-check-[0-9a-f]{32}\.json', path.name)
                or result != {'status': 'picture_checked', 'receipt_path': str(path), 'final_film': False}
                or self.expected_review_publication is None):
            raise ValueError('recovered review result is outside its guarded task')
        self._check_fresh_grade(); self._check_review_clock(); self._check_anchors()
        prepared_path = self.directory / 'publication.prepared.json'
        prepared = _read(prepared_path, MAX_EVENT); checked = _read(path, MAX_EVENT)
        if (checked != self.expected_review_publication or prepared.get('checked') != checked
                or prepared.get('receipt_path') != str(path) or prepared.get('plan_sha256') != self.digest
                or prepared.get('capture_binding') != self.review_capture_binding
                or prepared.get('source_clock_receipt') != self.verified_clock_receipt
                or prepared.get('source_anchors_sha256') != hashlib.sha256(canonical(self.anchors)).hexdigest()
                or _read(pointer) != {'plan_sha256': self.digest, 'receipt_path': str(path)}):
            raise ValueError('recovered review receipt or pointer differs from prepared evidence')
        ledger = prepared.get('native_ledger')
        if (not isinstance(ledger, dict) or not ledger or len(ledger) > 64
                or any(_sha(Path(name)) != sha for name, sha in ledger.items())):
            raise ValueError('recovered review operation evidence changed before closure')
        current = await self._snapshot(); self._assert_live(current)
        if current != self.metadata or current != prepared.get('native_snapshot'):
            raise ValueError('recovered picture changed before review closure')
        self._check_anchors(); self._check_review_clock(); self._check_fresh_grade()
        _event(self.directory / 'publication.verified.json', {'status': 'verified',
            'receipt_path': str(path), 'receipt_sha256': _sha(path), 'pointer_sha256': _sha(pointer),
            'prepared_sha256': _sha(prepared_path), 'final_film': False})


def validate_published_recovered_review(workspace, plan_path, digest, path, checked, *, _lease=None):
    """Independently accept only a closed recovered review and its full ledger."""
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    backend = RecoveredGradeCheckpointBackend(workspace, plan_path, digest, _lease=_lease)
    backend._bind_environment()
    job = backend.job; path = Path(path); proof = checked.get('official_review')
    if (path.parent != job or path.resolve(strict=True) != path
            or not re.fullmatch(r'picture-check-[0-9a-f]{32}\.json', path.name)
            or _read(path, MAX_EVENT) != checked or not isinstance(proof, dict)
            or set(proof) != {'format', 'journal_directory', 'capture_receipt_sha256'}
            or proof['format'] != 'montage-recovered-picture-review-1'):
        raise ValueError('recovered review receipt or proof is invalid')
    journal = Path(proof['journal_directory'])
    if (journal.parent != job or journal.resolve(strict=True) != journal
            or not re.fullmatch(r'native-official-recovered-review-[0-9a-f]{32}', journal.name)):
        raise ValueError('recovered review journal is outside its task')
    binding = _read(journal / 'binding.json'); retired = _read(journal / 'retired-authority.json')
    outcome = _read(journal / 'business-result.json', MAX_EVENT)
    prepared_path = journal / 'publication.prepared.json'
    prepared = _read(prepared_path, MAX_EVENT); verified = _read(journal / 'publication.verified.json')
    pointer_path = job / 'picture-check-current.json'; count = outcome.get('native_operations')
    if (binding.get('backend') != OFFICIAL or binding.get('purpose') != 'prepare_recovered_picture_review'
            or binding.get('job_id') != job.name or binding.get('plan_sha256') != digest
            or retired.get('job_id') != job.name or retired.get('plan_sha256') != digest
            or retired.get('journal_directory') != str(journal) or list(journal.glob('*.unknown.json'))
            or outcome.get('status') != 'picture_checked' or outcome.get('plan_sha256') != digest
            or outcome.get('result') != {'status': 'picture_checked', 'receipt_path': str(path), 'final_film': False}
            or type(count) is not int or not 3 <= count <= 5
            or prepared.get('checked') != checked or prepared.get('receipt_path') != str(path)
            or prepared.get('plan_sha256') != digest
            or prepared.get('source_anchors_sha256') != hashlib.sha256(canonical(backend.anchors)).hexdigest()
            or verified.get('status') != 'verified' or verified.get('receipt_path') != str(path)
            or verified.get('receipt_sha256') != _sha(path) or verified.get('pointer_sha256') != _sha(pointer_path)
            or verified.get('prepared_sha256') != _sha(prepared_path) or verified.get('final_film') is not False
            or _read(pointer_path) != {'plan_sha256': digest, 'receipt_path': str(path)}):
        raise ValueError('recovered review publication is not closed and task-bound')
    capture_binding = prepared.get('capture_binding')
    from scripts.resolve_color_review_binding import check_color_capture_for_review
    check_color_capture_for_review(job,digest,capture_binding,_lease=_lease)
    if (capture_binding['capture_proof']['receipt_path'] not in capture_binding['anchors']
            or proof['capture_receipt_sha256'] != capture_binding['anchors'][capture_binding['capture_proof']['receipt_path']]):
        raise ValueError('recovered review refers to a different capture')
    validate_recovered_review_observations(_read(Path(capture_binding['capture_proof']['receipt_path']), MAX_EVENT),
                                           checked, backend.receipt)
    expected_records = {f'operation-{i:04d}.{suffix}.json' for i in range(1, count + 1)
                        for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
    if {p.name for p in journal.glob('operation-*.json')} != expected_records:
        raise ValueError('recovered review native operation inventory is incomplete or has extra records')
    ledger = prepared.get('native_ledger')
    if not isinstance(ledger, dict) or len(ledger) > 64:
        raise ValueError('recovered review ledger is invalid')
    expected_paths = set(); previous = None; grade_records = {}; clock_artifacts = set()
    for index in range(1, count + 1):
        prefix = f'operation-{index:04d}'; records = {}
        for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority'):
            record_path = journal / f'{prefix}.{suffix}.json'; expected_paths.add(str(record_path))
            if ledger.get(str(record_path)) != _sha(record_path):
                raise ValueError('recovered review ledger record changed')
            records[suffix] = _read(record_path, MAX_EVENT)
        intent, done, observed, authority = (records[k] for k in ('prepared', 'verified', 'observed', 'authority'))
        if (intent.get('operation_id') != prefix or intent.get('expected_context') != backend.expected_context
                or any(intent.get(k) != v for k, v in binding.items())
                or any(records['dispatched'].get(k) != v or done.get(k) != v for k, v in intent.items())
                or done.get('status') != 'verified' or done.get('value') != observed.get('value')
                or done.get('readback') != observed.get('snapshot') or done.get('readback') != intent.get('preflight')
                or previous is not None and previous != intent.get('preflight')
                or authority.get('operation_id') != prefix or authority.get('job_id') != job.name
                or authority.get('plan_sha256') != digest or authority.get('journal_directory') != str(journal)):
            raise ValueError('recovered review native chain is inconsistent')
        backend._assert_live(done['readback']); previous = done['readback']
        artifact = done.get('artifact') or {}; artifact_path = Path(artifact.get('path', ''))
        key = intent.get('tool'), intent.get('action')
        if key == ('project_manager', 'export_recovery_project') and index in (1, count):
            name = 'CurrentGradeReadback.drp' if index == 1 else 'AfterReviewGradeReadback.drp'
            if artifact_path != journal / name: raise ValueError('recovered review grade path changed')
            grade_records[index] = artifact
        elif key == ('timeline', 'export') and 1 < index < count:
            if (not artifact_path.is_relative_to(job / 'live-source-clock-evidence')
                    or artifact.get('format') != 'fcpxml'):
                raise ValueError('recovered review clock path changed')
            clock_artifacts.add(str(artifact_path))
        else: raise ValueError('recovered review includes an unrelated native operation')
        if artifact_path.resolve(strict=True) != artifact_path or ledger.get(str(artifact_path)) != _sha(artifact_path) or ledger[str(artifact_path)] != artifact.get('sha256'):
            raise ValueError('recovered review native artifact changed')
        expected_paths.add(str(artifact_path))
    if len(grade_records) != 2 or not clock_artifacts or previous != prepared.get('native_snapshot'):
        raise ValueError('recovered review grade or clock coverage is incomplete')
    for index, name in ((1, 'checkpoint-proof.json'), (count, 'after-review-grade-proof.json')):
        grade = grade_records[index]; proof_path = journal / name; expected_paths.add(str(proof_path))
        if ledger.get(str(proof_path)) != _sha(proof_path) or grade.get('grade_proof_sha256') != ledger[str(proof_path)]:
            raise ValueError('recovered review grade proof changed')
        saved = _read(proof_path, MAX_EVENT)
        fresh = verify_color_checkpoint(Path(workspace), checkpoint={'path': grade['path'], 'sha256': grade['sha256']}, **backend.grade_inputs)
        without_stamps = lambda p: {k: v for k, v in p.items() if k != 'input_stamps'}
        if (fresh.get('all_grade_bodies_match') is not True
                or canonical(without_stamps(saved)) != canonical(without_stamps(fresh))):
            raise ValueError('recovered review grade proof no longer matches its inputs')
    clock = prepared.get('source_clock_receipt')
    if not isinstance(clock, dict) or set(clock) != {'path', 'sha256'}:
        raise ValueError('recovered review source-clock receipt missing')
    clock_path = Path(clock['path'])
    if (clock_path.parent != journal or clock_path.resolve(strict=True) != clock_path
            or _sha(clock_path) != clock['sha256']):
        raise ValueError('recovered review source-clock receipt changed')
    clock_proof = _read(clock_path, MAX_EVENT)
    if (clock_proof.get('format') != 'montage-recovered-source-clock-1'
            or clock_proof.get('job_id') != job.name or clock_proof.get('plan_sha256') != digest
            or clock_proof.get('timeline_id') != backend.work_id or clock_proof.get('picture_approved') is not False
            or clock_proof.get('grade_checkpoint_sha256') != grade_records[1]['sha256']
            or len(clock_proof.get('ranges', [])) != len(backend.receipt['shots'])
            or clock_proof.get('clock', {}).get('xml_path') not in clock_artifacts
            or clock_proof['clock']['xml_sha256'] != ledger[clock_proof['clock']['xml_path']]):
        raise ValueError('recovered review source clock does not match its operation chain')
    if set(ledger) != expected_paths:
        raise ValueError('recovered review ledger contains missing or unrelated evidence')
    backend._check_anchors()
    if _lease is not None:
        from scripts.resolve_color_lineage import validate_color_read_lease
        validate_color_read_lease(_lease,workspace,job.name,digest,context=backend.expected_context)
    return verified


async def commit_recovered_picture(workspace, params):
    """Private recovered review seam; public routing requires separate acceptance."""
    from scripts.resolve_internal_transport import execute_business_with_call
    from scripts.resolve_official_actions import OfficialActions
    plan_path = params['plan_path']; digest = params['plan_sha256']
    async with RecoveredReviewBackend(workspace, plan_path, digest) as backend:
        identity = await OfficialActions(backend.client)('connection', 'context')
        context = {k: identity['identity'][k] for k in ('project_id', 'timeline_id')}
        if (identity.get('database_type') != 'Disk' or not identity.get('resolve_version', '').startswith('21.1.')
                or context != backend.expected_context):
            raise ValueError('recovered review requires the current local project and child timeline')
        backend.context = context
        snapshot = await backend._snapshot(); backend._assert_live(snapshot); backend.metadata = snapshot
        await backend.prepare_review()
        result = await execute_business_with_call(backend, Path(workspace), 'commit_picture_review', params,
                                                  picture_review_guard=backend.before_review_publish)
        await backend.verify_review_publication(result)
        _event(backend.directory / 'business-result.json', {'status': 'picture_checked', 'result': result,
            'plan_sha256': digest, 'native_operations': backend.sequence, 'final_film': False})
    if not (backend.directory / 'retired-authority.json').is_file():
        raise ValueError('recovered review did not retire its native session')
    path = Path(result['receipt_path'])
    validate_published_recovered_review(workspace, plan_path, digest, path, _read(path, MAX_EVENT))
    return result


async def inspect_recovered_timeline(workspace, plan_path, digest):
    """Inspect the bound child using a fresh grade and source-clock session."""
    from scripts.resolve_internal_transport import execute_business_with_call
    from scripts.resolve_official_actions import OfficialActions
    backend = RecoveredSourceClockBackend(workspace, plan_path, digest)
    backend.purpose = 'inspect_recovered_child'
    async with backend:
        identity = await OfficialActions(backend.client)('connection', 'context')
        context = {k: identity['identity'][k] for k in ('project_id', 'timeline_id')}
        if (identity.get('database_type') != 'Disk' or not identity.get('resolve_version', '').startswith('21.1.')
                or context != backend.expected_context):
            raise ValueError('recovered inspection requires the current local project and child timeline')
        backend.context = context
        snapshot = await backend._snapshot(); backend._assert_live(snapshot); backend.metadata = snapshot
        await backend.export_grade_checkpoint()
        await backend.verify_source_clock()
        result = await execute_business_with_call(backend, Path(workspace), 'inspect_live',
                                                  {'plan_path': plan_path, 'plan_sha256': digest})
        backend._check_fresh_grade(); backend._check_anchors()
        snapshot = await backend._snapshot(); backend._assert_live(snapshot)
        if snapshot != backend.metadata:
            raise ValueError('recovered child changed during inspection')
        _event(backend.directory / 'business-result.json', {'status': 'recovered_live_inspected',
            'result': result, 'plan_sha256': digest, 'native_operations': backend.sequence,
            'grade_checkpoint_sha256': backend.grade_proof['checkpoint_sha256'],
            'source_clock': backend.verified_clock_receipt, 'picture_approved': False, 'final_film': False})
    if not (backend.directory / 'retired-authority.json').is_file():
        raise ValueError('recovered inspection did not retire its native session')
    return result
