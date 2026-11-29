"""Attach an accepted official assembly without replaying its first execution.

Only current-duplicate inspection and exact FCPXML proof are admitted here.
Fresh assembly, failed assembly and derived color/effects tasks remain distinct.
"""
from __future__ import annotations

import hashlib
import copy
import os
from pathlib import Path
import re
import sys
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import host_instance, OFFICIAL_NATIVE_SESSION
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY, OfficialProtocolError
from scripts.resolve_production_backend import OfficialProductionBackend, _event, _sha, MAX_EVENT, _native_context
from scripts.resolve_production_actions import ProductionActionError, compile_production_action
from scripts.resolve_task_backend import _read, PIN, OFFICIAL


READ_ACTIONS = frozenset({('project_manager', 'get_current'), ('timeline', 'get_current'),
    ('timeline', 'get_setting'), ('timeline', 'get_items'), ('timeline', 'probe_timeline_structure'),
    ('media_pool', 'phase18a_inventory_snapshot'),
    *(('timeline_item', action) for action in ('get_unique_id', 'get_source_start_frame',
        'get_source_end_frame', 'get_right_offset', 'get_transform', 'get_crop'))})


class OfficialTimelineBackend(OfficialProductionBackend):
    def __init__(self, workspace, plan_path, digest, *, purpose='inspect_live'):
        if purpose != 'inspect_live':
            raise ProductionActionError('completed-task official capability not yet accepted')
        super().__init__(workspace, plan_path, digest)
        self.purpose = purpose
        self.assembly = self.directory
        self.directory = self.job / ('native-official-inspection-' + uuid.uuid4().hex)
        self.anchors = {}
        self.receipt = self._anchor_object(self.job / 'resolve-receipt.json')
        if (self.receipt.get('openmontage_plan_sha256') != digest
                or self.receipt.get('status') != 'assembled_pending_audio_render'
                or self.receipt.get('shots') != self.plan['shots']
                or any(key.endswith('_variant') for key in self.receipt)):
            raise ValueError('official attachment requires the exact initial successful assembly receipt')
        self._anchor_object(self.job / PIN)
        self._load_assembly_proof()
        self.source_stamps = {}
        self.metadata = None
        self.failed_read_count = 0

    def _anchor_object(self, path):
        if path.resolve(strict=True) != path or not path.is_relative_to(self.job):
            raise ValueError('assembly evidence must be canonical and remain in its exact task')
        value = _read(path, MAX_EVENT)
        digest = _sha(path)
        # Read/hash must describe the same bytes, including across replacements.
        if value != _read(path, MAX_EVENT) or digest != _sha(path):
            raise ValueError('assembly evidence changed while binding')
        self.anchors[str(path)] = digest
        return value

    def _load_assembly_proof(self):
        if self.assembly.resolve(strict=True) != self.assembly:
            raise ValueError('assembly journal must remain in the original task')
        binding = self._anchor_object(self.assembly / 'binding.json')
        if (binding.get('format') != 'montage-official-production-1'
                or binding.get('backend') != OFFICIAL or binding.get('job_id') != self.job.name
                or binding.get('plan_path') != str(self.plan_path) or binding.get('plan_sha256') != self.digest
                or binding.get('source_bindings_sha256') != hashlib.sha256(canonical(self.sources)).hexdigest()):
            raise ValueError('assembly journal binding differs from the approved plan')
        outcome = self._anchor_object(self.assembly / 'business-result.json')
        retired = self._anchor_object(self.assembly / 'retired-authority.json')
        count = outcome.get('native_operations')
        if (outcome.get('status') != 'assembled_pending_picture_repair'
                or outcome.get('plan_sha256') != self.digest or outcome.get('backend') != OFFICIAL
                or outcome.get('result', {}).get('receipt_path') != str(self.job / 'resolve-receipt.json')
                or type(count) is not int or not 1 <= count <= 64
                or retired.get('job_id') != self.job.name or retired.get('plan_sha256') != self.digest
                or retired.get('journal_directory') != str(self.assembly)
                or list(self.assembly.glob('*.unknown.json'))):
            raise ValueError('assembly is not a closed successful business operation; no replay or attachment')
        expected_files = {f'operation-{index:04d}.{suffix}.json'
            for index in range(1, count+1)
            for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
        actual_files = {p.name for p in self.assembly.glob('operation-*.json')}
        if not expected_files <= actual_files:
            raise ValueError('assembly operation journal is incomplete or has unresolved entries')
        creates, duplicates = [], []
        previous = assembly_project = None
        for index in range(1, count+1):
            prefix = f'operation-{index:04d}'
            records = {suffix: self._anchor_object(self.assembly / f'{prefix}.{suffix}.json')
                for suffix in ('prepared', 'dispatched', 'observed', 'verified', 'authority')}
            prepared, verified, observed = (records[k] for k in ('prepared', 'verified', 'observed'))
            if (prepared.get('operation_id') != prefix or prepared.get('plan_sha256') != self.digest
                    or prepared.get('job_id') != self.job.name
                    or any(records['dispatched'].get(k) != v or verified.get(k) != v for k,v in prepared.items())
                    or verified.get('status') != 'verified' or verified.get('value') != observed.get('value')
                    or verified.get('readback') != observed.get('snapshot')
                    or records['authority'].get('operation_id') != prefix
                    or records['authority'].get('plan_sha256') != self.digest
                    or records['authority'].get('job_id') != self.job.name):
                raise ValueError('assembly operation evidence contradicts its verified readback')
            key = prepared.get('tool'), prepared.get('action')
            if key == ('project_manager', 'safe_project_create'):
                assembly_project = verified['value'].get('project')
            if 'acknowledgement' in verified['value']:
                extra = {suffix: f'{prefix}.{suffix}.json' for suffix in ('dispatch-failed', 'reconciled')}
                expected_files.update(extra.values())
                failure = self._anchor_object(self.assembly / extra['dispatch-failed'])
                reconciled = self._anchor_object(self.assembly / extra['reconciled'])
                before, after = prepared['preflight'], observed['snapshot']
                context = before['context']
                _, _, template = compile_production_action(*key, prepared['params'], context, preflight=before)
                authority = {'format': 'montage-active-native-write-1', 'backend': OFFICIAL, 'job_id': self.job.name,
                             'plan_sha256': self.digest, 'operation_id': prefix, 'journal_directory': str(self.assembly),
                             'expected_context': context}
                if (not assembly_project or before != previous or before['project'] != assembly_project
                        or prepared.get('expected_context') != context or records['authority'] != authority
                        or any(prepared.get(k) != v for k,v in binding.items())
                        or template != prepared.get('template_sha256')
                        or failure != {'failure': failure.get('failure'), 'automatic_write_retry_allowed': False}
                        or reconciled != {'status': 'independently_reconciled', 'operation_id': prefix,
                            'dispatch_failure_sha256': self.anchors[str(self.assembly / extra['dispatch-failed'])],
                            'dispatched_sha256': self.anchors[str(self.assembly / f'{prefix}.dispatched.json')],
                            'second_snapshot': after}):
                    raise ValueError('assembly setup reconciliation does not bind the preceding operation and both readbacks')
                validator = OfficialProductionBackend(self.workspace, str(self.plan_path), self.digest)
                validator.owned_project_id = assembly_project['id']
                validator.context = context
                validator.media = validator._check_inventory(before)
                validator._validate(*key, prepared['params'], before)
                value = validator._assembly_setup_readback_value(*key, prepared['params'], before, after,
                    reconciled['second_snapshot'], failure['failure'], assembly_project['id'])
                if value != verified['value']:
                    raise ValueError('assembly setup reconciliation differs from the verified result')
            if key == ('media_pool', 'create_timeline_from_clips'): creates.append(verified)
            if key == ('timeline', 'duplicate'): duplicates.append(verified)
            previous = observed['snapshot']
        if actual_files != expected_files:
            raise ValueError('assembly operation journal is incomplete or has unresolved entries')
        if len(creates) != 1 or len(duplicates) != 1:
            raise ValueError('assembly does not prove one source timeline and distinct working duplicate')
        self.baseline = verified['readback']
        self.source_baseline = creates[0]['readback']['structure']
        self.expected_context = {'project_id': self.receipt['project']['id'],
            'timeline_id': self.receipt['working_timeline']['id']}
        self.owned_project_id = self.expected_context['project_id']
        self.source_id = self.receipt['source_timeline']['id']
        self.work_id = self.expected_context['timeline_id']
        if (self.owned_project_id == (self.receipt.get('previous_project') or {}).get('id')
                or self.source_id == self.work_id or not self.owned_project_id or not self.work_id or not self.source_id
                or self.baseline.get('context') != self.expected_context
                or self.baseline.get('project') != self.receipt['project']
                or creates[0]['value'].get('id') != self.source_id
                or duplicates[0]['value'].get('id') != self.work_id
                or duplicates[0]['value'].get('source_before') != self.source_baseline
                or duplicates[0]['value'].get('source_after') != self.source_baseline):
            raise ValueError('assembly receipt does not match original native identities/source preservation')
        self.media = self._check_inventory(self.baseline)
        keys = ('id', 'name', 'start', 'end', 'duration')
        rows = self.baseline['structure']['tracks']['video']['tracks'][0]['items']
        native = [dict(zip(keys, (r['timeline_item_id'],r['name'],r['start'],r['end'],r['duration']))) for r in rows]
        if native != [{k:r[k] for k in keys} for r in self.receipt['timeline_items']]:
            raise ValueError('assembly receipt layout contradicts the final verified native observation')
        proof = self.receipt.get('source_clock_validation')
        if self.plan.get('source_index_kind') == 'local_verified':
            from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
            if self.plan.get('source_clock_validation') != SOURCE_CLOCK_POLICY or (proof or {}).get('policy') != SOURCE_CLOCK_POLICY:
                raise ValueError('completed local assembly requires its exact source-clock policy/proof')
        if proof is not None:
            path = Path(proof['xml_path'])
            if path.resolve(strict=True) != path or not path.is_relative_to(self.job) or _sha(path) != proof['xml_sha256']:
                raise ValueError('assembly exact source-clock proof changed')
            self.anchors[str(path)] = proof['xml_sha256']

    def _check_anchors(self):
        if any(_sha(Path(path)) != digest for path,digest in self.anchors.items()):
            raise ValueError('accepted assembly evidence changed; attachment cannot continue')

    def _assert_live(self, snapshot):
        self._check_scope(snapshot)
        if (snapshot.get('rendering') is not False or snapshot['context'] != self.expected_context
                or any(snapshot.get(k) != v for k,v in self.baseline.items() if k != 'rendering')):
            raise ValueError('current native duplicate differs from accepted assembly; no automatic selection or replay')

    def _snapshot_params(self):
        return {'full':True,'inspection':True}

    async def _snapshot(self, *, expected=None, full=None):
        try:
            value, context, _ = await self._script('production','snapshot',self._snapshot_params(),expected=expected)
        except OfficialProtocolError as exc:
            self.failed_read_count += 1
            _event(self.directory/f'read-{self.failed_read_count:04d}.failed.json',{
                'kind':'readonly_snapshot_failure','expected_context':self.context if expected is None else expected,
                'diagnostic':exc.diagnostic,'automatic_write_retry_allowed':False})
            raise
        _native_context(context)
        if (value.get('context') != context or type(value.get('rendering')) is not bool
                or (value.get('project') or {}).get('id') != context['project_id']
                or (value.get('structure') or {}).get('id') != context['timeline_id']
                or not isinstance(value.get('inspection'),dict)):
            raise ValueError('inspection snapshot has no consistent native identity/geometry')
        return value

    async def __aenter__(self):
        from scripts.resolve_internal_transport import client_code_sha256
        self.lease = host_instance(self.workspace)
        self._host_lease = self.lease.__enter__()
        try:
            self._check_anchors()
            self._bind_environment()
            for path, digest in self.sources.items():
                source = Path(path); before = source.stat()
                stamp = lambda s: (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)
                if _sha(source) != digest or stamp(before) != stamp(source.stat()):
                    raise ValueError('source bytes changed before current-duplicate attachment')
                self.source_stamps[path] = stamp(before)
            self.directory.mkdir(mode=0o700)
            self.binding = {'format':'montage-official-timeline-1','backend':OFFICIAL,
                'job_id':self.job.name,'plan_path':str(self.plan_path),'plan_sha256':self.digest,
                'purpose':self.purpose,'client_code_sha256':client_code_sha256(),
                'official_binary_sha256':_sha(OFFICIAL_BINARY),'resolve_version':'21.1',
                'assembly_evidence_sha256':hashlib.sha256(canonical(self.anchors)).hexdigest(),
                'source_bindings_sha256':hashlib.sha256(canonical(self.sources)).hexdigest()}
            _event(self.directory/'binding.json',self.binding)
            self.client = await OfficialMCP().__aenter__()
            _event(self.workspace/'work'/OFFICIAL_NATIVE_SESSION,{
                'format':'montage-official-native-session-1','job_id':self.job.name,
                'plan_sha256':self.digest,'journal_directory':str(self.directory),'owner_pid':os.getpid()})
            from scripts.resolve_internal_instance import _bind_native_session
            _bind_native_session(self)
            return self
        except BaseException:
            failure = sys.exc_info()
            try:
                if self.client: await self.client.close()
            finally:
                self.lease.__exit__(*failure); self.lease = None
            raise

    def _bind_environment(self):
        """Ordinary assembly attachments retain their accepted baseline."""

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if (tool,action) != ('timeline','export') or parent_export:
            raise ProductionActionError('inspection cannot create, append, grade or modify a timeline')
        self._check_anchors()
        self._assert_live(snapshot)
        if self.metadata is None or snapshot != self.metadata:
            raise ValueError('native state or geometry changed after the inspection read')
        for path, stamp in self.source_stamps.items():
            value = Path(path).stat()
            if (value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns) != stamp:
                raise ValueError('source changed during current-duplicate inspection')
        target = Path(params['path'])
        if (target.parent != self.job/'live-source-clock-evidence'
                or target.parent.resolve(strict=True) != target.parent or target.resolve() != target
                or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',target.name)
                or os.path.lexists(target)):
            raise ValueError('inspection exports only a fresh scoped exact source-clock artifact')

    async def __call__(self, tool, action, params=None):
        key = tool,action
        if key == ('resolve_control','launch'):
            if params:
                raise ProductionActionError('inspection connection has no caller-supplied launch options')
            if self.context is None:
                await super().__call__(tool,action,{})
            snapshot = await self._snapshot()
            self._assert_live(snapshot)
            self.metadata = snapshot
            return {'success':True}
        if key not in READ_ACTIONS and key != ('timeline','export'):
            raise ProductionActionError('action is outside the completed-duplicate inspection capability')
        if self.context != self.expected_context:
            raise ValueError('inspection has not verified the current duplicate identity')
        if key == ('timeline','export'):
            return await super().__call__(tool,action,params)
        params = {} if params is None else params
        compile_production_action(tool,action,params,self.context)
        if self.metadata is None:
            raise ValueError('inspection metadata snapshot unavailable')
        snapshot = self.metadata
        structure = snapshot['structure']
        if key == ('project_manager','get_current'): value = snapshot['project']
        elif key == ('timeline','get_current'):
            value = {k:structure[k] for k in ('name','id','start_frame','end_frame','start_timecode')}
        elif key == ('timeline','get_setting'):
            if params['name'] != 'timelineFrameRate':
                raise ProductionActionError('inspection exposes only the verified native timeline frame rate')
            value = {'settings':snapshot['inspection']['timeline_frame_rate']}
        elif key == ('media_pool','phase18a_inventory_snapshot'): value = snapshot['inventory']
        elif key == ('timeline','probe_timeline_structure'):
            value = copy.deepcopy(structure)
            for group in value['tracks'].values():
                for track in group['tracks']:
                    for row in track['items']:
                        row['file_exists'] = row['file_path'] in self.sources and Path(row['file_path']).is_file()
                        row['media_status'] = None
        else:
            kind = params.get('track_type')
            index = params.get('track_index',params.get('index'))
            tracks = structure['tracks'][kind]['tracks']
            matching = [track for track in tracks if track['track_index']==index]
            if len(matching)!=1: raise ValueError('inspection track locator unavailable')
            rows = matching[0]['items']
            if key == ('timeline','get_items'):
                value = {'items':[{'id':r['timeline_item_id'],**{k:r[k] for k in ('name','start','end','duration')}} for r in rows]}
            else:
                if params['item_index']>=len(rows):raise ValueError('inspection item locator unavailable')
                row=rows[params['item_index']]
                fields={'get_unique_id':('id','timeline_item_id'), 'get_source_start_frame':('frame','source_start'),
                    'get_source_end_frame':('frame','native_source_end'), 'get_right_offset':('offset','right_offset')}
                if action in fields:
                    output,source=fields[action];value={output:row[source]}
                else:
                    geometry=snapshot['inspection']['geometry'].get(row['timeline_item_id'])
                    if geometry is None:raise ValueError('inspection item geometry unavailable')
                    value=geometry['transform' if action=='get_transform' else 'crop']
        return copy.deepcopy(value)


async def inspect_official_timeline(workspace, plan_path, digest):
    from scripts.resolve_internal_transport import execute_business_with_call
    async with OfficialTimelineBackend(workspace,plan_path,digest) as backend:
        result = await execute_business_with_call(backend,Path(workspace),'inspect_live',{
            'plan_path':plan_path,'plan_sha256':digest})
        _event(backend.directory/'business-result.json',{'status':'live_inspected','result':result,
            'plan_sha256':digest,'native_operations':backend.sequence,'final_film':False,
            'artifacts':[value['artifact'] for path in sorted(backend.directory.glob('*.verified.json'))
                for value in [_read(path,MAX_EVENT)] if 'artifact' in value]})
        return result
