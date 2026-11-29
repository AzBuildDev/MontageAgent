"""Plan-bound official assembly executor with one local execution authority.

Normal business code runs outside the official sandbox. Its fixed native calls
are serialized and recorded here; raw script/unsafe execution is not an engine
tool. A lost response can only be reconciled by an exact native postcondition.
Writes are never retried.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
import xml.etree.ElementTree as ET
import zipfile

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import host_instance, ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY, tool_result, operation_failure_evidence, OfficialProtocolError
from scripts.resolve_official_actions import compile_action as compile_connection_action
from scripts.resolve_production_actions import ACTION, compile_production_action, ProductionActionError
from scripts.resolve_task_backend import task_backend, OFFICIAL, _plan, _read

MAX_EVENT = 1024 * 1024


def missing_official_write_response(failure):
    if not isinstance(failure, dict):
        return False
    diagnostic = failure.get('diagnostic')
    return (failure.get('kind') == 'official_protocol_error' and isinstance(diagnostic, dict)
            and diagnostic.get('exception_type') is None and diagnostic.get('reported_fixed_assertion') is None
            and (diagnostic.get('reason') == 'sandbox_timeout'
                 and isinstance(diagnostic.get('error_sha256'), str)
                 and re.fullmatch('[0-9a-f]{64}', diagnostic['error_sha256']) is not None
                 or diagnostic.get('reason') == 'official_script_error'
                 and diagnostic.get('error_sha256') == hashlib.sha256(b'').hexdigest()))


def _event(path, value):
    data = canonical(value)
    if len(data) > MAX_EVENT:
        raise ValueError('official operation evidence exceeds bounded event limit')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb', closefd=False) as stream:
            stream.write(data); stream.flush(); os.fsync(fd)
    finally:
        os.close(fd)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha(path):
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError('source/artifact must be a regular file')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
        if identity(opened) != identity(before):
            raise ValueError('file changed while opening')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if identity(os.fstat(fd)) != identity(before) or identity(path.stat()) != identity(before):
            raise ValueError('file changed while hashing')
        return digest
    finally:
        os.close(fd)


def _native_context(value):
    if (not isinstance(value, dict) or set(value) != {'project_id', 'timeline_id'}
            or any(v is not None and (not isinstance(v, str) or not v) for v in value.values())
            or value['project_id'] is None and value['timeline_id'] is not None):
        raise ValueError('official native context is invalid')
    return dict(value)


def _drp_artifact(path, project_id):
    """Verify the exported project's identity without decoding grade blobs."""
    digest = _sha(path)
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > 4096 or sum(row.file_size for row in members) > 128 * 1024 * 1024:
            raise ValueError('native DRP exceeds bounded recovery artifact size')
        if sum(row.filename == 'project.xml' for row in members) != 1 or archive.testzip() is not None:
            raise ValueError('native DRP export CRC or project member invalid')
        with archive.open('project.xml') as stream:
            header = stream.read(8192)
        if b'<!DOCTYPE' in header.upper() or b'<!ENTITY' in header.upper():
            raise ValueError('native DRP project header contains unsupported declarations')
        # Resolve project.xml may contain binary control characters in later
        # FieldsBlob data. Parse only enough header to obtain the actual root.
        parser = ET.XMLPullParser(events=('start',))
        identity = None
        for offset in range(0, len(header), 64):
            parser.feed(header[offset:offset+64])
            events = list(parser.read_events())
            if events:
                root = events[0][1]
                if root.tag == 'SM_Project':
                    identity = root.attrib.get('DbId')
                break
        if not project_id or identity != project_id:
            raise ValueError('native DRP project identity differs from the pinned current project')
    if _sha(path) != digest:
        raise ValueError('native DRP changed during identity verification')
    return {'path': str(path), 'sha256': digest, 'project_id': identity, 'crc_verified': True}


def _items(snapshot):
    structure = snapshot.get('structure') or {}
    return [row for group in structure.get('tracks', {}).values()
            for track in group['tracks'] for row in track['items']]


class OfficialProductionBackend:
    def __init__(self, workspace, plan_path, digest):
        if task_backend(workspace, plan_path, digest)['backend'] != OFFICIAL:
            raise ValueError('official production requires the immutable official task route')
        path, self.plan = _plan(workspace, plan_path, digest)
        self.workspace = Path(workspace)
        self.job = path.parent
        self.plan_path = path
        self.digest = digest
        self.directory = self.job / 'native-official-assembly'
        self.project_name = '_mcp_OpenMontage_' + self.job.name.removeprefix('openmontage-app-')[:16]
        self.source_name = 'OpenMontage Source'
        self.work_name = 'OpenMontage Assembly'
        self.context = None
        self.owned_project_id = None
        self.source_id = self.work_id = None
        self.source_baseline = None
        self.media = {}
        self.sequence = 0
        self.read_retry_sequence = 0
        self.cursor = 1
        self.unknown = False
        self.client = None
        self.lease = None
        self.parent_backup = None
        self.sources = {}
        shots = self.plan.get('shots')
        if not isinstance(shots, list) or not 1 <= len(shots) <= 15:
            raise ValueError('official assembly supports an explicit 1–15 shot plan')
        for shot in shots:
            path, sha = shot.get('source_path'), shot.get('source_sha256')
            if (not isinstance(path, str) or not Path(path).is_absolute() or Path(path).resolve() != Path(path)
                    or not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{64}', sha)):
                raise ValueError('official assembly source requires canonical path and SHA')
            if path in self.sources and self.sources[path] != sha:
                raise ValueError('source path has conflicting plan hashes')
            self.sources[path] = sha

    async def __aenter__(self):
        from scripts.resolve_internal_bootstrap import load_fresh_plan
        from scripts.resolve_internal_transport import client_code_sha256
        self.lease = host_instance(self.workspace)
        self._host_lease = self.lease.__enter__()
        try:
            load_fresh_plan(self.workspace, str(self.plan_path), self.digest)
            if os.path.lexists(self.directory):
                raise ValueError('official assembly already prepared; inspect existing journal without replay')
            self.directory.mkdir(mode=0o700)
            self.binding = {'format': 'montage-official-production-1', 'backend': OFFICIAL,
                'job_id': self.job.name, 'plan_path': str(self.plan_path), 'plan_sha256': self.digest,
                'client_code_sha256': client_code_sha256(),
                'official_binary_sha256': _sha(OFFICIAL_BINARY), 'resolve_version': '21.1',
                'source_bindings_sha256': hashlib.sha256(canonical(self.sources)).hexdigest()}
            _event(self.directory / 'binding.json', self.binding)
            self.client = await OfficialMCP().__aenter__()
            _event(self.workspace / 'work' / OFFICIAL_NATIVE_SESSION, {
                'format': 'montage-official-native-session-1', 'job_id': self.job.name,
                'plan_sha256': self.digest, 'journal_directory': str(self.directory), 'owner_pid': os.getpid()})
            from scripts.resolve_internal_instance import _bind_native_session
            _bind_native_session(self)
            return self
        except BaseException:
            failure = sys.exc_info()
            try:
                if self.client:
                    await self.client.close()
            finally:
                self.lease.__exit__(*failure)
                self.lease = None
            raise

    def _retire_native_authority(self,closing):
        from scripts.resolve_internal_instance import (DELIVERY_RETIREMENT_BLOCKER,
            _closing_native_evidence,_check_closing_native_session,_owned_bytes)
        from scripts.resolve_delivery_restart import _rename_exclusive
        from scripts.resolve_pending_quarantine import _sync
        work=self.workspace/'work';source=work/OFFICIAL_NATIVE_SESSION
        target=self.directory/'retired-authority.json';blocker=work/DELIVERY_RETIREMENT_BLOCKER
        receipt=self.directory/'native-session-retirement.json'
        intent=_closing_native_evidence(closing,self)
        _event(blocker,intent)
        expected=_owned_bytes(blocker)
        try:
            _check_closing_native_session(closing,self)
            _rename_exclusive(source,target);_sync(work);_sync(self.directory)
            _check_closing_native_session(closing,self,retired=True)
            if _owned_bytes(blocker)!=expected:
                raise ValueError('native retirement blocker changed')
            _rename_exclusive(blocker,receipt);_sync(work);_sync(self.directory)
            moved=_owned_bytes(receipt)
            if moved[0]!=expected[0] or moved[1][:7]!=expected[1][:7]:
                raise ValueError('native retirement blocker changed while archiving')
        except BaseException:
            # The session may already have moved. Preserve a durable global
            # barrier even if the moved file was foreign or final fsync failed.
            if not os.path.lexists(blocker):
                if os.path.lexists(receipt):
                    try:
                        _rename_exclusive(receipt,blocker);_sync(work);_sync(self.directory)
                    except FileExistsError:pass
                if not os.path.lexists(blocker):
                    try:_event(blocker,intent)
                    except FileExistsError:pass
            raise

    async def __aexit__(self, *exc):
        from scripts.resolve_internal_instance import (_begin_native_close,
            _check_closing_native_session, _finish_native_close)
        closing=_begin_native_close(self)
        try:
            try:
                if closing is not None:_check_closing_native_session(closing,self)
            finally:
                if self.client:await self.client.close()
            if closing is not None:_check_closing_native_session(closing,self)
            if self.client:
                if self.unknown and callable(getattr(self.client, 'close_evidence', None)):
                    active = self.workspace / 'work' / ACTIVE_NATIVE_WRITE
                    session = self.workspace / 'work' / OFFICIAL_NATIVE_SESSION
                    try:
                        _event(self.directory / 'unknown-client-close.json', {
                            'format': 'montage-official-unknown-client-close-1',
                            'job_id': self.job.name, 'plan_sha256': self.digest,
                            'journal_directory': str(self.directory),
                            'active_authority_sha256': _sha(active) if os.path.lexists(active) else None,
                            'session_authority_sha256': _sha(session) if os.path.lexists(session) else None,
                            'client': self.client.close_evidence(),
                            'operation_outcome': 'unknown', 'automatic_retry_allowed': False})
                    except (OSError, ValueError):
                        # The original uncertainty and pending authority remain
                        # decisive even if supplementary evidence cannot be written.
                        pass
            if not self.unknown and not os.path.lexists(self.workspace / 'work' / ACTIVE_NATIVE_WRITE):
                session = self.workspace / 'work' / OFFICIAL_NATIVE_SESSION
                if closing is None:
                    raise ValueError('official execution authority has no closing pin')
                from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
                if (os.path.lexists(self.workspace/'work'/DELIVERY_RETIREMENT_BLOCKER)
                        or any(self.directory.glob('*.unknown.json'))):
                    raise ValueError('official session has blocked or unknown operations; authority preserved')
                self._retire_native_authority(closing)
        finally:
            try:
                if closing is not None:_finish_native_close(closing)
            finally:
                if self.lease:self.lease.__exit__(*exc)

    async def _script(self, tool, action, params, *, expected=None, preflight=None):
        spec, script, sha = compile_production_action(tool, action, params,
            self.context if expected is None else expected, preflight=preflight)
        retry_record = None
        for attempt in range(2):
            try:
                if (tool, action) == ('project_manager', 'safe_project_create'):
                    # Resolve can create and select the project before the SDK
                    # reports back. Allow a slow project-library round trip
                    # without replaying the mutation on timeout.
                    envelope = await self.client._fixed_script(script, timeout=45)
                elif type(self) is OfficialProductionBackend and (tool, action) == ('media_pool', 'safe_import_media'):
                    envelope = await self.client._fixed_script(script, timeout=30)
                else:
                    envelope = await self.client._fixed_script(script)
                break
            except OfficialProtocolError as error:
                failure = operation_failure_evidence(error)
                empty_error = failure.get('diagnostic') == {'reason':'official_script_error',
                    'exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),
                    'reported_fixed_assertion':None}
                # Only this observed empty application error on a fixed READ
                # may be retried. Writes, transport/protocol failures and every
                # other SDK error retain their existing no-retry behavior.
                if spec.writes or attempt or not empty_error:
                    if retry_record is not None:
                        _event(retry_record.with_suffix('.result.json'), {'status':'read_retry_failed',
                            'failure':failure,'automatic_write_retry_allowed':False})
                    raise
                self.read_retry_sequence = getattr(self, 'read_retry_sequence', 0) + 1
                retry_record = self.directory / ('readonly-retry-%04d' % self.read_retry_sequence)
                _event(retry_record.with_suffix('.failed.json'), {'tool':tool,'action':action,
                    'expected_context':self.context if expected is None else expected,
                    'template_sha256':sha,'failure':failure,'maximum_read_attempts':2,
                    'automatic_write_retry_allowed':False})
                # The SDK has returned two consecutive empty getter replies
                # during timeline assembly before the exact same getter worked.
                await asyncio.sleep(1)
        if (set(envelope) != {'value', 'context'} or not isinstance(envelope['value'], dict)
                or envelope['value'].get('success') is False or 'error' in envelope['value']):
            raise ValueError('official production result is not a clean structured object')
        context = _native_context(envelope['context'])
        if retry_record is not None:
            _event(retry_record.with_suffix('.result.json'), {
                'status':'read_response_returned_requires_caller_validation','actual_context':context,
                'automatic_write_retry_allowed':False})
        return envelope['value'], context, sha

    async def _snapshot(self, *, expected=None, full=None):
        full = self.owned_project_id is not None if full is None else full
        result, context, _ = await self._script('production', 'snapshot', {'full': full}, expected=expected)
        project = result.get('project')
        structure = result.get('structure')
        if (result.get('context') != context
                or type(result.get('rendering')) is not bool
                or (project or {}).get('id') != context['project_id']
                or full and (structure or {}).get('id') != context['timeline_id']):
            raise ValueError('native snapshot context contradicts envelope')
        return result

    def _check_inventory(self, snapshot):
        inventory = snapshot.get('inventory') or {}
        if not isinstance(inventory.get('media_pool_id'), str) or not inventory['media_pool_id']:
            raise ValueError('native media pool identity unavailable')
        rows = inventory.get('clips', [])
        paths, identifiers = set(), set()
        for row in rows:
            path, identifier = row.get('file_path'), row.get('id')
            if (path not in self.sources or path in paths or not isinstance(identifier, str)
                    or not identifier or identifier in identifiers):
                raise ValueError('native media is outside task source bindings or ambiguous')
            if type(row.get('fps')) is bool or not math.isfinite(float(row['fps'])) or float(row['fps']) <= 0:
                raise ValueError('native source FPS invalid')
            frames = row.get('frames')
            if (type(frames) is bool or not math.isfinite(float(frames))
                    or float(frames) != int(frames) or int(frames) <= 0):
                raise ValueError('native source frame count invalid')
            paths.add(path); identifiers.add(identifier)
        return {r['file_path']: dict(r) for r in rows}

    def _check_scope(self, snapshot):
        if self.owned_project_id:
            if snapshot['context']['project_id'] != self.owned_project_id:
                raise ValueError('production project identity changed')
            inventory = self._check_inventory(snapshot)
            if self.media and inventory != self.media:
                raise ValueError('registered native media inventory changed')
            allowed = {self.source_id, self.work_id} - {None}
            if any(row['id'] not in allowed for row in snapshot['timelines']):
                raise ValueError('unregistered timeline appeared inside owned project')

    def _expected_clip(self, shot, record):
        from scripts.direct_v2_resolve import source_frames
        row = self.media[shot['source_path']]
        start, end = source_frames(shot, float(row['fps']))
        return {'media_pool_item_id': row['id'], 'start_frame': start, 'end_frame': end,
                'record_frame': record, 'track_index': 1, 'media_type': 1}

    def _validate_append(self, rows, snapshot, *, initial):
        if len(rows) != 1:
            raise ValueError('assembly appends exactly one verified shot per operation')
        index = 0 if initial else self.cursor
        if index >= len(self.plan['shots']):
            raise ValueError('append would repeat or exceed the approved shot plan')
        structure = snapshot.get('structure') or {}
        record = 0 if initial else structure['end_frame'] - structure['start_frame']
        if rows[0] != self._expected_clip(self.plan['shots'][index], record):
            raise ValueError('append identity/range/position differs from current plan and native media')
        if not initial and self.context['timeline_id'] != self.work_id:
            raise ValueError('positioned append may only target the owned working duplicate')

    def _validate(self, tool, action, params, snapshot, *, parent_export=False):
        if snapshot.get('rendering') is not False:
            raise ValueError('native render is running or unverified; no assembly mutation dispatched')
        key = tool, action
        if key == ('project_manager', 'safe_project_create'):
            if self.owned_project_id is not None or params != {'name': self.project_name}:
                raise ValueError('project creation is limited to the exact fresh task')
            if snapshot['project'] is not None and self.parent_backup is None:
                raise ValueError('parent backup is required before project creation')
            if self.parent_backup and _sha(Path(self.parent_backup['path'])) != self.parent_backup['sha256']:
                raise ValueError('parent backup changed before project creation')
            return
        if key == ('project_manager', 'export_project') and parent_export:
            if (self.owned_project_id is not None or self.parent_backup is not None
                    or params['path'] != str(self.directory / 'parent-before.drp')
                    or params['name'] != snapshot['project']['name'] or os.path.lexists(params['path'])):
                raise ValueError('parent export is restricted to the exact recovery artifact')
            return
        if self.owned_project_id is None:
            raise ValueError('production writes require a project created for this task')
        self._check_scope(snapshot)
        hdr_settings = {}
        if self.plan.get('finishing_intent', {}).get('delivery') == 'dolby_vision':
            from scripts.resolve_official_actions import HDR_PROBE_SETTINGS
            hdr_settings = HDR_PROBE_SETTINGS
        if key == ('project_manager', 'safe_set_project_settings'):
            if snapshot['timelines']:
                raise ValueError('assembly project settings cannot change after timeline creation')
            requested = params['settings']
            fixed = {'colorScienceMode': 'davinciYRGB', 'colorSpaceTimeline': 'Rec.709 Gamma 2.4',
                'colorSpaceOutput': 'Rec.709 Gamma 2.4', 'separateColorSpaceAndGamma': '0',
                'isAutoColorManage': '0', 'hdrMasteringOn': '0', 'hdrDolbyControlsOn': '0',
                'hdr10PlusControlsOn': '0', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}
            if hdr_settings:
                fixed = {**hdr_settings, 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}
                if requested.keys() & hdr_settings.keys():
                    if (len(requested) != 1 or params.get('require_empty_project') is not True
                            or params.get('expected_project_id') != self.owned_project_id or snapshot['inventory']['clips']):
                        raise ValueError('Dolby Vision settings require the exact empty owned project')
                    for name,value in hdr_settings.items():
                        if name in requested:
                            break
                        if snapshot['settings'].get(name) != value:
                            raise ValueError('Dolby Vision settings must follow the verified project setup order')
            if any(v != fixed.get(k) for k,v in requested.items() if k != 'timelineFrameRate'):
                raise ValueError('assembly setting differs from the approved technical target')
            if 'timelineFrameRate' in requested:
                from scripts.direct_v2_resolve import PRODUCTION_FRAME_RATES
                setting = self.plan.get('finishing_intent', {}).get('timeline_frame_rate', 'source')
                if setting not in PRODUCTION_FRAME_RATES:
                    raise ValueError('timeline FPS preference is outside the approved options')
                if setting == 'source':
                    first = self.media[self.plan['shots'][0]['source_path']]
                    setting = str(float(first['fps']))
                if requested['timelineFrameRate'] != setting:
                    raise ValueError('timeline FPS must match the approved plan preference')
            if params.get('expected_project_id', self.owned_project_id) != self.owned_project_id:
                raise ValueError('settings target differs from owned project')
        elif key == ('media_pool', 'safe_import_media'):
            if snapshot['timelines'] or snapshot['inventory']['clips'] or params['paths'] != list(self.sources):
                raise ValueError('source import requires exact approved paths into an empty owned project')
            if any(snapshot['settings'].get(k) != v for k,v in hdr_settings.items()):
                raise ValueError('Dolby Vision sources require the verified PQ project configuration')
            for path, sha in self.sources.items():
                if _sha(Path(path)) != sha:
                    raise ValueError('source bytes differ before native import')
        elif key == ('media_pool', 'create_timeline_from_clips'):
            if snapshot['timelines'] or params['name'] != self.source_name or params['if_exists'] != 'fail':
                raise ValueError('initial timeline must be new source timeline in empty project')
            self._validate_append(params['clip_infos'], snapshot, initial=True)
        elif key == ('media_pool', 'append_to_timeline'):
            self._validate_append(params['clip_infos'], snapshot, initial=False)
        elif key == ('timeline', 'duplicate'):
            if self.context['timeline_id'] != self.source_id or self.work_id or params != {'name': self.work_name}:
                raise ValueError('duplicate requires the exact source and one fresh working copy')
        elif key == ('timeline', 'set_current'):
            matches = [r for r in snapshot['timelines'] if r['index'] == params['index']]
            if len(matches) != 1 or matches[0]['id'] not in {self.source_id, self.work_id} - {None}:
                raise ValueError('timeline selection is outside the two registered task timelines')
        elif key == ('project_manager', 'export_project'):
            if params['name'] != self.project_name or params['path'] != str(self.job / (self.project_name + '.drp')):
                raise ValueError('project export path/name differs from task output')
        elif key == ('timeline', 'export'):
            target = Path(params['path'])
            if (self.context['timeline_id'] != self.work_id or target.parent != self.job
                    or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml', target.name)):
                raise ValueError('FCPXML export requires the exact working copy and source-clock artifact')
        elif key != ('project_manager', 'save'):
            raise ValueError('no production write contract for this action')
        if key in {('project_manager', 'export_project'), ('timeline', 'export')} and os.path.lexists(params['path']):
            raise ValueError('export path already exists; never overwrite or repeat export')

    def _verify_added(self, before, after, params, *, initial, expected_id=None):
        from scripts.openmontage_source_clock import native_rate
        prior, current = _items(before), _items(after)
        previous = {r['timeline_item_id']: r for r in prior}
        latest = {r['timeline_item_id']: r for r in current}
        if not initial and any(latest.get(k) != v for k,v in previous.items()):
            raise ValueError('append changed an existing item')
        added = current if initial else [r for r in current if r['timeline_item_id'] not in previous]
        if len(added) != 1 or len(latest) != len(current):
            raise ValueError('append does not have one unique new native item')
        row, requested = added[0], params['clip_infos'][0]
        media = next(v for v in self.media.values() if v['id'] == requested['media_pool_item_id'])
        fps = float(after['settings']['timelineFrameRate'])
        source_length = requested['end_frame'] - requested['start_frame']
        duration = math.floor(source_length * native_rate(fps) / native_rate(media['fps']))
        if (not isinstance(row['timeline_item_id'], str) or not row['timeline_item_id']
                or expected_id is not None and row['timeline_item_id'] != expected_id
                or row['media_pool_item_id'] != requested['media_pool_item_id']
                or row['start'] != after['structure']['start_frame'] + requested['record_frame']
                or row['end'] != row['start'] + duration or row['duration'] != duration
                or row['track_type'] != 'video' or row['track_index'] != 1):
            raise ValueError('native append ID/media/record range/duration contradicts plan')
        if self.plan.get('source_index_kind') != 'local_verified':
            eof = (requested['end_frame'] == int(media['frames']) and row['native_source_end'] == requested['end_frame']-1
                and row['right_offset'] == 0 and native_rate(fps) == native_rate(media['fps']))
            if row['source_start'] != requested['start_frame'] or row['native_source_end'] != requested['end_frame'] and not eof:
                raise ValueError('native source range contradicts append request')
        # local_verified integer getters are documented projections; the
        # existing exact FCPXML gate remains mandatory before business success.

    def _verify(self, tool, action, params, value, before, after, *, parent_export=False):
        key = tool, action
        if value.get('success') is not True:
            raise ValueError('native mutation has no explicit success acknowledgement')
        if after.get('rendering', False) is not False:
            raise ValueError('native render started during mutation readback')
        if key != ('project_manager', 'safe_project_create') and after['context']['project_id'] != before['context']['project_id']:
            raise ValueError('native project changed during mutation readback')
        if key not in {('project_manager', 'safe_project_create'), ('timeline', 'duplicate'),
                ('timeline', 'set_current'), ('media_pool', 'create_timeline_from_clips')} and after['context'] != before['context']:
            raise ValueError('native timeline changed during mutation readback')
        if key not in {('project_manager', 'safe_project_create'), ('media_pool', 'safe_import_media')}:
            if after['inventory'] != before['inventory']:
                raise ValueError('mutation changed the registered media inventory')
        if key not in {('project_manager', 'safe_project_create'), ('media_pool', 'create_timeline_from_clips'), ('timeline', 'duplicate')}:
            if after['timelines'] != before['timelines']:
                raise ValueError('mutation changed the registered timeline inventory')
        if key == ('project_manager', 'safe_project_create'):
            project = value.get('project')
            if (not isinstance(project, dict) or not isinstance(project.get('id'), str) or not project['id']
                    or project['name'] != self.project_name or after['project'] != project
                    or project['id'] == before['context']['project_id'] or after['timelines']
                    or after['inventory']['clips']):
                raise ValueError('new project did not roundtrip exact independent identity/empty state')
        elif key == ('project_manager', 'safe_set_project_settings'):
            from scripts.openmontage_source_clock import native_rate
            if any((native_rate(after['settings'][k]) != native_rate(v)) if k == 'timelineFrameRate'
                   else str(after['settings'].get(k)) != v for k,v in params['settings'].items()):
                raise ValueError('settings readback contradicts requested values')
            if before['timelines'] != after['timelines'] or before['inventory'] != after['inventory']:
                raise ValueError('settings changed media/timeline boundary')
        elif key == ('media_pool', 'safe_import_media'):
            rows = self._check_inventory(after)
            if set(rows) != set(self.sources) or before['timelines'] != after['timelines']:
                raise ValueError('source import did not roundtrip exact paths and timeline boundary')
            ids = {r['id'] for r in value.get('clips', [])}
            if ids != {r['id'] for r in rows.values()}:
                raise ValueError('import response IDs differ from independent readback')
        elif key == ('media_pool', 'create_timeline_from_clips'):
            rows = after['timelines']
            if (len(rows) != 1 or rows[0]['name'] != self.source_name or rows[0]['id'] != value.get('id')
                    or not isinstance(value.get('id'), str) or not value['id']
                    or after['context']['timeline_id'] != value['id']):
                raise ValueError('source timeline identity did not roundtrip')
            self._verify_added(before, after, params, initial=True)
        elif key == ('timeline', 'duplicate'):
            source = [r for r in after['timelines'] if r['id'] == self.source_id and r['name'] == self.source_name]
            work = [r for r in after['timelines'] if r['name'] == self.work_name and r['id'] == value.get('id')]
            if (len(source) != 1 or len(work) != 1 or len(after['timelines']) != 2
                    or not isinstance(value.get('id'), str) or not value['id'] or value['id'] == self.source_id
                    or value.get('original_id') != self.source_id
                    or value.get('source_before') != self.source_baseline or value.get('source_after') != self.source_baseline
                    or after['context']['timeline_id'] not in {self.source_id, value['id']}):
                raise ValueError('duplicate identity/source preservation did not roundtrip')
        elif key == ('timeline', 'set_current'):
            target = next(r for r in before['timelines'] if r['index'] == params['index'])
            if after['context']['timeline_id'] != target['id'] or after['timelines'] != before['timelines']:
                raise ValueError('timeline selection did not roundtrip exact ID')
        elif key == ('media_pool', 'append_to_timeline'):
            results = value.get('items', [])
            if (value.get('count') != 1 or len(results) != 1
                    or not isinstance(results[0].get('timeline_item_id'), str) or not results[0]['timeline_item_id']):
                raise ValueError('append response count differs')
            self._verify_added(before, after, params, initial=False, expected_id=results[0].get('timeline_item_id'))
        elif key in {('project_manager', 'save'), ('project_manager', 'export_project'), ('timeline', 'export')}:
            if after != before:
                raise ValueError('save/export changed observed native state')
            if 'path' in params:
                output = Path(params['path'])
                if key == ('project_manager', 'export_project'):
                    return _drp_artifact(output, after['context']['project_id'])
                else:
                    xml = output / 'Info.fcpxml' if output.is_dir() else output
                    if xml.resolve() != xml or not xml.is_file() or xml.stat().st_size > 8 * 1024 * 1024:
                        raise ValueError('native source-clock export missing or unbounded')
                    return {'path': str(xml), 'sha256': _sha(xml), 'format': 'fcpxml'}
        else:
            raise ValueError('write has no authoritative production postcondition')

    def _after_verified_action(self, tool, action, params, value, after, artifact, *, parent_export=False):
        key = tool, action
        if key == ('project_manager', 'safe_project_create'):
            self.owned_project_id = after['context']['project_id']
        elif key == ('media_pool', 'safe_import_media'):
            self.media = self._check_inventory(after)
        elif key == ('media_pool', 'create_timeline_from_clips'):
            self.source_id = value['id']; self.source_baseline = after['structure']
        elif key == ('timeline', 'duplicate'):
            self.work_id = value['id']
        elif key == ('media_pool', 'append_to_timeline'):
            self.cursor += 1
        if parent_export:
            self.parent_backup = {'path': params['path'], 'sha256': artifact['sha256']}

    def _assembly_setup_readback_value(self, tool, action, params, before, after, second, failure, project_id):
        key = tool, action
        settings = key == ('project_manager', 'safe_set_project_settings')
        importing = key == ('media_pool', 'safe_import_media')
        if (not (settings or importing) or not missing_official_write_response(failure)
                or not project_id or before['context'] != {'project_id': project_id, 'timeline_id': None}
                or before['project'] != {'name': self.project_name, 'id': project_id}
                or before['timelines'] or before['structure'] is not None or before['rendering'] is not False
                or after == before or after != second):
            raise ValueError('组装未读回稳定且已生效的 Resolve 状态。')
        if settings:
            from scripts.openmontage_source_clock import native_rate
            requested = params['settings']
            old, current = before['settings'], after['settings']
            if after != {**before, 'settings': {**old, **{key: current[key] for key in requested}}}:
                raise ValueError('恢复组装时发现计划之外的项目设置变化。')
            if any((native_rate(current[key]) != native_rate(wanted)) if key == 'timelineFrameRate'
                   else str(current[key]) != wanted for key, wanted in requested.items()):
                raise ValueError('恢复组装时读回的项目设置与已批准计划不一致。')
            results = {key: {'original': old[key], 'requested': wanted, 'readback': current[key]}
                       for key, wanted in requested.items()}
            value = {'success': True, 'results': results}
        else:
            inventory = after['inventory']
            if before['inventory']['clips'] or after != {**before, 'inventory': {**before['inventory'], 'clips': inventory['clips']}}:
                raise ValueError('恢复组装时发现计划之外的素材库或项目变化。')
            rows = self._check_inventory(after)
            if params['paths'] != list(self.sources) or set(rows) != set(self.sources) or any(
                    _sha(Path(path)) != self.sources[path] for path in rows):
                raise ValueError('恢复组装读回的素材与已批准文件不一致。')
            clips = [{key: rows[path][key] for key in ('id', 'name', 'file_path')} for path in params['paths']]
            value = {'success': True, 'count': len(clips), 'clips': clips}
        value['acknowledgement'] = {'basis': 'two_exact_native_readbacks', 'dispatch_failure': failure,
                                    'snapshot_sha256': hashlib.sha256(canonical(after)).hexdigest()}
        return value

    async def _reconcile_assembly_setup(self, tool, action, params, before, prefix, error):
        failure = operation_failure_evidence(error)
        if (type(self) is not OfficialProductionBackend or self.owned_project_id is None
                or (tool, action) not in {('project_manager', 'safe_set_project_settings'), ('media_pool', 'safe_import_media')}
                or not missing_official_write_response(failure)):
            raise error
        rejected = prefix.with_suffix('.dispatch-failed.json')
        _event(rejected, {'failure': failure, 'automatic_write_retry_allowed': False})
        after = await self._snapshot(expected=self.context, full=True)
        second = await self._snapshot(expected=self.context, full=True)
        value = self._assembly_setup_readback_value(tool, action, params, before, after, second, failure, self.owned_project_id)
        _event(prefix.with_suffix('.reconciled.json'), {'status': 'independently_reconciled', 'operation_id': prefix.name,
            'dispatch_failure_sha256': _sha(rejected), 'dispatched_sha256': _sha(prefix.with_suffix('.dispatched.json')),
            'second_snapshot': second})
        return value, after

    async def _write(self, tool, action, params, *, parent_export=False):
        if self.unknown:
            raise ValueError('unknown official outcome blocks all task writes; no retry')
        from scripts.resolve_internal_transport import client_code_sha256
        _, current_plan = _plan(self.workspace, str(self.plan_path), self.digest)
        if (task_backend(self.workspace, str(self.plan_path), self.digest)['backend'] != OFFICIAL
                or current_plan != self.plan
                or _read(self.directory / 'binding.json') != self.binding
                or client_code_sha256() != self.binding['client_code_sha256']
                or _sha(OFFICIAL_BINARY) != self.binding['official_binary_sha256']):
            raise ValueError('task, code or official binary pin changed before dispatch')
        before = await self._snapshot()
        self._validate(tool, action, params, before, parent_export=parent_export)
        _, _, template_sha = compile_production_action(tool, action, params, self.context, preflight=before)
        self.sequence += 1
        prefix = self.directory / ('operation-%04d' % self.sequence)
        record = {**self.binding, 'operation_id': prefix.name, 'tool': tool, 'action': action,
            'params': params, 'expected_context': self.context, 'template_sha256': template_sha,
            'preflight': before, 'source_clock_gate': self.plan.get('source_clock_validation')}
        _event(prefix.with_suffix('.prepared.json'), record)
        authority = self.workspace / 'work' / ACTIVE_NATIVE_WRITE
        _event(authority, {'format': 'montage-active-native-write-1', 'backend': OFFICIAL,
            'job_id': self.job.name, 'plan_sha256': self.digest, 'operation_id': prefix.name,
            'journal_directory': str(self.directory), 'expected_context': self.context})
        try:
            _event(prefix.with_suffix('.dispatched.json'), {**record, 'dispatched_at': time.time()})
            try:
                value, actual_context, _ = await self._script(tool, action, params, preflight=before)
            except OfficialProtocolError as error:
                value, after = await self._reconcile_assembly_setup(tool, action, params, before, prefix, error)
                actual_context = after['context']
            else:
                full = self.owned_project_id is not None or (tool, action) == ('project_manager', 'safe_project_create')
                after = await self._snapshot(expected=actual_context, full=full)
            _event(prefix.with_suffix('.observed.json'), {'value': value, 'snapshot': after})
            artifact = self._verify(tool, action, params, value, before, after, parent_export=parent_export)
            _event(prefix.with_suffix('.verified.json'), {**record, 'status': 'verified', 'value': value,
                'readback': after, 'verified_at': time.time(),
                **({'artifact': artifact} if artifact is not None else {}),
                'range_acceptance': 'pending_exact_fcpxml_business_gate' if self.plan.get('source_index_kind') == 'local_verified' else 'native_range_readback'})
            os.rename(authority, prefix.with_suffix('.authority.json'))
            for directory in (authority.parent, self.directory):
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            self.context = actual_context
            self._after_verified_action(tool, action, params, value, after, artifact, parent_export=parent_export)
            return value
        except BaseException as error:
            self.unknown = True
            try:
                _event(prefix.with_suffix('.unknown.json'), {'status': 'unknown', 'automatic_retry_allowed': False,
                    'failure': operation_failure_evidence(error)})
            except OSError:
                pass
            raise

    async def _initial_connection_context(self):
        """Retry only the observed empty SDK error on this one fixed getter.

        This does not repeat launch or any mutation. The returned response still
        requires the normal local-library, version and task-identity checks.
        """
        spec, script, template_sha = compile_connection_action('connection', 'context', {})
        if spec.writes:
            raise ValueError('initial context must remain a fixed read')
        retry_record = None
        for attempt in range(2):
            try:
                identity = await self.client._fixed_script(script)
                break
            except BaseException as error:
                failure = operation_failure_evidence(error)
                if retry_record is not None:
                    _event(retry_record.with_suffix('.result.json'), {
                        'status':'read_retry_failed','failure':failure,
                        'automatic_write_retry_allowed':False})
                empty_error = failure == {'kind':'official_protocol_error','diagnostic':{
                    'reason':'official_script_error','exception_type':None,
                    'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}}
                if attempt or not empty_error:
                    raise
                self.read_retry_sequence = getattr(self, 'read_retry_sequence', 0) + 1
                retry_record = self.directory / ('readonly-retry-%04d' % self.read_retry_sequence)
                _event(retry_record.with_suffix('.failed.json'), {
                    'tool':'connection','action':'context','template_sha256':template_sha,
                    'failure':failure,'maximum_read_attempts':2,
                    'automatic_write_retry_allowed':False})
        if retry_record is not None:
            _event(retry_record.with_suffix('.result.json'), {
                'status':'read_response_returned_requires_caller_validation',
                'response_sha256':hashlib.sha256(canonical(identity)).hexdigest(),
                'automatic_write_retry_allowed':False})
        return identity

    async def __call__(self, tool, action, params=None):
        params = {} if params is None else params
        if (tool, action) == ('resolve_control', 'launch'):
            if params or self.context is not None:
                raise ValueError('official assembly launches/connects once before native context capture')
            response = await self.client.request('tools/call', {'name': 'launch_resolve', 'arguments': {}}, timeout=65)
            if response.get('isError', False) is not False:
                raise ValueError('official launch rejected')
            status = tool_result(await self.client.request('tools/call', {'name': 'get_resolve_status', 'arguments': {}}))
            if status.get('running') is not True:
                raise ValueError('Resolve launch has no running readback')
            identity = await self._initial_connection_context()
            if (identity.get('database_type') != 'Disk'
                    or not isinstance(identity.get('resolve_version'), str)
                    or not identity['resolve_version'].startswith('21.1.')):
                raise ValueError('official assembly requires the verified local Resolve 21.1 runtime')
            self.context = _native_context({k: identity['identity'][k] for k in ('project_id', 'timeline_id')})
            _event(self.directory / 'initial-native-context.json', identity)
            return {'success': True}
        if self.context is None or self.unknown:
            raise ValueError('native context unavailable or outcome unknown; inspect without replay')
        if (tool, action) not in ACTION:
            raise ProductionActionError('official business action unavailable; no legacy fallback')
        spec = ACTION[tool, action]
        # Validate the closed shape before reading native state or touching files.
        compile_production_action(tool, action, params, self.context, preflight={} if spec.writes else None)
        if spec.writes:
            if (tool, action) == ('project_manager', 'safe_project_create'):
                if self.owned_project_id is not None or params != {'name': self.project_name}:
                    raise ValueError('project creation cannot be repeated or retargeted')
                if self.context['project_id'] is not None:
                    lifecycle, _, _ = await self._script('project_manager', 'probe_project_lifecycle', {})
                    current = lifecycle['current_project']
                    if current is None or current['name'] not in lifecycle['projects']:
                        raise ValueError('save or close the unsaved parent before starting a new production')
                    await self._write('project_manager', 'export_project', {'name': current['name'],
                        'path': str(self.directory / 'parent-before.drp'), 'with_stills_and_luts': False}, parent_export=True)
            return await self._write(tool, action, params)
        value, context, _ = await self._script(tool, action, params)
        if context != self.context:
            raise ValueError('read observed a changed native context')
        if (tool, action) == ('media_pool', 'phase18a_inventory_snapshot'):
            self.media = self._check_inventory({'inventory': value})
        if (tool, action) == ('timeline', 'probe_timeline_structure'):
            for group in value['tracks'].values():
                for track in group['tracks']:
                    for row in track['items']:
                        row['file_exists'] = row['file_path'] in self.sources and Path(row['file_path']).is_file()
                        row['media_status'] = None
        return value


async def execute_official_business(workspace, action, params):
    """Shared business seam; unsupported official work never returns fallback."""
    from scripts.resolve_task_backend import _has_backend_marker, _plan
    if isinstance(params, dict) and isinstance(params.get('plan_path'), str) and not _has_backend_marker(params['plan_path']):
        return None
    from scripts.resolve_internal_transport import validate_business_params, execute_business_with_call
    validate_business_params(action, params)
    if task_backend(workspace, params['plan_path'], params['plan_sha256'])['backend'] != OFFICIAL:
        return None
    if action in {'prepare_source_color', 'apply_source_color'}:
        _, plan = _plan(workspace, params['plan_path'], params['plan_sha256'])
        if plan.get('finishing_intent', {}).get('delivery') == 'dolby_vision':
            raise ProductionActionError('当前任务要求 Dolby Vision。请先完成 HDR 调色及动态元数据核验。')
    if action == 'inspect_live':
        receipt = _read(Path(params['plan_path']).parent / 'resolve-receipt.json', MAX_EVENT)
        if 'source_color_variant' in receipt:
            from scripts.openmontage_preview import load_job
            from scripts.resolve_color_lineage import bind_color_lineage
            job,plan,validated=load_job(Path(workspace),params['plan_path'],params['plan_sha256'])
            bind_color_lineage(workspace,job,plan,params['plan_sha256'],validated)
            from scripts.resolve_recovered_timeline_backend import inspect_recovered_timeline
            return await inspect_recovered_timeline(workspace, params['plan_path'], params['plan_sha256'])
        from scripts.resolve_timeline_backend import inspect_official_timeline
        return await inspect_official_timeline(workspace, params['plan_path'], params['plan_sha256'])
    if action == 'capture_picture':
        receipt = _read(Path(params['plan_path']).parent / 'resolve-receipt.json', MAX_EVENT)
        if 'source_color_variant' in receipt:
            from scripts.openmontage_preview import load_job
            from scripts.resolve_color_lineage import bind_color_lineage
            job,plan,validated=load_job(Path(workspace),params['plan_path'],params['plan_sha256'])
            bind_color_lineage(workspace,job,plan,params['plan_sha256'],validated)
            from scripts.resolve_recovered_timeline_backend import capture_recovered_timeline
            return await capture_recovered_timeline(workspace, params['plan_path'], params['plan_sha256'])
        from scripts.resolve_capture_backend import capture_official_timeline
        return await capture_official_timeline(workspace, params['plan_path'], params['plan_sha256'])
    if action == 'commit_picture_review':
        receipt = _read(Path(params['plan_path']).parent / 'resolve-receipt.json', MAX_EVENT)
        if 'source_color_variant' in receipt:
            from scripts.openmontage_preview import load_job
            from scripts.resolve_color_lineage import bind_color_lineage
            job,plan,validated=load_job(Path(workspace),params['plan_path'],params['plan_sha256'])
            bind_color_lineage(workspace,job,plan,params['plan_sha256'],validated)
            from scripts.resolve_recovered_timeline_backend import commit_recovered_picture
            return await commit_recovered_picture(workspace, params)
        from scripts.resolve_picture_backend import commit_official_picture
        return await commit_official_picture(workspace,params)
    if action in {'apply_music','render_final'}:
        from scripts.openmontage_preview import load_job
        from scripts.resolve_color_lineage import bind_color_lineage
        job,plan,receipt=load_job(Path(workspace),params['plan_path'],params['plan_sha256'])
        if action == 'render_final' and plan.get('finishing_intent', {}).get('delivery') == 'dolby_vision':
            raise ProductionActionError('当前任务要求 Dolby Vision。请先完成 HDR 调色及动态元数据核验。')
        bind_color_lineage(workspace,job,plan,params['plan_sha256'],receipt)
        if (receipt.get('source_color_variant', {}).get('technical_baseline') is True
                and plan.get('finishing_intent', {}).get('style_card') is not None):
            raise ProductionActionError('技术还原副本已保留。请先完成当前风格卡的调色和画面核验。')
        if action=='apply_music':
            from scripts.resolve_music_backend import apply_recovered_music
            return await apply_recovered_music(workspace,params)
        if params.get('audio_mode')!='prepared_music':
            raise ProductionActionError('official delivery requires prepared music')
        from scripts.resolve_recovered_delivery_backend import (prepare_recovered_music_delivery,
            publish_recovered_delivery, recover_recovered_delivery_publication)
        from scripts.resolve_delivery_restart import selected_delivery_directory
        job = Path(params['plan_path']).parent; attempt = selected_delivery_directory(job, params['plan_sha256'])
        if os.path.lexists(attempt):
            ready_path = attempt/'retirement-ready.json'
            if (attempt.resolve(strict=True) != attempt or not ready_path.is_file()
                    or ready_path.is_symlink()):
                raise ProductionActionError('existing official delivery attempt requires inspection; no render replay')
            ready = _read(ready_path, MAX_EVENT); journal = Path(ready.get('native_journal', ''))
            if (ready.get('format') != 'montage-delivery-retirement-ready-1'
                    or ready.get('status') != 'verified_for_session_retirement_pending_publication'
                    or ready.get('job_id') != job.name or ready.get('plan_sha256') != params['plan_sha256']
                    or journal.parent != job or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name)
                    or (os.path.lexists(job/'final-current.json') and os.path.lexists(attempt/'publication-verified.json'))):
                raise ProductionActionError('official delivery is already published or cannot be safely recovered')
            return await asyncio.to_thread(recover_recovered_delivery_publication, workspace, params['plan_path'],
                                           params['plan_sha256'], str(journal))
        prepared = await prepare_recovered_music_delivery(workspace, params)
        if prepared.get('native_session_retired') is not True or prepared.get('final_film') is not False:
            raise ValueError('official delivery has no verified retired session')
        return await asyncio.to_thread(publish_recovered_delivery, workspace, params['plan_path'],
                                       params['plan_sha256'], prepared['readiness']['native_journal'])
    if action == 'inspect_source_color':
        from scripts.resolve_source_color_backend import inspect_official_source_color
        return await inspect_official_source_color(workspace,params)
    if action == 'prepare_source_color':
        from scripts.resolve_color_preparation_backend import prepare_official_source_color
        return await prepare_official_source_color(workspace,params)
    if action == 'apply_source_color':
        # The App command remains gated until this native workflow is accepted.
        # An official task must never fall through to the legacy transport.
        from scripts.resolve_color_apply_backend import apply_official_source_color
        return await apply_official_source_color(workspace, params)
    if action != 'assemble':
        raise ProductionActionError('official business adapter not yet accepted for this operation')
    async with OfficialProductionBackend(workspace, params['plan_path'], params['plan_sha256']) as backend:
        result = await execute_business_with_call(backend, Path(workspace), action, params)
        _event(backend.directory / 'business-result.json', {'status': 'assembled_pending_picture_repair',
            'result': result, 'backend': OFFICIAL, 'plan_sha256': params['plan_sha256'],
            'native_operations': backend.sequence, 'final_film': False})
        return result
