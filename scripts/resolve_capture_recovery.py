"""Narrow reconciliation of a proven Color-page exclusive-end clamp.

Never clears an unknown editorial/render action or makes an old capture replayable.
The pending authority stays present until a separately journaled view restoration
has exact native readback. All original failed records remain immutable.
"""
import copy
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import uuid

from scripts.resolve_capture_backend import OfficialCaptureBackend, frame_timecode
from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _drp_artifact, _event, _sha, MAX_EVENT
from scripts.resolve_task_backend import _read, OFFICIAL


def inspect_unknown_recovered_frame(binding, active, session, operations, unknown,
                                    current_snapshots, diagnostic):
    """Check the retained record shape; this alone does not authorize recovery.

    The caller must separately hold the host lock, check file provenance and
    source hashes, establish that the old owner is dead and verify the full
    diagnostic checkpoint against its bound inputs. A missing output is not
    evidence that the dispatched frame action did not execute.
    """
    if len(operations) != 5 or len(current_snapshots) != 2:
        raise ValueError('recovery requires exactly five operations and two snapshots')
    if (binding.get('backend') != OFFICIAL or binding.get('purpose') != 'capture_picture'
            or active.get('operation_id') != 'operation-0005'
            or any(active.get(k) != binding.get(k) for k in ('job_id', 'plan_sha256'))
            or any(session.get(k) != binding.get(k) for k in ('job_id', 'plan_sha256'))
            or session.get('journal_directory') != active.get('journal_directory')):
        raise ValueError('pending capture binding differs')
    expected = [('project_manager', 'export_recovery_project'), ('timeline', 'export'),
                ('timeline', 'export'), ('resolve_control', 'open_page'),
                ('timeline', 'capture_frame')]
    for number, (record, action) in enumerate(zip(operations, expected), 1):
        prepared, dispatched, verified = record
        if (prepared.get('operation_id') != f'operation-{number:04d}'
                or (prepared.get('tool'), prepared.get('action')) != action
                or any(prepared.get(k) != v for k, v in binding.items())
                or any(dispatched.get(k) != v for k, v in prepared.items())
                or prepared.get('expected_context') != active.get('expected_context')):
            raise ValueError('capture operation chain differs')
        if number < 5:
            if (not isinstance(verified, dict) or verified.get('status') != 'verified'
                    or any(verified.get(k) != v for k, v in prepared.items())):
                raise ValueError('earlier capture operation is not verified')
        elif verified is not None:
            raise ValueError('unknown frame must not be represented as verified')
        if number < 5 and verified['readback'] != operations[number][0]['preflight']:
            raise ValueError('capture operation readback chain is discontinuous')
    if (unknown.get('status') != 'unknown' or unknown.get('automatic_retry_allowed') is not False
            or operations[3][0].get('params') != {'page': 'color'}):
        raise ValueError('frame outcome or preceding page action differs')
    frame = operations[4][0]
    _, _, template = compile_production_action(frame['tool'], frame['action'], frame['params'],
                                                frame['expected_context'], preflight=frame['preflight'])
    if template != frame.get('template_sha256'):
        raise ValueError('frame action template differs from retained dispatch')
    before = operations[3][0]['preflight']; entered = operations[3][2]['readback']
    if (entered != frame['preflight'] or before['view']['page'] == 'color'
            or {k: v for k, v in before.items() if k != 'view'}
               != {k: v for k, v in entered.items() if k != 'view'}
            or before['view']['timecode'] != entered['view']['timecode']):
        raise ValueError('page and frame preflight are not consecutive')
    current = current_snapshots[0]
    if current != current_snapshots[1]:
        raise ValueError('native readbacks are not stable')
    expected_current = copy.deepcopy(entered)
    structure = entered['structure']; fps = entered['inspection']['timeline_frame_rate']
    end = structure['end_frame']; drop = ';' in structure['start_timecode']
    if entered['view'] != {'page': 'color', 'timecode': frame_timecode(end, fps, drop=drop)}:
        raise ValueError('frame preflight is not the retained exclusive-end view')
    expected_current['view'] = {'page': 'color', 'timecode': frame_timecode(end-1, fps, drop=drop)}
    if current != expected_current:
        raise ValueError('current state differs beyond the observed view change')
    if (diagnostic.get('status') != 'pending_capture_grade_readback_verified_original_authority_preserved'
            or diagnostic.get('original_pending_preserved') is not True
            or diagnostic.get('original_retry_allowed') is not False
            or diagnostic.get('grade_mutations') != 0):
        raise ValueError('independent grade diagnostic is not closed')
    return {'status': 'records_consistent_frame_outcome_unknown',
            'original_view': before['view'], 'observed_view': current['view'],
            'original_attempt_retry_allowed': False, 'recovery_authorized': False}


def verify_recovered_frame_provenance(backend, diagnostic_directory, snapshots):
    """Verify retained file evidence, without granting authority to mutate Resolve.

    Snapshots may be historical. A caller performing recovery must acquire the
    host lock and obtain fresh native readbacks; this function never clears an
    authority or declares a dispatched frame successful.
    """
    from scripts.resolve_color_checkpoint import verify_color_checkpoint

    workspace = Path(backend.workspace)
    active_path = workspace / 'work' / ACTIVE_NATIVE_WRITE
    session_path = workspace / 'work' / OFFICIAL_NATIVE_SESSION
    active = _read(active_path); session = _read(session_path)
    journal = Path(active['journal_directory'])
    if (journal.parent != backend.job or journal.resolve(strict=True) != journal
            or not journal.name.startswith('native-official-capture-')
            or active.get('job_id') != backend.job.name
            or active.get('plan_sha256') != backend.digest
            or active.get('expected_context') != backend.expected_context):
        raise ValueError('capture journal is not bound to the recovered task')
    diagnostic_directory = Path(diagnostic_directory)
    if (not diagnostic_directory.is_absolute() or diagnostic_directory.resolve(strict=True) != diagnostic_directory
            or not diagnostic_directory.is_relative_to(workspace / 'work')
            or not diagnostic_directory.name.startswith('native-pending-capture-checkpoint-')):
        raise ValueError('diagnostic journal path is not canonical and scoped')
    binding = _read(journal / 'binding.json')
    if (binding.get('plan_path') != str(backend.plan_path)
            or binding.get('plan_sha256') != backend.digest):
        raise ValueError('capture plan binding changed')
    if (sorted(p.name for p in journal.glob('*.dispatched.json'))
            != [f'operation-{i:04d}.dispatched.json' for i in range(1, 6)]
            or sorted(p.name for p in journal.glob('*.unknown.json')) != ['operation-0005.unknown.json']
            or (journal / 'operation-0005.observed.json').exists()
            or (journal / 'operation-0005.verified.json').exists()):
        raise ValueError('capture journal is not the retained unknown frame')
    operations = []
    for i in range(1, 6):
        prefix = f'operation-{i:04d}'
        prepared = _read(journal / (prefix + '.prepared.json'), MAX_EVENT)
        dispatched = _read(journal / (prefix + '.dispatched.json'), MAX_EVENT)
        verified = _read(journal / (prefix + '.verified.json'), MAX_EVENT) if i < 5 else None
        if i < 5:
            authority = _read(journal / (prefix + '.authority.json'))
            if (authority.get('operation_id') != prefix or authority.get('journal_directory') != str(journal)
                    or authority.get('plan_sha256') != backend.digest):
                raise ValueError('earlier retired authority differs')
        operations.append((prepared, dispatched, verified))
    for i in range(3):
        artifact = operations[i][2]['artifact']
        path = Path(artifact['path'])
        allowed_root = journal if i == 0 else backend.job / 'live-source-clock-evidence'
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or not path.is_relative_to(allowed_root) or _sha(path) != artifact.get('sha256')):
            raise ValueError('earlier verified capture artifact changed')
    if _sha(journal / 'checkpoint-proof.json') != operations[0][2]['artifact'].get('grade_proof_sha256'):
        raise ValueError('initial capture grade proof changed')
    unknown_path = journal / 'operation-0005.unknown.json'
    preserved = {str(p): _sha(p) for p in (active_path, session_path, unknown_path)}
    diagnostic_binding = _read(diagnostic_directory / 'binding.json')
    prepared = _read(diagnostic_directory / 'operation-0001.prepared.json', MAX_EVENT)
    dispatched = _read(diagnostic_directory / 'operation-0001.dispatched.json', MAX_EVENT)
    observed = _read(diagnostic_directory / 'operation-0001.observed.json', MAX_EVENT)
    retired = _read(diagnostic_directory / 'operation-0001.retired-diagnostic-authority.json', MAX_EVENT)
    checked = _read(diagnostic_directory / 'operation-0001.verified.json', MAX_EVENT)
    result = _read(diagnostic_directory / 'business-result.json')
    if (diagnostic_binding.get('format') != 'montage-pending-capture-diagnostic-1'
            or diagnostic_binding.get('original_pending_sha256') != preserved
            or diagnostic_binding.get('journal_directory') != str(diagnostic_directory)
            or diagnostic_binding.get('job_id') != backend.job.name
            or diagnostic_binding.get('plan_sha256') != backend.digest
            or diagnostic_binding.get('expected_context') != backend.expected_context
            or any(checked.get(k) != v for k, v in diagnostic_binding.items())
            or prepared != dispatched or prepared != retired
            or any(checked.get(k) != v for k, v in prepared.items())
            or checked.get('status') != 'verified'
            or (checked.get('tool'), checked.get('action')) != ('project_manager', 'export_recovery_project')
            or checked.get('response') != {'context': backend.expected_context,
                'value': {'success': True, 'project_id': backend.owned_project_id, 'with_stills_and_luts': True}}
            or observed != {'response': checked.get('response'), 'snapshot': checked.get('readback')}
            or result.get('journal_directory') != str(diagnostic_directory)
            or result.get('original_journal_directory') != str(journal)
            or checked.get('preflight') != checked.get('readback')
            or checked.get('readback') != snapshots[0]
            or (diagnostic_directory / 'operation-0001.diagnostic-authority.json').exists()
            or not (diagnostic_directory / 'operation-0001.retired-diagnostic-authority.json').is_file()
            or list(diagnostic_directory.glob('*.unknown.json'))):
        raise ValueError('independent diagnostic provenance differs')
    artifact = checked['artifact']; artifact_path = Path(artifact['path'])
    if (artifact_path.parent != diagnostic_directory or artifact_path.resolve(strict=True) != artifact_path
            or _drp_artifact(artifact_path, backend.owned_project_id) != artifact
            or result.get('artifact_sha256') != artifact['sha256']):
        raise ValueError('independent project checkpoint changed')
    proof_path = diagnostic_directory / 'checkpoint-proof.json'
    if _sha(proof_path) != checked.get('proof_sha256'):
        raise ValueError('independent grade proof changed')
    proof = verify_color_checkpoint(workspace, checkpoint={'path': str(artifact_path), 'sha256': artifact['sha256']},
                                    **backend.grade_inputs)
    retained_proof = _read(proof_path, MAX_EVENT)
    # File ctime can change independently of content. The verifier hashes all
    # inputs and checks their current identity while reading them; compare the
    # retained and fresh proof content, including input hashes, separately.
    without_stamps = lambda p: {k: v for k, v in p.items() if k != 'input_stamps'}
    if (canonical(without_stamps(proof)) != canonical(without_stamps(retained_proof))
            or proof.get('all_grade_bodies_match') is not True):
        raise ValueError('independent grade checkpoint does not match bound inputs')
    backend._check_anchors()
    for name, sha in backend.sources.items():
        if _sha(Path(name)) != sha:
            raise ValueError('source media changed after failed capture')
    for name, sha in preserved.items():
        if _sha(Path(name)) != sha:
            raise ValueError('pending evidence changed during verification')
    return inspect_unknown_recovered_frame(binding, active, session, operations,
                                           _read(unknown_path), snapshots, result)


async def observe_recovered_frame_under_lock(backend, diagnostic_directory):
    """Read the live state twice under the host lease; never dispatch a write."""
    workspace = Path(backend.workspace)
    lock = workspace / 'work/.resolve-internal-host.lock'
    if lock.parent.resolve() != lock.parent:
        raise ValueError('observation lock parent must be canonical')
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError('unsafe observation lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        session_path = workspace / 'work' / OFFICIAL_NATIVE_SESSION
        session = _read(session_path)
        owner = session.get('owner_pid')
        if type(owner) is not int or owner <= 0:
            raise ValueError('invalid original capture owner')
        try:
            os.kill(owner, 0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError('original capture owner is still alive')
        session_hash = _sha(session_path)
        _, script, _ = compile_production_action('production', 'snapshot', backend._snapshot_params(),
                                                  backend.expected_context)
        async with OfficialMCP() as client:
            first = await client._fixed_script(script)
            second = await client._fixed_script(script)
        if first.get('context') != backend.expected_context or second.get('context') != backend.expected_context:
            raise ValueError('live observation context changed')
        snapshots = [first['value'], second['value']]
        backend._assert_live(snapshots[0]); backend._assert_live(snapshots[1])
        evidence = verify_recovered_frame_provenance(backend, diagnostic_directory, snapshots)
        if _sha(session_path) != session_hash:
            raise ValueError('original session changed during observation')
        return {**evidence, 'status': 'locked_readonly_observation_verified_frame_still_unknown',
                'native_writes': 0, 'original_authority_preserved': True,
                'resolve_side_quiescence_proven': False, 'recovery_authorized': False}
    finally:
        os.close(fd)


def preserve_and_retire_authority_pair(active_path, session_path, destination, expected_hashes):
    """Retire a verified pair after durable preservation, under a caller-held lock.

    This primitive does not establish that retirement is safe. Its caller must
    have separately verified native state and a durable recovery claim. If any
    step fails, at least one global authority remains and blocks new sessions.
    It is deliberately not connected to any recovery route yet.
    """
    active_path, session_path, destination = map(Path, (active_path, session_path, destination))
    if (active_path.parent != session_path.parent or active_path.name != ACTIVE_NATIVE_WRITE
            or session_path.name != OFFICIAL_NATIVE_SESSION or destination.resolve(strict=True) != destination
            or not destination.is_dir() or set(expected_hashes) != {'active', 'session'}):
        raise ValueError('authority retirement paths or hashes differ')
    pairs = ((active_path, destination / 'original-active-authority.json', expected_hashes['active']),
             (session_path, destination / 'original-session-authority.json', expected_hashes['session']))
    for source, target, digest in pairs:
        st = source.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or st.st_mode & 0o077 or os.path.lexists(target) or _sha(source) != digest):
            raise ValueError('authority preservation input changed or target already exists')
    for source, target, digest in pairs:
        os.link(source, target, follow_symlinks=False)
        if _sha(target) != digest:
            raise ValueError('preserved authority differs')
    for directory in (destination, active_path.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW)
        try: os.fsync(fd)
        finally: os.close(fd)
    if any(_sha(source) != digest or _sha(target) != digest for source, target, digest in pairs):
        raise ValueError('authority changed before retirement')
    # Remove active last: interruption between removals still blocks the host.
    os.unlink(session_path)
    os.unlink(active_path)
    fd = os.open(active_path.parent, os.O_RDONLY | os.O_NOFOLLOW)
    try: os.fsync(fd)
    finally: os.close(fd)


async def reconcile_color_end_clamp(workspace,plan_path,digest):
    """Restore only an already-observed view-only mutation, with no write replay."""
    from scripts.resolve_internal_transport import client_code_sha256
    workspace=Path(workspace)
    backend=OfficialCaptureBackend(workspace,plan_path,digest)
    lock=workspace/'work/.resolve-internal-host.lock'
    if lock.parent.resolve()!=lock.parent:raise ValueError('reconciliation lock must be canonical')
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077 or info.st_nlink!=1:
            raise ValueError('unsafe reconciliation lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        active_path=workspace/'work'/ACTIVE_NATIVE_WRITE;session_path=workspace/'work'/OFFICIAL_NATIVE_SESSION
        active=_read(active_path);session=_read(session_path)
        journal=Path(active['journal_directory'])
        if (journal.parent!=backend.job or journal.resolve(strict=True)!=journal
                or not journal.name.startswith('native-official-capture-')
                or active.get('job_id')!=backend.job.name or active.get('plan_sha256')!=digest
                or session.get('job_id')!=backend.job.name or session.get('plan_sha256')!=digest
                or session.get('journal_directory')!=str(journal)):
            raise ValueError('pending authority is not the exact capture task')
        pid=session.get('owner_pid')
        if type(pid) is not int or pid<=0:raise ValueError('invalid original authority owner')
        try:os.kill(pid,0)
        except ProcessLookupError:pass
        else:raise ValueError('original capture process is still live; do not reconcile')
        operation=active['operation_id']
        if operation!='operation-0002' or (journal/'view-recovery-claim.json').exists():
            raise ValueError('only the first known page-clamp failure can be reconciled once')
        prepared=_read(journal/(operation+'.prepared.json'),MAX_EVENT)
        dispatched=_read(journal/(operation+'.dispatched.json'),MAX_EVENT)
        observed=_read(journal/(operation+'.observed.json'),MAX_EVENT)
        unknown=_read(journal/(operation+'.unknown.json'))
        binding=_read(journal/'binding.json')
        if (binding.get('purpose')!='capture_picture' or binding.get('backend')!=OFFICIAL
                or binding.get('job_id')!=backend.job.name or binding.get('plan_sha256')!=digest
                or any(prepared.get(k)!=v for k,v in binding.items())
                or active.get('expected_context')!=backend.expected_context
                or prepared.get('tool')!='resolve_control'
                or prepared.get('action')!='open_page' or prepared.get('params')!={'page':'color'}
                or prepared.get('expected_context')!=backend.expected_context
                or any(dispatched.get(k)!=v for k,v in prepared.items())
                or unknown.get('status')!='unknown' or (journal/(operation+'.verified.json')).exists()
                or sorted(p.name for p in journal.glob('*.unknown.json'))!=[operation+'.unknown.json']
                or observed.get('value')!={'success':True,'page':'color'}
                or sorted(p.name for p in journal.glob('*.dispatched.json'))!=['operation-0001.dispatched.json','operation-0002.dispatched.json']):
            raise ValueError('pending action is not a proven view-only Color clamp')
        first=_read(journal/'operation-0001.verified.json',MAX_EVENT)
        if (first.get('status')!='verified' or (first.get('tool'),first.get('action'))!=('timeline','export')
                or not (journal/'operation-0001.authority.json').exists()):
            raise ValueError('earlier capture operation is not a closed metadata export')
        artifact=first.get('artifact') or {};xml=Path(artifact.get('path',''))
        if (artifact.get('format')!='fcpxml' or not xml.is_absolute() or xml.resolve(strict=True)!=xml
                or not xml.is_relative_to(backend.job/'live-source-clock-evidence') or _sha(xml)!=artifact.get('sha256')):
            raise ValueError('earlier exact clock artifact changed')
        before=prepared['preflight'];after=observed['snapshot']
        backend._assert_live(before);backend._assert_live(after)
        fps=before['inspection']['timeline_frame_rate'];drop=';' in before['structure']['start_timecode']
        end=before['structure']['end_frame']
        wanted=copy.deepcopy(before);wanted['view']={'page':'color','timecode':frame_timecode(end-1,fps,drop=drop)}
        if before['view']['page']=='color' or before['view']['timecode']!=frame_timecode(end,fps,drop=drop) or after!=wanted:
            raise ValueError('observed difference exceeds the exact exclusive-end view clamp')
        backend._check_anchors()
        for name,sha in backend.sources.items():
            if _sha(Path(name))!=sha:raise ValueError('source bytes changed during retained failure')
        recovery=backend.job/('native-official-view-recovery-'+uuid.uuid4().hex);recovery.mkdir(mode=0o700)
        _event(journal/'view-recovery-claim.json',{'recovery_directory':str(recovery),'old_operation':operation,'retry_allowed':False})
        authority_hashes={'active':_sha(active_path),'session':_sha(session_path)}
        _event(recovery/'binding.json',{'plan_path':plan_path,'plan_sha256':digest,'failed_journal':str(journal),
            'authority_sha256':authority_hashes,'client_code_sha256':client_code_sha256(),
            'official_binary_sha256':_sha(OFFICIAL_BINARY),'scope':'view restoration only; old attempt stays quarantined'})
        async with OfficialMCP() as client:
            async def snapshot():
                _,script,_=compile_production_action('production','snapshot',{'full':True,'inspection':True,'view':True},backend.expected_context)
                value=await client._fixed_script(script)
                if value.get('context')!=backend.expected_context:return None
                return value.get('value')
            current=await snapshot();second=await snapshot()
            if current!=after or second!=after:raise ValueError('current native state is not the retained quiescent view-only result')
            _event(recovery/'resolved-original.json',{'status':'observed_view_only_change_no_timeline_edit',
                'readback':current,'original_capture_retry_allowed':False})
            params=copy.deepcopy(before['view'])
            _,script,sha=compile_production_action('resolve_control','open_page',params,backend.expected_context,preflight=current)
            _event(recovery/'restore.prepared.json',{'params':params,'preflight':current,'template_sha256':sha})
            _event(recovery/'restore.dispatched.json',{'operation':'restore_original_view_only','automatic_retry_allowed':False})
            value=await client._fixed_script(script)
            restored=await snapshot()
            if (value.get('value')!={'success':True,'page':params['page']} or restored!=before):
                raise ValueError('view recovery has no exact original native readback')
            _event(recovery/'restore.verified.json',{'status':'verified','readback':restored,'original_attempt_retry_allowed':False})
        backend._check_anchors()
        for name,sha in backend.sources.items():
            if _sha(Path(name))!=sha:raise ValueError('source bytes changed during view restoration')
        if authority_hashes!={'active':_sha(active_path),'session':_sha(session_path)}:
            raise ValueError('pending authority changed during reconciliation')
        _event(journal/'view-only-reconciliation.json',{'status':'resolved_view_only_failure_original_attempt_quarantined',
            'recovery_directory':str(recovery),'old_operation':operation,'retry_allowed':False})
        os.rename(active_path,journal/(operation+'.reconciled-authority.json'))
        os.rename(session_path,journal/'reconciled-session-authority.json')
        for directory in (active_path.parent,journal):
            handle=os.open(directory,os.O_RDONLY)
            try:os.fsync(handle)
            finally:os.close(handle)
        return {'status':'view_restored_failed_capture_quarantined','recovery_directory':str(recovery),
            'original_view':before['view'],'original_attempt_retry_allowed':False}
    finally:os.close(fd)
