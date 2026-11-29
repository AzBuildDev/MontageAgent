"""Independent checkpoint adoption; never completes/replays a failed execution.

Publication is file-only and explicitly describes the state at an already
closed native export. It supplies no current-live, picture or write approval.
Normal assembly/color attachment contracts deliberately remain unchanged.
"""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path
import re
import stat
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_color_child_binding import _Files, _directory, ALLOWED
from scripts.resolve_color_apply_backend import EMPTY_NATIVE_VERSION_REPLY, duplicate_shape, verify_added_local_version
from scripts.resolve_color_checkpoint import verify_color_checkpoint
from scripts.resolve_color_execution_backend import OfficialColorExecutionBackend
from scripts.resolve_internal_instance import host_instance, ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_task_backend import OFFICIAL, PIN, _binding, _plan, task_backend
from scripts.source_color_registry import _read_regular

FORMAT = 'openmontage-source-color-checkpoint-recovery-1'
STATUS = 'checkpoint_bound_pending_fresh_picture_review'
KIND = 'checkpoint_recovery'
SEAL = 'recovery-publication.json'
PENDING = 'recovery-publication-pending.json'
FILES = {'assembly-plan.json', PIN, 'RecoveredCheckpoint.drp',
         'source-color-recovery.json', 'resolve-receipt.json', PENDING}
JOB = re.compile(r'openmontage-app-[0-9a-f]{32}')
SEEK_WITNESS = 'parent-seek-recovery.json'
SOURCE_WITNESS = 'source-selection-recovery.json'
SOURCE_SELECTION = ('timeline','select_owned_color_source')


def _with_reopened_cache_default(before, observed):
    """Include the Resolve Mac startup default in a needle-exact comparison."""
    key='perfCacheClipsLocation'
    default=str(Path.home()/'Movies/DaVinci/CacheClip')
    if before.get('settings',{}).get(key)=='' and observed.get('settings',{}).get(key)==default:
        before=copy.deepcopy(before)
        before['settings'][key]=default
    return before


def _verify_parent_seek(pending, unknown, parent_context, witness):
    """An empty ACK may be reconciled only against the observed playhead."""
    _need((pending.get('tool'), pending.get('action')) == ('timeline_markers', 'seek_bound_frame')
          and pending.get('expected_context') == parent_context, 'not a bound parent seek')
    _need(unknown == {'status':'unknown','automatic_retry_allowed':False,'failure':{
        'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error',
        'exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),
        'reported_fixed_assertion':None}}}, 'seek did not return the observed empty ACK')
    _need(type(witness) is dict and set(witness)=={'format','reads','dispatch_sha256'}
          and witness['format']=='montage-parent-seek-readback-1'
          and type(witness['reads']) is list and len(witness['reads'])==2
          and witness['reads'][0]==witness['reads'][1], 'parent seek readbacks are incomplete or unstable')
    observation=witness['reads'][0]
    prior=pending['preflight']; params=pending['params']
    rows=_rows(prior)
    index=params.get('item_index')
    _need(params.get('track_type')=='video' and params.get('track_index')==1
          and type(index) is int and 0<=index<len(rows), 'parent seek is outside its exact track')
    row=rows[index]
    _need(row['timeline_item_id']==params.get('timeline_item_id')
          and row['media_pool_item_id']==params.get('media_pool_item_id')
          and type(params.get('record_frame')) is int and row['start']<=params['record_frame']<row['end'],
          'parent seek target differs from the verified native item')
    expected=copy.deepcopy(_with_reopened_cache_default(prior,observation['snapshot']))
    expected['view']['timecode']=params['timecode']
    _need(observation=={'snapshot':expected,'item':{'id':row['timeline_item_id']}}
          and expected['context']==parent_context and expected['rendering'] is False,
          'native readback differs beyond the exact acknowledged playhead')


def _verify_source_selection(pending, unknown, source_before, observed, witness):
    source_context=source_before['context']
    params=pending['params']; prior=pending['preflight']
    _need((pending.get('tool'),pending.get('action'))==SOURCE_SELECTION
          and pending.get('expected_context')==prior['context']!=source_context
          and params.get('timeline_id')==source_context['timeline_id']
          and any(t['id']==params['timeline_id'] and t['index']==params['index'] for t in prior['timelines'])
          and unknown=={'status':'unknown','automatic_retry_allowed':False,
                        'failure':{'kind':'local_or_transport_failure'}},
          'not a quarantined source navigation')
    _need(type(witness) is dict and set(witness)=={'format','reads','dispatch_sha256'}
          and witness['format']=='montage-source-selection-readback-1'
          and type(witness['reads']) is list and len(witness['reads'])==2
          and witness['reads'][0]==witness['reads'][1]==observed['snapshot'],
          'source navigation readbacks are incomplete or unstable')
    snapshot=observed['snapshot']; value=observed['value']
    expected=copy.deepcopy(source_before)
    expected['timelines']=prior['timelines']
    expected['view']=snapshot['view']
    ack=value.get('timecode'); actual=snapshot['view']['timecode']
    _need(snapshot==expected and snapshot['rendering'] is False
          and snapshot['view']['page']==prior['view']['page']
          and value=={'success':True,'timecode':ack,'timeline_id':params['timeline_id']}
          and all(isinstance(tc,str) and re.fullmatch(r'\d{2}:\d{2}:\d{2}[:;]\d{2}',tc)
                  for tc in (ack,actual)) and ack[:-2]==actual[:-2]
          and abs(int(ack[-2:])-int(actual[-2:]))==1,
          'source navigation differs beyond the observed one-frame readback')


class _RecoveryFiles(_Files):
    """Read SHA-bound native 0666 exports without changing original evidence."""
    def read(self,path,*,root=None,expected=None,json_object=False,source=False):
        path=Path(path)
        if source or json_object or not path.stat().st_mode & 0o022:
            return super().read(path,root=root,expected=expected,json_object=json_object,source=source)
        _need(path.is_absolute() and path.resolve(strict=True)==path
              and (root is None or path.is_relative_to(root))
              and path.suffix.lower() in {'.drx','.drp','.fcpxml','.xml','.png','.jpg','.jpeg'}
              and isinstance(expected,str) and re.fullmatch(r'[0-9a-f]{64}',expected),
              'writable native artifact needs an exact trusted SHA and native format')
        info=path.stat();stamp=self.stamp(info)
        _need(info.st_uid==os.getuid() and info.st_nlink==1,'native artifact is not independently owned')
        raw=_read_regular(path,128*1024*1024);digest=hashlib.sha256(raw).hexdigest();key=str(path)
        _need(digest==expected and self.stamp(path.stat())==stamp
              and (key not in self.hashes or self.hashes[key]==digest and self.stamps[key]==stamp),
              'native artifact changed while binding')
        self.hashes[key]=digest;self.stamps[key]=stamp
        _need(len(self.hashes)<=8192,'recovery input inventory exceeds bound')
        return digest


def _need(ok, message):
    if not ok:
        raise ValueError('color recovery publication: ' + message)


def _idle(workspace):
    _need(not any(os.path.lexists(Path(workspace)/'work'/n)
                  for n in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION)), 'native work is pending')


def _rows(snapshot):
    tracks = snapshot['structure']['tracks']['video']['tracks']
    _need(len(tracks) == 1, 'recovery requires one owned video track')
    return tracks[0]['items']


def _records(files, directory, prefix, binding, *, independent=False):
    records = {s: files.obj(directory/f'{prefix}.{s}.json', directory)
               for s in ('prepared','dispatched','observed','verified','authority')}
    p, o, v, a = (records[k] for k in ('prepared','observed','verified','authority'))
    _need(p.get('operation_id') == prefix and all(p.get(k) == x for k,x in binding.items())
          and isinstance(p.get('template_sha256'),str) and re.fullmatch(r'[0-9a-f]{64}',p['template_sha256'])
          and all(records['dispatched'].get(k) == x and v.get(k) == x for k,x in p.items())
          and v.get('status') == 'verified' and v.get('readback') == o.get('snapshot'), 'native record chain differs')
    if independent:
        _need(v.get('response') == o.get('response'), 'independent export ACK differs')
    else:
        _need(v.get('value') == o.get('value'), 'verified native value differs')
    _need(all(a.get(k) == x for k,x in {'format':'montage-active-native-write-1',
        'backend':OFFICIAL,'job_id':binding['job_id'],'plan_sha256':binding['plan_sha256'],
        'operation_id':prefix,'journal_directory':str(directory),'expected_context':p.get('expected_context')}.items()),
        'native authority is not retired into its exact operation')
    return v


async def inspect_interrupted_color_version(workspace, parent_plan_path, digest):
    """Bind a closed AddVersion interruption to the current owned child.

    Read only. The archived attempt and global quarantine are left intact.
    A different error, target or native state cannot become a continuation basis.
    """
    import fcntl
    from scripts.openmontage_source_color_execution import verify_native
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER, _owned_bytes, _stamp
    from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import _sha
    from scripts.resolve_task_backend import _read

    workspace = _directory(workspace)
    work = workspace/'work'
    plan_path, plan = _plan(workspace, parent_plan_path, digest)
    parent = _directory(plan_path.parent)
    lock = work/'.resolve-internal-host.lock'
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as lease:
        info = os.fstat(lease.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
              and not info.st_mode & 0o077 and info.st_nlink == 1, 'unsafe interrupted color lease')
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _need(_stamp(lock.lstat()) == _stamp(info)
              and not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER), 'different recovery owns this workspace')
        active_path, session_path = [work/name for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION)]
        authority = {p:_owned_bytes(p) for p in (active_path, session_path)}
        active, session = _read(active_path), _read(session_path)
        _need(all(_owned_bytes(p) == value for p,value in authority.items()), 'interrupted color authority changed')
        old = _directory(active['journal_directory'])
        prefix = active['operation_id']
        _need(old.parent == parent and re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}', old.name)
              and re.fullmatch(r'operation-[0-9]{4}', prefix)
              and all(a['job_id'] == parent.name and a['plan_sha256'] == digest
                      and a['journal_directory'] == str(old) for a in (active, session)),
              'interrupted color authority belongs to a different task')
        pid = session.get('owner_pid')
        _need(type(pid) is int and pid > 0, 'interrupted color owner is invalid')
        try:
            os.kill(pid,0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError('color recovery publication: previous native process is still running')
        files = _RecoveryFiles()
        close = files.obj(old/'unknown-client-close.json', old)
        authority_hash = {p:hashlib.sha256(value[0]).hexdigest() for p,value in authority.items()}
        _need(close.get('active_authority_sha256') == authority_hash[active_path]
              and close.get('session_authority_sha256') == authority_hash[session_path]
              and close.get('client', {}).get('client_close_completed') is True
              and close.get('client', {}).get('parent_exit_observed') is True, 'interrupted native process lacks a verified close')
        binding = files.obj(old/'binding.json', old)
        count = int(prefix[-4:])
        _need(1 < count <= 512 and binding.get('backend') == OFFICIAL and binding.get('purpose') == 'apply_source_color'
              and binding.get('job_id') == parent.name and binding.get('plan_sha256') == digest
              and binding.get('plan_path') == str(plan_path) and binding.get('official_binary_sha256') == _sha(OFFICIAL_BINARY),
              'interrupted color binding changed')
        expected = {f'operation-{i:04d}.{s}.json' for i in range(1, count)
                    for s in ('prepared','dispatched','observed','verified','authority')}
        expected |= {f'{prefix}.{s}.json' for s in ('prepared','dispatched','unknown')}
        actual = {p.name for p in old.glob('operation-*.json') if not p.name.endswith('.image-health.json')}
        _need(expected == actual and not any(os.path.lexists(old/name) for name in
              ('publication.prepared.json','publication.verified.json','business-result.json')),
              'interrupted color ledger is partial, advanced or ambiguous')
        pending, sent, unknown = [files.obj(old/f'{prefix}.{s}.json',old) for s in ('prepared','dispatched','unknown')]
        key = ('timeline_item_color','add_bound_local_version')
        ctx = active['expected_context']
        _need((pending['tool'],pending['action']) == key and pending['expected_context'] == ctx
              and all(pending.get(k) == v for k,v in binding.items())
              and {k:v for k,v in sent.items() if k!='dispatched_at'} == pending
              and unknown == {'status':'unknown','automatic_retry_allowed':False,'failure':EMPTY_NATIVE_VERSION_REPLY},
              'last operation is outside the verified empty AddVersion case')
        before = pending['preflight']
        params = pending['params']
        _, _, template_sha = compile_production_action(*key, params, ctx, preflight=before)
        _need(pending.get('template_sha256') == template_sha and before['context'] == ctx
              and before['rendering'] is False, 'interrupted version dispatch no longer matches its fixed template')
        previous = None
        applied, versions, duplicates, grade_exports, backups = [], [], [], [], []
        for i in range(1, count):
            rec = _records(files, old, f'operation-{i:04d}', binding)
            operation = rec['tool'],rec['action']
            _need(operation in ALLOWED and (previous is None or previous == rec['preflight']),
                  'interrupted color journal is discontinuous')
            previous = rec['readback']
            if operation == ('timeline_item_color','apply_bound_drx'): applied.append(rec)
            if operation == key: versions.append(rec)
            if operation == ('timeline','duplicate_color_child'): duplicates.append(rec)
            if operation == ('gallery_stills','export_grade'): grade_exports.append(rec)
            if operation == ('project_manager','export_recovery_project'): backups.append(rec)
        cut = params['item_index']
        rows = _rows(before)
        _need(previous == before and cut == len(rows)-1 and cut >= 0 and len(rows) == len(plan['shots'])
              and len(backups) == len(duplicates) == 1 and duplicates[0]['value']['id'] == ctx['timeline_id']
              and len(applied) == len(versions) == cut, 'interrupted version has no complete earlier cut coverage')
        claim = files.obj(parent/'source-color-execution-claim.json', parent)
        pointer = files.obj(parent/'source-color-execution-current.json', parent)
        _need(JOB.fullmatch(claim['child_job_id']) is not None, 'interrupted color child is invalid')
        child = _directory(work/claim['child_job_id'])
        failed_path = child/'source-color-operation.json'
        failed = files.obj(failed_path, child)
        _need(pointer == {'receipt_path':str(failed_path),'receipt_sha256':files.hashes[str(failed_path)]}
              and failed.get('status') == 'failed_requires_inspection' and failed.get('grade_applied') is bool(cut)
              and failed.get('visual_verified') is False and failed.get('parent_job_id') == parent.name
              and failed.get('working_timeline',{}).get('id') == ctx['timeline_id']
              and len(failed.get('applied', [])) == cut
              and not any(os.path.lexists(child/n) for n in ('assembly-plan.json','resolve-receipt.json',PIN)),
              'failed operation does not describe an unpublished current child')
        registered = workspace/'dist/Montage Agent Software Candidate v12.1 20261020.app/Contents/Resources/bridge/scripts/resources/source-color/native-cst-v2'
        backend = OfficialColorExecutionBackend(workspace, str(plan_path), digest, failed['prepared_receipt_path'],
                                                retained_template_root=registered)
        backend._check_anchors()
        _need(claim == {'child_job_id':child.name,'prepared_sha256':backend.prepared_sha}
              and failed.get('prepared_sha256') == backend.prepared_sha
              and backend.prepared.get('look') == 'natural_sdr'
              and before['project'] == backend.receipt['project']
              and duplicate_shape(before['structure']) == duplicate_shape(backend.baseline['structure']),
              'interrupted color preparation or owned child changed')
        backup_path = child/'BeforeTechnicalColor.drp'
        backup = backups[0]
        _need(backup['artifact']['path'] == failed.get('project_backup') == str(backup_path)
              and backup['value'].get('with_stills_and_luts') is True
              and params['name'] == 'OpenMontage Natural '+child.name[-12:], 'interrupted color backup or version differs')
        files.read(backup_path, root=child, expected=backup['artifact']['sha256'])
        proved_exports = []
        def grade_export(item, stage, index):
            folder = child/f'{stage}-grade-{index+1}'
            registered = [record for record in grade_exports if record['expected_context'] == ctx
                          and record['params']['timeline_item_id'] == item
                          and Path(record['params']['folder_path']) == folder]
            _need(len(registered) == 1, 'interrupted cut lacks its exact registered grade export')
            record = registered[0]
            artifacts = [a for a in record['artifact']['artifacts'] if a['format'] == 'drx']
            _need(len(artifacts) == 1 and Path(artifacts[0]['path']).parent == folder,
                  'interrupted cut export escaped its exact folder')
            artifact = artifacts[0]
            files.read(Path(artifact['path']), root=child, expected=artifact['sha256'])
            return record, artifact
        for i, (grade, version, receipt) in enumerate(zip(applied, versions, failed['applied'], strict=True)):
            item = rows[i]['timeline_item_id']
            _need(all(rec['expected_context'] == ctx and rec['params']['item_index'] == i
                      and rec['params']['timeline_item_id'] == item and rec['value'].get('success') is True
                      for rec in (grade,version))
                  and grade['params']['path'] == str(child/f'{i+1}.approved.drx')
                  and receipt.get('status') == 'native_readback_verified' and receipt.get('cut_index') == i+1
                  and receipt.get('timeline_item_id') == item and receipt.get('grade_version') == params['name']
                  and receipt.get('recipe') == backend.prepared['cuts'][i]['recipe'],
                  'an earlier cut lacks its exact owned color proof')
            files.read(Path(grade['params']['path']), root=child, expected=receipt['proof']['template_sha256'])
            capture_record, rendered_grade = grade_export(item, 'applied', i)
            _need(int(grade['operation_id'][-4:]) < int(capture_record['operation_id'][-4:])
                  and receipt['native_export'] == rendered_grade['path']
                  and receipt['proof']['native_export_sha256'] == rendered_grade['sha256'],
                  'an earlier applied grade differs from its native export')
            proved_exports.append({'timeline_item_id':item,'path':rendered_grade['path'],'sha256':rendered_grade['sha256']})
        prior_export, captured = grade_export(params['timeline_item_id'], 'duplicate', cut)
        neutral_path = Path(captured['path'])
        approved_path = child/f'{cut+1}.approved.drx'
        approved_sha = files.read(approved_path, root=child)
        _need(backend.prepared['cuts'][cut]['recipe'].get('source_conversion') is None,
              'interrupted cut requires a different color recovery proof')
        verify_native('neutral', str(neutral_path), str(prior_export['params']['record_frame']))
        verify_native('natural-authored', str(neutral_path), str(approved_path))
        for path, sha in {**backend.anchors, **backend.inputs}.items():
            files.read(Path(path), root=parent, expected=sha)
        for path, sha in backend.sources.items():
            files.read(Path(path), expected=sha, source=True)
        flags = dict.fromkeys(('full','inspection','view','source_color','grades','gallery'), True)
        spec, script, _ = compile_production_action('production','snapshot',flags,ctx)
        _need(not spec.writes, 'interrupted color read unexpectedly writes')
        async with OfficialMCP() as client:
            reads = [await client._fixed_script(script, timeout=55) for _ in range(2)]
        _need(reads[0] == reads[1] and reads[0]['context'] == ctx
              and client.close_evidence()['parent_exit_observed'] is True, 'interrupted color readbacks disagree')
        observed = reads[0]['value']
        version = verify_added_local_version(before, observed, params)
        files.finish()
        backend._check_anchors()
        _need(_stamp(lock.lstat()) == _stamp(info) and all(_owned_bytes(p) == value for p,value in authority.items()),
              'interrupted color evidence changed during readback')
        return {'format':'montage-interrupted-color-version-inspection-1',
                'job_id':parent.name,'plan_sha256':digest,'child_job_id':child.name,'journal':str(old),
                'pending_operation_id':prefix,'verified_cut_count':cut,'next_cut_index':cut+1,
                'target':params,'created_version':version,'context':ctx,'readback_sha256':hashlib.sha256(canonical(observed)).hexdigest(),
                'next_template':{'path':str(approved_path),'sha256':approved_sha},
                'pre_grade_backup':{'path':str(backup_path),'sha256':backup['artifact']['sha256']},
                'previous_grade_exports':proved_exports,
                'original_dispatch_sha256':files.hashes[str(old/f'{prefix}.dispatched.json')],
                'pinned_inputs':dict(files.hashes),'official_binary_sha256':binding['official_binary_sha256'],
                'authority_sha256':{p.name:sha for p,sha in authority_hash.items()},
                'original_retry_allowed':False,'write_authorized':False}


def interrupted_color_advice(workspace, plan_path, digest):
    """Project a narrowly eligible phase; the write route revalidates all evidence."""
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER, _owned_bytes
    from scripts.resolve_task_backend import _read

    try:
        work = Path(workspace)/'work'
        plan_path = Path(plan_path)
        parent = _directory(plan_path.parent)
        if os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER):
            return None
        active_path, session_path = [work/name for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)]
        active = _read(active_path)
        session = _read(session_path)
        old = _directory(active['journal_directory'])
        prefix = active['operation_id']
        if (old.parent != parent or not re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}',old.name)
                or not re.fullmatch(r'operation-[0-9]{4}',prefix)
                or active['format'] != 'montage-active-native-write-1' or active['backend'] != OFFICIAL
                or session['format'] != 'montage-official-native-session-1'
                or any(a['job_id'] != parent.name or a['plan_sha256'] != digest or a['journal_directory'] != str(old)
                       for a in (active,session))):
            return None
        pending = _read(old/f'{prefix}.prepared.json', 1024*1024)
        if ((pending['tool'],pending['action']) != ('timeline_item_color','add_bound_local_version')
                or pending['expected_context'] != active['expected_context']
                or _read(old/f'{prefix}.unknown.json') != {'status':'unknown','automatic_retry_allowed':False,
                                                          'failure':EMPTY_NATIVE_VERSION_REPLY}):
            return None
        index = pending['params']['item_index']
        rows = _rows(pending['preflight'])
        if type(index) is not int or index != len(rows)-1 or index < 0:
            return None
        close = _read(old/'unknown-client-close.json')
        if (close['client']['client_close_completed'] is not True or close['client']['parent_exit_observed'] is not True
                or close['active_authority_sha256'] != hashlib.sha256(_owned_bytes(active_path)[0]).hexdigest()
                or close['session_authority_sha256'] != hashlib.sha256(_owned_bytes(session_path)[0]).hexdigest()):
            return None
        owner = session['owner_pid']
        if type(owner) is not int or owner <= 0:
            return None
        try:
            os.kill(owner,0)
        except ProcessLookupError:
            pass
        else:
            return None
        continuation = old/'interrupted-version-cut-continuation'
        phase = 'last_cut_pending'
        if os.path.lexists(continuation):
            continuation = _directory(continuation)
            if (os.path.lexists(continuation/'unknown.json')
                    or _read(continuation/'verified.json', 1024*1024).get('status') != 'native_graph_read_back'
                    or _read(continuation/'client-close.json').get('parent_exit_observed') is not True):
                return None
            phase = 'checkpoint_pending'
            checkpoint = continuation/'checkpoint'
            if os.path.lexists(checkpoint):
                checkpoint = _directory(checkpoint)
                if any(checkpoint.glob('*.unknown.json')):
                    return None
                if os.path.lexists(checkpoint/'checkpoint-verified.json'):
                    _need(_read(checkpoint/'checkpoint-verified.json',1024*1024).get('status')
                          == 'interrupted_color_checkpoint_verified', 'interrupted checkpoint is unresolved')
                    phase = 'publication_pending'
                elif not all((checkpoint/f'{stem}.observed.json').is_file() for stem in ('last-cut','checkpoint')):
                    return None
        return {'source_color_resume_phase':phase,'source_color_resume_cut':index+1}
    except (ValueError,OSError,KeyError,TypeError,IndexError):
        return None


async def resume_interrupted_color(workspace, plan_path, digest):
    """Run each independently journalled recovery phase at most once."""
    advice = interrupted_color_advice(workspace,plan_path,digest)
    _need(advice is not None, 'no recoverable final cut for this task')
    phase = advice['source_color_resume_phase']
    if phase == 'last_cut_pending':
        await apply_interrupted_color_cut(workspace,plan_path,digest)
    if phase in ('last_cut_pending','checkpoint_pending'):
        await export_interrupted_color_checkpoint(workspace,plan_path,digest)
    return publish_interrupted_color_checkpoint(workspace,plan_path,digest)


async def apply_interrupted_color_cut(workspace, parent_plan_path, digest):
    """Dispatch only the approved grade into the already-created local version.

    The original unknown remains quarantined while the new operation is
    recorded independently. Further grade or delivery verification is required.
    """
    import fcntl
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER, _owned_bytes, _stamp
    from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY, operation_failure_evidence
    from scripts.resolve_pending_quarantine import _sync
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import _event, _sha

    basis = await inspect_interrupted_color_version(workspace, parent_plan_path, digest)
    workspace = _directory(workspace)
    work = workspace/'work'
    old = _directory(basis['journal'])
    attempt = old/'interrupted-version-cut-continuation'
    _need(not os.path.lexists(attempt), 'a previous cut continuation exists; inspect it without dispatching again')
    lock = work/'.resolve-internal-host.lock'
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as lease:
        info = os.fstat(lease.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
              and not info.st_mode & 0o077 and info.st_nlink == 1, 'unsafe interrupted color write lease')
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ctx = basis['context']
        item = basis['target']['timeline_item_id']
        template = Path(basis['next_template']['path'])
        original_dispatch = old/f"{basis['pending_operation_id']}.dispatched.json"

        def check_pins():
            _need(_stamp(lock.lstat()) == _stamp(info) and not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER)
                  and template.resolve(strict=True) == template and _sha(template) == basis['next_template']['sha256']
                  and _sha(original_dispatch) == basis['original_dispatch_sha256']
                  and _sha(OFFICIAL_BINARY) == basis['official_binary_sha256']
                  and all(Path(name).resolve(strict=True) == Path(name) and _sha(Path(name)) == sha
                          for name,sha in basis['pinned_inputs'].items())
                  and all(hashlib.sha256(_owned_bytes(work/name)[0]).hexdigest() == sha
                          for name,sha in basis['authority_sha256'].items()),
                  'interrupted color write evidence changed')

        flags = dict.fromkeys(('full','inspection','view','source_color','grades','gallery'), True)
        _, read_script, _ = compile_production_action('production','snapshot',flags,ctx)
        params = {**{k:basis['target'][k] for k in ('track_type','track_index','item_index','timeline_item_id','media_pool_item_id')},
                  'expected_version':basis['created_version'],'path':str(template),'expected_nodes':3}
        check_pins()
        async with OfficialMCP() as client:
            readback = [await client._fixed_script(read_script, timeout=55) for _ in range(2)]
            before = readback[0]['value']
            _need(readback[0] == readback[1] and readback[0]['context'] == ctx
                  and hashlib.sha256(canonical(before)).hexdigest() == basis['readback_sha256'],
                  'live version differs from its bound interruption')
            action, script, action_sha = compile_production_action('timeline_item_color','apply_bound_drx',params,ctx,preflight=before)
            _need(action.writes, 'interrupted grade dispatch no longer matches its write template')
            attempt.mkdir(mode=0o700)
            _sync(old)
            record = {'format':'montage-interrupted-color-cut-attempt-1','job_id':basis['job_id'],
                      'plan_sha256':digest,'basis':basis,'action':'apply_bound_drx',
                      'template_sha256':action_sha,'params':params,'context':ctx,'preflight':before}
            _event(attempt/'prepared.json', record)
            check_pins()
            _event(attempt/'dispatched.json', record)
            _sync(attempt)
            try:
                response = await client._fixed_script(script, timeout=55)
                after = await client._fixed_script(read_script, timeout=55)
                _event(attempt/'observed.json', {'response':response,'snapshot':after})
                expected = copy.deepcopy(before)
                graph = after['value']['grades'][item]['item']['node_graph']
                expected['grades'][item]['item']['node_graph'] = graph
                _need(response == {'context':ctx,'value':{'success':True,'timeline_item_id':item,
                            'path':str(template),'source':'item','version':basis['created_version']}}
                      and after == {'context':ctx,'value':expected} and graph.get('num_nodes') == params['expected_nodes']
                      and after == await client._fixed_script(read_script, timeout=55),
                      'supplemental grade did not uniquely change its owned node graph')
                check_pins()
                _event(attempt/'verified.json',{'status':'native_graph_read_back','grade_artifact_verified':False,
                                              'visual_verified':False,'snapshot':after['value']})
            except BaseException as error:
                _event(attempt/'unknown.json',{'status':'unknown','automatic_retry_allowed':False,
                                              'failure':operation_failure_evidence(error)})
                raise
        _need(client.close_evidence()['parent_exit_observed'] is True, 'supplemental grade client close needs inspection')
        _event(attempt/'client-close.json',client.close_evidence())
        _sync(attempt)
        return {'status':'native_graph_read_back','cut_index':basis['next_cut_index'],'protected_cut_count':basis['verified_cut_count'],
                'journal':str(attempt),'grade_artifact_verified':False,'visual_verified':False}


async def export_interrupted_color_checkpoint(workspace, parent_plan_path, digest):
    """Read back every applied grade without reapplying any of them."""
    import fcntl
    from scripts.openmontage_natural_color import verify_graph
    from scripts.openmontage_source_color_execution import verify_roundtrip_grade_content
    from scripts.resolve_gallery_backend import native_drx_artifact
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER, _owned_bytes, _stamp
    from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY, operation_failure_evidence
    from scripts.resolve_offline_drx import offline_drx
    from scripts.resolve_pending_quarantine import _sync
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import _drp_artifact, _event, _sha
    from scripts.resolve_task_backend import _read

    workspace = _directory(workspace)
    work = workspace/'work'
    plan_path, plan = _plan(workspace, parent_plan_path, digest)
    lock = work/'.resolve-internal-host.lock'
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as lease:
        info = os.fstat(lease.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
              and not info.st_mode & 0o077 and info.st_nlink == 1, 'unsafe interrupted color checkpoint lease')
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        active = _read(work/ACTIVE_NATIVE_WRITE)
        old = _directory(active['journal_directory'])
        _need(old.parent == plan_path.parent and active['plan_sha256'] == digest, 'interrupted checkpoint belongs to another task')
        continuation = _directory(old/'interrupted-version-cut-continuation')
        pending, verified, close = [_read(continuation/name, 1024*1024) for name in
                                    ('prepared.json','verified.json','client-close.json')]
        _need(_read(continuation/'dispatched.json', 1024*1024) == pending
              and not os.path.lexists(continuation/'unknown.json')
              and verified['status'] == 'native_graph_read_back'
              and verified['grade_artifact_verified'] is False
              and close['parent_exit_observed'] is True, 'supplemental grade has unresolved authority')
        basis = pending['basis']
        current = verified['snapshot']
        observation = _read(continuation/'observed.json')
        ctx = basis['context']
        flags = dict.fromkeys(('full','inspection','view','source_color','grades','gallery'), True)
        _, read_script, _ = compile_production_action('production','snapshot',flags,ctx)
        rows = _rows(current)
        cut = basis['next_cut_index']
        item = basis['target']['timeline_item_id']
        _need(observation['snapshot'] == {'context':ctx,'value':current}
              and current['context'] == ctx and current['rendering'] is False
              and current['view']['page'] == 'color'
              and cut == len(rows) == len(plan['shots'])
              and rows[cut-1]['timeline_item_id'] == item, 'checkpoint requires complete ordered cut coverage')
        last = _read(old/f"{basis['pending_operation_id']}.prepared.json")
        before = last['preflight']
        after_version = pending['preflight']
        verify_added_local_version(before,after_version,basis['target'])
        only_grade = copy.deepcopy(after_version)
        only_grade['grades'][item]['item']['node_graph'] = current['grades'][item]['item']['node_graph']
        _need(only_grade == current and observation['response']['value']['version'] == basis['created_version'],
              'supplemental write changed another timeline field')

        def check_pins():
            _need(_stamp(lock.lstat()) == _stamp(info) and not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER)
                  and _sha(OFFICIAL_BINARY) == basis['official_binary_sha256']
                  and all(Path(name).resolve(strict=True) == Path(name) and _sha(Path(name)) == sha
                          for name,sha in basis['pinned_inputs'].items())
                  and all(hashlib.sha256(_owned_bytes(work/name)[0]).hexdigest() == sha
                          for name,sha in basis['authority_sha256'].items()), 'checkpoint evidence changed')

        directory = continuation/'checkpoint'
        retained = os.path.lexists(directory)
        if retained:
            _need(_directory(directory) == directory and not any(directory.glob('*.unknown.json'))
                  and (directory/'last-cut.observed.json').is_file()
                  and (directory/'checkpoint.observed.json').is_file()
                  and not os.path.lexists(directory/'checkpoint-verified.json'),
                  'checkpoint export already attempted without both readbacks; do not replay')
        grade_frame = rows[cut-1]['start'] + rows[cut-1]['duration']//2
        from scripts.resolve_gallery_backend import frame_timecode
        timecode = frame_timecode(grade_frame,current['inspection']['timeline_frame_rate'],
                                  drop=';' in current['structure']['start_timecode'])
        _need(timecode == current['view']['timecode'], 'supplemental grade playhead is outside its verified middle frame')
        archive = directory/'CurrentGradeReadback.drp'
        native_folder = directory/'LastCut'
        async with OfficialMCP() as client:
            async def snapshot():
                return await client._fixed_script(read_script, timeout=55)
            expected = {'context':ctx,'value':current}
            _need(await snapshot() == await snapshot() == expected, 'completed grade copy changed before export')
            check_pins()
            if not retained:
                directory.mkdir(mode=0o700)
                native_folder.mkdir(mode=0o700)
                _sync(continuation)
            _directory(native_folder)
            async def export(stem, tool, action, params):
                spec, script, sha = compile_production_action(tool,action,params,ctx,preflight=current)
                _need(spec.writes and await snapshot() == expected, 'checkpoint export context changed before dispatch')
                check_pins()
                record = {'tool':tool,'action':action,'context':ctx,'params':params,
                          'template_sha256':sha,'preflight_sha256':hashlib.sha256(canonical(current)).hexdigest()}
                if retained:
                    result = _read(directory/f'{stem}.observed.json')
                    _need(_read(directory/f'{stem}.dispatched.json') == record and result['context'] == ctx
                          and result['value'].get('success') is True, 'retained checkpoint ACK differs from its dispatch')
                    return result['value']
                _event(directory/f'{stem}.dispatched.json',record)
                _sync(directory)
                try:
                    result = await client._fixed_script(script, timeout=55)
                    _need(result['context'] == ctx and result['value'].get('success') is True
                          and await snapshot() == expected, 'checkpoint export changed the native working copy')
                    _event(directory/f'{stem}.observed.json',result)
                    return result['value']
                except BaseException as error:
                    _event(directory/f'{stem}.unknown.json',{'failure':operation_failure_evidence(error),
                                                             'automatic_retry_allowed':False})
                    raise
            location = {k:basis['target'][k] for k in ('track_type','track_index','item_index','timeline_item_id','media_pool_item_id')}
            native = await export('last-cut','gallery_stills','export_grade',
                      {**location,'record_frame':grade_frame,'timecode':timecode,'folder_path':str(native_folder),
                       'prefix':'ContinuedGrade','album_name':current['gallery']['current_album_name']})
            _need(native.get('export_succeeded') is True and native.get('temporary_still_deleted') is True
                  and native.get('timeline_item_id') == item, 'last cut Gallery export is incomplete')
            candidates = list(native_folder.glob('ContinuedGrade*.drx'))
            _need(len(candidates) == 1, 'last cut Gallery export is ambiguous')
            last_grade = native_drx_artifact(candidates[0])
            actual = await offline_drx('parse', {'drxPath':last_grade['path']})
            approved = await offline_drx('parse', {'drxPath':basis['next_template']['path']})
            verify_graph(actual)
            await verify_roundtrip_grade_content(actual,approved,natural=True,basis_guard=None,cut_index=cut,
                                                 candidate={'timeline_item_id':item},native_path=last_grade['path'])
            result = await export('checkpoint','project_manager','export_recovery_project',
                      {'name':current['project']['name'],'path':str(archive),'expected_project_id':ctx['project_id']})
            _need(result.get('project_id') == ctx['project_id'] and result.get('with_stills_and_luts') is True,
                  'checkpoint did not export the owned full project')
        _need(client.close_evidence()['parent_exit_observed'] is True, 'checkpoint export client did not close')
        artifact = _drp_artifact(archive,ctx['project_id'])
        receipt = _read(plan_path.parent/'resolve-receipt.json')
        proof = verify_color_checkpoint(workspace,
            checkpoint={k:artifact[k] for k in ('path','sha256')},original_backup=basis['pre_grade_backup'],
            project_id=ctx['project_id'],timeline_ids={'source':receipt['source_timeline']['id'],
                'parent':receipt['working_timeline']['id'],'child':ctx['timeline_id']},
            expected_items=[row['timeline_item_id'] for row in rows],expected_version_name=basis['created_version']['versionName'],
            grade_exports=[*basis['previous_grade_exports'],
                           {**{k:last_grade[k] for k in ('path','sha256')},'timeline_item_id':item}])
        check_pins()
        _event(directory/'checkpoint-verified.json',{'status':'interrupted_color_checkpoint_verified','checkpoint':artifact,
               'proof':proof,'original_retry_allowed':False,'visual_verified':False,'write_authorized':False})
        _sync(directory)
        return {'status':'interrupted_color_checkpoint_verified','verified_cuts':cut,'directory':str(directory)}


def publish_interrupted_color_checkpoint(workspace, parent_plan_path, digest):
    """Expose a fully checked cut continuation through the normal recovery job."""
    import fcntl
    from scripts.resolve_delivery_restart import _rename_exclusive
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER, _owned_bytes, _stamp
    from scripts.resolve_pending_quarantine import _sync
    from scripts.resolve_production_backend import _event
    from scripts.resolve_task_backend import _read

    workspace = _directory(workspace)
    work = workspace/'work'
    plan_path,_ = _plan(workspace,parent_plan_path,digest)
    lock = work/'.resolve-internal-host.lock'
    fd = os.open(lock,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as lease:
        info = os.fstat(lease.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
              and not info.st_mode & 0o077 and info.st_nlink == 1, 'unsafe interrupted checkpoint publication lease')
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        marker = work/DELIVERY_RETIREMENT_BLOCKER
        _need(_stamp(lock.lstat()) == _stamp(info) and not os.path.lexists(marker), 'interrupted checkpoint publication is occupied')
        active, session = [work/name for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)]
        authority = {p:_owned_bytes(p) for p in (active,session)}
        native = _read(active)
        old = _directory(native['journal_directory'])
        _need(old.parent == plan_path.parent and native['plan_sha256'] == digest, 'interrupted checkpoint is outside the current task')
        directory = _directory(old/'interrupted-version-cut-continuation'/'checkpoint')
        for path, name in ((active,'original-active.json'),(session,'original-session.json')):
            destination = directory/name
            if not os.path.lexists(destination): _create(destination,authority[path][0])
            _need(_owned_bytes(destination)[0] == authority[path][0], 'archived color authority differs')
        failure = _read(plan_path.parent/'source-color-execution-current.json')['receipt_path']
        proof = inspect_recovery_basis(workspace,str(plan_path),digest,failure,directory,
                                       verify_sources=True,allow_pending_read=True)
        _need(_stamp(lock.lstat()) == _stamp(info)
              and all(_owned_bytes(p) == value for p,value in authority.items()), 'live authority changed before publication')
        job = work/('openmontage-app-'+uuid.uuid4().hex)
        _event(marker,{'format':'montage-interrupted-color-publication-1','job_id':plan_path.parent.name,
                       'plan_sha256':digest,'checkpoint_directory':str(directory),'reserved_job_id':job.name})
        _sync(work)
        retired = directory/'retired-authority'
        retired.mkdir(mode=0o700)
        moved = []
        try:
            for path in (session,active):
                target = retired/path.name
                _rename_exclusive(path,target)
                moved.append((path,target))
                _need(_owned_bytes(target)[0] == authority[path][0],'retired color authority differs')
                _sync(work)
                _sync(retired)
            job.mkdir(mode=0o700)
            result = _finish_checkpoint_recovery_locked(workspace,job,str(plan_path),digest,proof)
        except BaseException:
            if not os.path.lexists(job/SEAL):
                for path,target in reversed(moved):
                    _rename_exclusive(target,path)
                    _sync(work)
            raise
        _rename_exclusive(marker,retired/'publication-guard.json')
        _sync(work)
        _sync(retired)
        return result


def _export(files, workspace, parent, digest, directory, context):
    directory = _directory(directory)
    _need(directory.is_relative_to(workspace/'work')
          and re.fullmatch(r'native-independent-grade-readback-[0-9a-f]{32}',directory.name), 'invalid export journal')
    expected = {'binding.json','business-result.json','retired-authority.json','CurrentGradeReadback.drp',
                *(f'operation-0001.{s}.json' for s in ('prepared','dispatched','observed','verified','authority'))}
    _need({p.name for p in directory.iterdir()} == expected, 'export journal is partial or ambiguous')
    binding = files.obj(directory/'binding.json', directory)
    _need(binding.get('format') == 'montage-independent-grade-readback-1'
          and binding.get('backend') == OFFICIAL and binding.get('job_id') == parent.name
          and binding.get('plan_path') == str(parent/'assembly-plan.json') and binding.get('plan_sha256') == digest
          and binding.get('journal_directory') == str(directory) and binding.get('expected_context') == context,
          'export is not bound to this parent and owned child')
    retired = files.obj(directory/'retired-authority.json', directory)
    _need(retired.get('format') == 'montage-official-native-session-1'
          and all(retired.get(k) == x for k,x in binding.items() if k != 'format'), 'export session did not close')
    v = _records(files,directory,'operation-0001',binding,independent=True)
    before, after = v.get('preflight'), v.get('readback')
    response = v.get('response',{})
    _need((v.get('tool'),v.get('action')) == ('project_manager','export_recovery_project')
          and v.get('expected_context') == context and before == after and before.get('context') == context
          and after.get('rendering') is False and response.get('context') == context
          and response.get('value',{}).get('success') is True
          and response['value'].get('project_id') == context['project_id']
          and response['value'].get('with_stills_and_luts') is True, 'export has no exact native ACK/readback')
    artifact = v.get('artifact',{})
    _need(artifact.get('path') == str(directory/'CurrentGradeReadback.drp')
          and v['params'] == {'name':after['project']['name'],'path':artifact['path'],
                              'expected_project_id':context['project_id']}
          and artifact.get('project_id') == context['project_id'] and artifact.get('crc_verified') is True
          and artifact.get('with_stills_and_luts') is True and artifact.get('restore_import_tested') is False,
          'export artifact is outside its owned full-checkpoint operation')
    outcome = files.obj(directory/'business-result.json',directory)
    _need(outcome.get('status') == 'independent_current_owned_project_export_verified'
          and outcome.get('native_operations') == 1 and outcome.get('grade_mutations') == 0
          and outcome.get('new_timelines') == 0 and outcome.get('artifact') == artifact
          and outcome.get('context') == context and outcome.get('view_preserved') is True
          and outcome.get('failed_claim_and_unknown_preserved') is True, 'independent export business did not close')
    return outcome, after, artifact


def _interrupted_checkpoint_basis(files, workspace, parent, plan_path, plan, digest, failed_path, base, roles,
                                  directory, *, verify_sources):
    """Rebuild the proof of a single supplemental cut from retained artifacts."""
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import _drp_artifact

    continuation = _directory(directory.parent)
    old = _directory(continuation.parent)
    _need(old.parent == parent and re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}',old.name)
          and directory.name == 'checkpoint' and continuation.name == 'interrupted-version-cut-continuation',
          'checkpoint is outside the original quarantined execution')
    pending = files.obj(continuation/'prepared.json', continuation)
    _need(files.obj(continuation/'dispatched.json', continuation) == pending
          and not any(continuation.glob('*.unknown.json')) and not any(directory.glob('*.unknown.json')),
          'supplemental grade or checkpoint still has an unknown operation')
    applied = files.obj(continuation/'verified.json', continuation)
    response = files.obj(continuation/'observed.json', continuation)
    client_close = files.obj(continuation/'client-close.json', continuation)
    basis = pending['basis']
    expected_context = {'project_id':base.owned_project_id,'timeline_id':roles['child']}
    version = basis['created_version']
    state = applied['snapshot']
    _need(pending['job_id'] == basis['job_id'] == parent.name and pending['plan_sha256'] == basis['plan_sha256'] == digest
          and basis['child_job_id'] == failed_path.parent.name and pending['context'] == basis['context'] == expected_context
          and applied['status'] == 'native_graph_read_back' and client_close['parent_exit_observed'] is True
          and basis['original_retry_allowed'] is basis['write_authorized'] is False,
          'supplemental grade journal does not close on this exact job')
    params = pending['params']
    prefix = basis['pending_operation_id']
    original = files.obj(old/f'{prefix}.prepared.json', old)
    unknown = files.obj(old/f'{prefix}.unknown.json', old)
    files.read(old/f'{prefix}.dispatched.json', root=old, expected=basis['original_dispatch_sha256'])
    closed = files.obj(old/'unknown-client-close.json', old)
    archived = {ACTIVE_NATIVE_WRITE:'original-active.json', OFFICIAL_NATIVE_SESSION:'original-session.json'}
    for name, saved in archived.items():
        files.read(directory/saved, root=directory, expected=basis['authority_sha256'][name])
    _need(closed['active_authority_sha256'] == basis['authority_sha256'][ACTIVE_NATIVE_WRITE]
          and closed['session_authority_sha256'] == basis['authority_sha256'][OFFICIAL_NATIVE_SESSION]
          and closed['client']['client_close_completed'] is closed['client']['parent_exit_observed'] is True
          and unknown == {'status':'unknown','automatic_retry_allowed':False,'failure':EMPTY_NATIVE_VERSION_REPLY}
          and original['params'] == basis['target'], 'original AddVersion quarantine changed')
    _need(verify_added_local_version(original['preflight'], pending['preflight'], original['params']) == version,
          'supplemental grade lacks the original verified version transition')
    spec, _, sha = compile_production_action('timeline_item_color','apply_bound_drx',params,expected_context,
                                               preflight=pending['preflight'])
    _need(spec.writes and pending['template_sha256'] == sha, 'supplemental grade template differs')
    item = params['timeline_item_id']
    expected = copy.deepcopy(pending['preflight'])
    graph = state['grades'][item]['item']['node_graph']
    expected['grades'][item]['item']['node_graph'] = graph
    rows = _rows(state)
    _need(response == {'response':{'context':expected_context,'value':{'success':True,'timeline_item_id':item,
              'path':params['path'],'source':'item','version':version}},
              'snapshot':{'context':expected_context,'value':expected}}
          and state == expected and state['context'] == expected_context and state['rendering'] is False
          and graph.get('num_nodes') == params['expected_nodes'] == 3
          and params['item_index'] == len(rows)-1 and item == rows[-1]['timeline_item_id']
          and len(rows) == len(plan['shots']) == basis['next_cut_index'],
          'supplemental grade no longer proves the last owned cut')
    checkpoint = files.obj(directory/'checkpoint-verified.json', directory)
    artifact = checkpoint['checkpoint']
    _need(checkpoint['status'] == 'interrupted_color_checkpoint_verified'
          and checkpoint['original_retry_allowed'] is checkpoint['visual_verified'] is checkpoint['write_authorized'] is False
          and artifact['path'] == str(directory/'CurrentGradeReadback.drp'), 'checkpoint verification changed')
    for name in ('last-cut','checkpoint'):
        dispatch = files.obj(directory/f'{name}.dispatched.json',directory)
        observation = files.obj(directory/f'{name}.observed.json',directory)
        spec,_,template = compile_production_action(dispatch['tool'],dispatch['action'],dispatch['params'],expected_context,
                                                    preflight=state)
        _need(spec.writes and dispatch['context'] == observation['context'] == expected_context
              and observation['value']['success'] is True and dispatch['template_sha256'] == template
              and dispatch['preflight_sha256'] == hashlib.sha256(canonical(state)).hexdigest(), 'checkpoint export acknowledgement changed')
        if name == 'last-cut':
            _need((dispatch['tool'],dispatch['action']) == ('gallery_stills','export_grade')
                  and dispatch['params']['timeline_item_id'] == observation['value']['timeline_item_id'] == item
                  and dispatch['params']['folder_path'] == str(directory/'LastCut')
                  and observation['value']['temporary_still_deleted'] is True
                  and observation['value']['export_succeeded'] is True,'last cut export differs from its exact dispatch')
        else:
            _need((dispatch['tool'],dispatch['action']) == ('project_manager','export_recovery_project')
                  and dispatch['params']['path'] == artifact['path']
                  and observation['value']['project_id'] == expected_context['project_id']
                  and observation['value']['with_stills_and_luts'] is True, 'checkpoint export differs from its exact dispatch')
    _need(_drp_artifact(Path(artifact['path']),expected_context['project_id']) == artifact, 'checkpoint artifact identity changed')
    expected_items = [row['timeline_item_id'] for row in rows]
    proof_inputs = checkpoint['proof']['input_sha256']
    final = [Path(p) for p in proof_inputs if Path(p).parent == directory/'LastCut' and Path(p).suffix == '.drx']
    _need(len(final) == 1 and [r['timeline_item_id'] for r in basis['previous_grade_exports']] == expected_items[:-1],
          'supplemental checkpoint lost original applied cut coverage')
    proof = verify_color_checkpoint(workspace,checkpoint={k:artifact[k] for k in ('path','sha256')},
        original_backup=basis['pre_grade_backup'], project_id=base.owned_project_id,timeline_ids=roles,
        expected_items=expected_items,expected_version_name=version['versionName'],
        grade_exports=[*basis['previous_grade_exports'],
                       {'path':str(final[0]),'sha256':proof_inputs[str(final[0])],'timeline_item_id':item}])
    _need(_recovery_record_matches({'checkpoint_proof':checkpoint['proof']},{'checkpoint_proof':proof}),
          'supplemental checkpoint no longer reproduces every grade body and version')
    sources = base.sources
    _need({p:basis['pinned_inputs'].get(p) for p in sources} == sources,
          'supplemental source bindings differ from the parent plan')
    for path, sha in basis['pinned_inputs'].items():
        if path in sources:
            if verify_sources: files.read(Path(path), expected=sha, source=True)
        else:
            files.read(Path(path), root=workspace/'work', expected=sha)
    for path, sha in proof['input_sha256'].items():
        files.read(Path(path), root=workspace/'work', expected=sha)
    files.finish()
    return {'parent_job_id':parent.name,'failed_child_job_id':failed_path.parent.name,'plan':copy.deepcopy(plan),
        'parent_receipt':copy.deepcopy(base.receipt),'parent_baseline':copy.deepcopy(base.baseline),
        'snapshot':copy.deepcopy(state),'roles':roles,'checkpoint':artifact,'checkpoint_proof':proof,
        'pipeline':copy.deepcopy(base.prepared['pipeline']),'color_policy':base.prepared['color_policy'],
        'style_card_sha256':base.prepared['style_card_sha256'],
        'source_conversion_applied':base.prepared.get('source_conversion_applied',False),'sources':copy.deepcopy(sources),
        'inputs':{p:s for p,s in files.hashes.items() if p not in sources},'stamps':dict(files.stamps),
        'origin':{'parent_plan_path':str(plan_path),'failed_receipt_path':str(failed_path),
                  'export_directory':str(directory)},'write_authorized':False}


def inspect_recovery_basis(workspace, parent_plan_path, digest, failed_receipt_path, export_directory,
                           *, verify_sources=False, allow_pending_read=False):
    """Derive an adoption basis without creating a task or touching Resolve."""
    workspace = _directory(workspace)
    if not allow_pending_read:_idle(workspace)
    files = _RecoveryFiles()
    plan_path, plan = _plan(workspace,parent_plan_path,digest); parent = _directory(plan_path.parent)
    _need(JOB.fullmatch(parent.name) and task_backend(workspace,str(plan_path),digest)['backend'] == OFFICIAL,
          'parent is not an immutable official task')
    files.obj(plan_path,parent); parent_receipt = files.obj(parent/'resolve-receipt.json',parent)
    failed_path = Path(failed_receipt_path); failed_child = _directory(failed_path.parent)
    _need(failed_child.parent == workspace/'work' and JOB.fullmatch(failed_child.name)
          and failed_path.name == 'source-color-operation.json' and failed_child != parent,
          'failure must belong to another exact generated child')
    failed = files.obj(failed_path,failed_child)
    _need(failed.get('format') == 'openmontage-source-color-execution-1'
          and failed.get('status') == 'failed_requires_inspection' and failed.get('parent_job_id') == parent.name
          and failed.get('receipt_path') == str(failed_path) and failed.get('plan_sha256') == digest
          and failed.get('grade_applied') is True and failed.get('visual_verified') is False,
          'only a known applied, failed color child can be adopted')
    _need(not any(os.path.lexists(failed_child/n) for n in ('assembly-plan.json','resolve-receipt.json',PIN)),
          'failed child already has a canonical publication')
    # Historic preparation may name the signed candidate's packaged copy of
    # this fixed registry. Only this read-only recovery binder accepts it;
    # validate_preparation checks the exact path and registered file hash.
    retained = workspace/'dist/Montage Agent Software Candidate v12.1 20261020.app/Contents/Resources/bridge/scripts/resources/source-color/native-cst-v2'
    base = OfficialColorExecutionBackend(workspace,str(plan_path),digest,failed['prepared_receipt_path'],
                                         retained_template_root=retained)
    base._check_anchors()
    _need(failed.get('prepared_sha256') == base.prepared_sha
          and parent_receipt == base.receipt and not any(k.endswith('_variant') for k in parent_receipt),
          'recovery parent/preparation lineage differs')
    _need(all(failed.get(k) == base.prepared.get(k) for k in
              ('color_policy','style_card','style_card_sha256','source_conversion_applied')),
          'failed operation no longer describes the prepared look')
    claim = files.obj(parent/'source-color-execution-claim.json',parent)
    pointer = files.obj(parent/'source-color-execution-current.json',parent)
    _need(claim == {'child_job_id':failed_child.name,'prepared_sha256':base.prepared_sha}
          and pointer == {'receipt_path':str(failed_path),'receipt_sha256':files.hashes[str(failed_path)]},
          'failed claim/current pointer changed')
    roles = {'source':base.source_id,'parent':base.parent_id,'child':failed['working_timeline']['id']}
    _need(len(set(roles.values())) == 3, 'owned timeline identities overlap')
    context = {'project_id':base.owned_project_id,'timeline_id':roles['child']}
    export_directory = Path(export_directory)
    if export_directory.parent.name == 'interrupted-version-cut-continuation':
        result = _interrupted_checkpoint_basis(files,workspace,parent,plan_path,plan,digest,failed_path,base,roles,
                                               _directory(export_directory),verify_sources=verify_sources)
        if not allow_pending_read:_idle(workspace)
        return result
    exported, snapshot, checkpoint = _export(files,workspace,parent,digest,export_directory,context)
    _need(snapshot['project'] == parent_receipt['project'] and len(snapshot['timelines']) == 3
          and {t['id'] for t in snapshot['timelines']} == set(roles.values())
          and duplicate_shape(snapshot['structure']) == duplicate_shape(base.baseline['structure']),
          'exported child is not the preserved assembly duplicate')
    preserved = exported.get('preserved_failed_inputs')
    _need(isinstance(preserved,dict) and len(preserved) == 4, 'export lost the preserved failure boundary')
    for path,sha in preserved.items():files.read(path,root=workspace/'work',expected=sha)
    required = {str(p):files.hashes[str(p)] for p in
                (failed_path,parent/'source-color-execution-claim.json',parent/'source-color-execution-current.json')}
    _need(required.items() <= preserved.items(), 'export did not preserve this exact failed operation/claim/pointer')
    unknowns = [Path(p) for p in preserved if p.endswith('.unknown.json')]
    _need(len(unknowns) == 1, 'recovery requires one quarantined native operation')
    unknown_path = unknowns[0]; old = _directory(unknown_path.parent)
    _need(old.parent == parent and re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}',old.name),
          'unknown is outside the original execution')
    unknown = files.obj(unknown_path,old); prefix = unknown_path.name.removesuffix('.unknown.json')
    match = re.fullmatch(r'operation-([0-9]{4})',prefix)
    _need(match is not None and unknown.get('status') == 'unknown'
          and unknown.get('automatic_retry_allowed') is False, 'original unknown may not be retried')
    count = int(match[1]); _need(1 < count <= 512,'invalid partial operation count')
    pending = files.obj(old/f'{prefix}.prepared.json',old)
    key=(pending.get('tool'),pending.get('action'))
    seek_recovery = key == ('timeline_markers','seek_bound_frame')
    source_recovery = key == SOURCE_SELECTION
    navigation_recovery = seek_recovery or source_recovery
    binding = files.obj(old/'binding.json',old)
    failure = None if navigation_recovery else files.obj(old/'business-failed.json',old)
    _need(binding.get('backend') == OFFICIAL and binding.get('purpose') == 'apply_source_color'
          and binding.get('job_id') == parent.name and binding.get('plan_path') == str(plan_path)
          and binding.get('plan_sha256') == digest
          and binding.get('source_bindings_sha256') == hashlib.sha256(canonical(base.sources)).hexdigest()
          and (navigation_recovery or failure.get('status') == 'failed_requires_inspection'
               and failure.get('native_operations') == count and failure.get('native_outcome_unknown') is True
               and failure.get('retry_allowed') is False)
          and not any((old/n).exists() for n in ('publication.prepared.json','publication.verified.json','business-result.json')),
          'original execution is not an isolated failed attempt')
    expected = {f'operation-{i:04d}.{s}.json' for i in range(1,count)
                for s in ('prepared','dispatched','observed','verified','authority')}
    expected |= {f'{prefix}.{s}.json' for s in ('prepared','dispatched','unknown','quarantined-authority')}
    if source_recovery:expected.add(f'{prefix}.observed.json')
    actual = {p.name for p in old.glob('operation-*.json') if not p.name.endswith('.image-health.json')}
    _need(actual == expected, 'partial execution journal is ambiguous')
    dispatched_path=old/f'{prefix}.dispatched.json'
    dispatched = files.obj(dispatched_path,old)
    quarantined = files.obj(old/f'{prefix}.quarantined-authority.json',old)
    pending_context=context
    if navigation_recovery:
        pending_context={'project_id':context['project_id'],'timeline_id':roles['parent']}
        witness=files.obj(old/(SEEK_WITNESS if seek_recovery else SOURCE_WITNESS),old)
        _need(witness.get('dispatch_sha256')==files.hashes[str(dispatched_path)], 'navigation dispatch changed')
        if seek_recovery:_verify_parent_seek(pending,unknown,pending_context,witness)
        archived_session=old/'quarantined-seek-session.json'
        session=files.obj(archived_session,old)
        close=files.obj(old/'unknown-client-close.json',old)
        _need(close.get('active_authority_sha256')==files.hashes[str(old/f'{prefix}.quarantined-authority.json')]
              and close.get('session_authority_sha256')==files.hashes[str(archived_session)]
              and close.get('client',{}).get('client_close_completed') is True
              and close.get('client',{}).get('parent_exit_observed') is True
              and session.get('format')=='montage-official-native-session-1'
              and all(session.get(k)==quarantined.get(k) for k in
                      ('journal_directory','job_id','plan_sha256')),
              'retired seek authority differs from the original client close')
    else:
        _need((pending.get('tool'),pending.get('action')) == ('gallery_stills','export_grade')
              and pending.get('expected_context') == context,'unknown must be the final Gallery observation')
    _need(all(dispatched.get(k) == x for k,x in pending.items()), 'original dispatch changed')
    _need(all(quarantined.get(k) == x for k,x in {'format':'montage-active-native-write-1',
        'backend':OFFICIAL,'job_id':parent.name,'plan_sha256':digest,'operation_id':prefix,
        'journal_directory':str(old),'expected_context':pending_context}.items()),
        'original unknown authority has not been separately quarantined')
    applied = {}; finals = {}; backup = None; duplicated = []; previous = None; previous_source = None
    rows = _rows(snapshot); ids = [r['timeline_item_id'] for r in rows]
    _need(len(rows) == len(plan['shots']) and len(set(ids)) == len(ids), 'incomplete owned child items')
    original_ids = {r['timeline_item_id'] for r in _rows(base.baseline)}
    original_ids |= {r['timeline_item_id'] for r in _rows({'structure':base.source_baseline})}
    _need(original_ids.isdisjoint(ids), 'child timeline items alias original source or parent objects')
    for i in range(1,count):
        v = _records(files,old,f'operation-{i:04d}',binding)
        before, after = v['preflight'],v['readback']; key = (v['tool'],v['action'])
        _need(key in ALLOWED and (previous is None or previous == before), 'original native chain is discontinuous')
        for state in (before,after):
            _need(state['context']['project_id'] == context['project_id']
                  and state['context']['timeline_id'] in roles.values()
                  and state['structure']['id'] == state['context']['timeline_id']
                  and state['rendering'] is False, 'original operation used another native context')
        previous = after
        if after['context']['timeline_id']==roles['source']:previous_source=after
        if key == ('timeline_item_color','apply_bound_drx'):
            item = v['params']['timeline_item_id']
            _need(item in ids and item not in applied and v['value'].get('success') is True
                  and v['expected_context'] == context,'grade applications are not exact known successes')
            applied[item] = v
        elif key == ('gallery_stills','export_grade') and v['expected_context'] == context:
            item = v['params']['timeline_item_id']
            folder = Path(v['params']['folder_path'])
            if folder.parent == failed_child and folder.name.startswith('final-grade-'):
                _need(item in ids and item not in finals, 'ambiguous final grade export')
                artifacts = [a for a in v.get('artifact',{}).get('artifacts',[]) if a.get('format') == 'drx']
                _need(len(artifacts) == 1, 'final export has no exact DRX')
                a = artifacts[0]; _need(Path(a['path']).parent == folder, 'final grade left its owned folder')
                finals[item] = {'path':a['path'],'sha256':a['sha256'],'timeline_item_id':item}
        elif key == ('project_manager','export_recovery_project'):
            _need(backup is None and v['value'].get('success') is True
                  and v['value'].get('with_stills_and_luts') is True, 'original full backup is ambiguous')
            backup = {k:v['artifact'][k] for k in ('path','sha256')}
        elif key == ('timeline','duplicate_color_child'):duplicated.append(v)
    if source_recovery:
        _need(previous_source is not None,'previous source state is missing')
        _verify_source_selection(pending,unknown,previous_source,files.obj(old/f'{prefix}.observed.json',old),witness)
    _need(previous == pending.get('preflight') and len(duplicated) == 1
          and duplicated[0]['value'].get('id') == roles['child']
          and set(applied) == set(finals) == set(ids) and backup is not None
          and backup['path'] == failed.get('project_backup'), 'partial task lacks complete known grades/backup/duplicate')
    _need([r.get('timeline_item_id') for r in failed.get('applied',[])] == ids
          and [r.get('cut_index') for r in failed['applied']] == list(range(1,len(ids)+1)),
          'failed application receipt lost ordered coverage')
    version_names = set()
    for item,row in zip(ids,failed['applied'],strict=True):
        v = applied[item]; spec = v['params']; version_names.add(row['grade_version'])
        _need(spec.get('expected_version') == {'versionName':row['grade_version'],'versionType':0}
              and v['value'].get('version') == spec['expected_version']
              and v['value'].get('timeline_item_id') == item
              and spec.get('path') == str(failed_child/f'{row["cut_index"]}.approved.drx')
              and row.get('status') == 'native_readback_verified'
              and row.get('recipe') == base.prepared['cuts'][row['cut_index']-1]['recipe'],
              'known grade receipt differs from its approved recipe')
        files.read(spec['path'],root=failed_child,expected=row['proof']['template_sha256'])
    _need(len(version_names) == 1, 'owned grade version names differ')
    proof = verify_color_checkpoint(workspace,checkpoint={k:checkpoint[k] for k in ('path','sha256')},
        original_backup=backup,project_id=context['project_id'],timeline_ids=roles,expected_items=ids,
        expected_version_name=next(iter(version_names)),grade_exports=[finals[item] for item in ids])
    for path,sha in proof['input_sha256'].items():
        _need(path not in files.hashes or files.hashes[path]==sha
              and files.stamps[path]==tuple(proof['input_stamps'][path]),'checkpoint inputs were rebound during verification')
    files.hashes.update(proof['input_sha256']);files.stamps.update({p:tuple(s) for p,s in proof['input_stamps'].items()})
    for path,sha in {**base.anchors,**base.inputs}.items():files.read(path,root=parent,expected=sha)
    if verify_sources:
        for path,sha in base.sources.items():files.read(path,expected=sha,source=True)
    files.finish()
    if not allow_pending_read:_idle(workspace)
    return {'parent_job_id':parent.name,'failed_child_job_id':failed_child.name,'plan':copy.deepcopy(plan),
        'parent_receipt':copy.deepcopy(parent_receipt),'parent_baseline':copy.deepcopy(base.baseline),
        'snapshot':copy.deepcopy(snapshot),'roles':roles,'checkpoint':checkpoint,'checkpoint_proof':proof,
        'pipeline':copy.deepcopy(base.prepared['pipeline']),'color_policy':base.prepared['color_policy'],
        'style_card_sha256':base.prepared['style_card_sha256'],
        'source_conversion_applied':base.prepared.get('source_conversion_applied',False),
        'sources':copy.deepcopy(base.sources),
        'inputs':{p:s for p,s in files.hashes.items() if p not in base.sources},'stamps':dict(files.stamps),
        'origin':{'parent_plan_path':str(plan_path),'failed_receipt_path':str(failed_path),
                  'export_directory':str(export_directory)},'write_authorized':False}


def _derive_receipt(basis, job, recovery_sha):
    receipt = copy.deepcopy(basis['parent_receipt']); snapshot = basis['snapshot']; rows = _rows(snapshot)
    previous = receipt['timeline_items']
    _need(len(previous) == len(rows), 'parent/child item map is incomplete')
    mapping = {}
    for before, after in zip(previous,rows,strict=True):
        _need(all(before[k] == after[k] for k in ('name','start','end','duration')), 'duplicate ranges changed')
        mapping[before['id']] = after['timeline_item_id']
    for key in ('picture_check_receipt','picture_preview','native_recovery','revision_parent'):
        receipt.pop(key,None)
    for key in ('native_source_ranges','frame_qc'):
        for row in receipt.get(key,[]):
            old = row['timeline_item_id'];_need(old in mapping,'unbound parent source/geometry evidence')
            row['timeline_item_id'] = mapping[old]
            clock = row.get('source_clock',{}); projection = clock.get('native_getter_projection')
            if projection is not None:
                _need(projection.get('timeline_item_id') == old,'nested parent source clock differs')
                projection['timeline_item_id'] = mapping[old]
    receipt.update(source_timeline=next(t for t in snapshot['timelines'] if t['id']==basis['roles']['parent']),
        working_timeline=next(t for t in snapshot['timelines'] if t['id']==basis['roles']['child']),
        timeline_items=[{'id':r['timeline_item_id'],**{k:r[k] for k in ('name','start','end','duration')}} for r in rows],
        project_export=str(job/'RecoveredCheckpoint.drp'),editing_authorized=False,human_confirmation_required=True,
        source_clock_derivation={'method':'preserved_parent_duplicate_pending_fresh_child_export',
            'parent_job_id':basis['parent_job_id'],'timeline_item_map':mapping,'fresh_child_export_verified':False})
    receipt['source_color_variant']={'publication_kind':KIND,'parent_job_id':basis['parent_job_id'],
        'failed_child_job_id':basis['failed_child_job_id'],'recovery_receipt_path':str(job/'source-color-recovery.json'),
        'recovery_receipt_sha256':recovery_sha,'pipeline':basis['pipeline'],
        'grade_readback':[snapshot['grades'][r['timeline_item_id']]['item'] for r in rows],
        **{k:basis[k] for k in ('color_policy','style_card_sha256','source_conversion_applied')}}
    return receipt


def _recovery_record(basis,job,digest):
    return {'format':FORMAT,'status':STATUS,'mode':'bind_existing_owned_timeline','job_id':job.name,
        'plan_path':str(job/'assembly-plan.json'),'plan_sha256':digest,'receipt_path':str(job/'source-color-recovery.json'),
        'origin':basis['origin'],'parent_job_id':basis['parent_job_id'],'failed_child_job_id':basis['failed_child_job_id'],
        'checkpoint_proof':basis['checkpoint_proof'],'snapshot':basis['snapshot'],
        'input_sha256':basis['inputs'],'sources':basis['sources'],'grade_state_observed':True,
        'new_grade_applications':0,'adopted_grade_count':len(basis['plan']['shots']),
        'original_execution_completed':False,'original_retry_allowed':False,'approvals_transferred':False,
        'visual_verified':False,'restore_import_tested':False,'write_authorized':False,'final_film':False}


def _recovery_record_matches(stored, expected):
    """Allow one mount-device renumbering while retaining all other evidence.

    The historic stamps remain untouched. Hashes and all other stamp fields
    must match exactly; the current verification has independently re-read the
    inputs and checked their stability. This does not prove historic device
    identity or allow replacement of evidence with a different inode.
    """
    if not isinstance(stored,dict) or not isinstance(expected,dict): return False
    if stored==expected: return True
    old=copy.deepcopy(stored);new=copy.deepcopy(expected)
    try:
        a=old['checkpoint_proof']['input_stamps'];b=new['checkpoint_proof']['input_stamps']
        if not isinstance(a,dict) or not isinstance(b,dict) or set(a)!=set(b): return False
        mappings={}
        for path in a:
            before,after=a[path],b[path]
            if (not isinstance(before,list) or not isinstance(after,list) or len(before)!=8 or len(after)!=8
                    or any(type(x) is not int for x in before+after) or before[0]<0 or after[0]<0
                    or before[1:]!=after[1:]): return False
            if before[0] in mappings and mappings[before[0]]!=after[0]: return False
            mappings[before[0]]=after[0]
        if len(set(mappings.values()))!=len(mappings): return False
        old['checkpoint_proof']['input_stamps']=copy.deepcopy(b)
    except (KeyError,TypeError): return False
    return old==new


def _create(path,raw):
    with Path(path).open('xb') as stream:
        stream.write(raw);stream.flush();os.fsync(stream.fileno())
    Path(path).chmod(0o400)


async def recover_applied_color_after_parent_seek(workspace, parent_plan_path, digest):
    """Verify an applied duplicate without replaying a quarantined navigation."""
    import fcntl
    from scripts.resolve_official_mcp import OfficialMCP, OfficialProtocolError, OFFICIAL_BINARY
    from scripts.resolve_official_actions import OfficialActions
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_production_backend import _drp_artifact, _event, _sha
    from scripts.resolve_internal_instance import _owned_bytes, _stamp, DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_task_backend import _read

    workspace=_directory(workspace)
    work=workspace/'work'
    plan_path,_=_plan(workspace,parent_plan_path,digest)
    parent=plan_path.parent
    active=work/ACTIVE_NATIVE_WRITE
    session=work/OFFICIAL_NATIVE_SESSION
    lock=work/'.resolve-internal-host.lock'
    fd=os.open(lock,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as lease:
        info=os.fstat(lease.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid()
              and not info.st_mode&0o077 and info.st_nlink==1,'unsafe internal host lock')
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        _need(_stamp(lock.lstat())==_stamp(info)
              and not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER),'recovery lock or pending scope differs')
        authority_bytes={path:_owned_bytes(path) for path in (active,session)}
        a,s=_read(active),_read(session)
        old=_directory(a['journal_directory'])
        prefix=a['operation_id']
        _need(old.parent==parent and re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}',old.name)
              and re.fullmatch(r'operation-\d{4}',prefix)
              and all(record.get('job_id')==parent.name and record.get('plan_sha256')==digest
                      and record.get('journal_directory')==str(old) for record in (a,s))
              and type(s.get('owner_pid')) is int and s['owner_pid']>0, 'pending authority belongs to another task')
        try:
            os.kill(s['owner_pid'],0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError('previous native owner is still live')
        close=_read(old/'unknown-client-close.json')
        _need(close.get('client',{}).get('client_close_completed') is True
              and close.get('client',{}).get('parent_exit_observed') is True
              and close.get('active_authority_sha256')==_sha(active)
              and close.get('session_authority_sha256')==_sha(session),'previous official client close is unverified')
        pending=_read(old/f'{prefix}.prepared.json',4*1024*1024)
        dispatch=old/f'{prefix}.dispatched.json'
        dispatch_sha=_sha(dispatch)
        dispatched=_read(dispatch,4*1024*1024)
        unknown_path=old/f'{prefix}.unknown.json'
        unknown=_read(unknown_path)
        binding=_read(old/'binding.json')
        _need(binding.get('official_binary_sha256')==_sha(OFFICIAL_BINARY)
              and binding.get('purpose')=='apply_source_color'
              and all(pending.get(k)==v for k,v in binding.items())
              and all(dispatched.get(k)==v for k,v in pending.items()),
              'pending seek dispatch or official runtime changed')
        claim=parent/'source-color-execution-claim.json'
        pointer=parent/'source-color-execution-current.json'
        child=_read(claim)['child_job_id']
        _need(JOB.fullmatch(child) is not None,'invalid claimed child')
        failed_path=work/child/'source-color-operation.json'
        failed=_read(failed_path)
        _need(_read(pointer)=={'receipt_path':str(failed_path),'receipt_sha256':_sha(failed_path)}
              and failed.get('status')=='failed_requires_inspection'
              and failed.get('grade_applied') is True and failed.get('plan_sha256')==digest,
              'failed child claim differs')
        parent_ctx=a['expected_context']
        child_id=failed['working_timeline']['id']
        child_ctx={'project_id':parent_ctx['project_id'],'timeline_id':child_id}
        _need(child_ctx!=parent_ctx,'claimed child aliases the parent')
        previous_child=None
        previous_source=None
        previous=None
        key=(pending.get('tool'),pending.get('action'))
        source_recovery=key==SOURCE_SELECTION
        _need(source_recovery or key==('timeline_markers','seek_bound_frame'),
              'pending color operation is outside navigation recovery')
        source_ctx={'project_id':parent_ctx['project_id'],'timeline_id':pending['params'].get('timeline_id')}
        history=_RecoveryFiles()
        for i in range(1,int(prefix[-4:])):
            verified=_records(history,old,f'operation-{i:04d}',binding)
            _need((verified['tool'],verified['action']) in ALLOWED
                  and (previous is None or previous==verified['preflight']),
                  'original native chain is discontinuous')
            previous=verified['readback']
            if previous.get('context')==child_ctx:
                previous_child=previous
            if source_recovery and previous.get('context')==source_ctx:
                previous_source=previous
        history.finish()
        _need(previous_child is not None and previous==pending['preflight'],
              'seek is outside the verified native chain')
        sha_inputs={str(path):_sha(path) for path in (claim,pointer,failed_path,unknown_path)}
        witness_name=SOURCE_WITNESS if source_recovery else SEEK_WITNESS
        witness={'format':'montage-source-selection-readback-1' if source_recovery else 'montage-parent-seek-readback-1',
                 'dispatch_sha256':dispatch_sha,'reads':[]}
        async def invoke(client,tool,action,params,context,preflight=None):
            spec,script,template=compile_production_action(tool,action,params,context,preflight=preflight)
            _need(spec.writes==(preflight is not None),'unexpected native access mode')
            return await client._fixed_script(script,timeout=55),template
        async def snapshot(client,context):
            flags={k:True for k in ('full','inspection','view','source_color','grades','gallery')}
            response,_=await invoke(client,'production','snapshot',flags,context)
            _need(response['context']==context,'native snapshot target changed')
            return response['value']
        def publish_verified_export(export):
            basis=inspect_recovery_basis(workspace,str(plan_path),digest,str(failed_path),str(export),
                                         verify_sources=True,allow_pending_read=True)
            _need(all(_owned_bytes(path)==value for path,value in authority_bytes.items())
                  and _stamp(lock.lstat())==_stamp(info)
                  and all(_sha(Path(path))==sha for path,sha in sha_inputs.items()),
                  'pending evidence changed before retirement')
            directory=os.open(work,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                session.unlink()
                os.fsync(directory)
                active.unlink()
                os.fsync(directory)
            finally:
                os.close(directory)
            job=work/('openmontage-app-'+uuid.uuid4().hex)
            job.mkdir(mode=0o700)
            return _finish_checkpoint_recovery_locked(workspace,job,str(plan_path),digest,basis)

        selection_intent=old/'seek-recovery-selection-intent.json'
        selection_observed=old/'seek-recovery-selection-observed.json'
        if selection_observed.exists():
            exports=list(parent.glob('native-independent-grade-readback-*'))
            _need(len(exports)==1,'prior export is absent or ambiguous; no export replay')
            observation=_read(selection_observed,4*1024*1024)
            _need(observation.get('readback_agreed_twice') is True
                  and observation.get('selection_replay') is False,
                  'retained selection evidence is incomplete')
            async with OfficialMCP() as client:
                _need(observation['snapshot']==await snapshot(client,child_ctx),
                      'live color copy differs from its retained selection observation')
            _need(client.close_evidence()['parent_exit_observed'] is True,'recovery client did not close')
            return publish_verified_export(exports[0])

        async with OfficialMCP() as client:
            if selection_intent.exists():
                witness=_read(old/witness_name,4*1024*1024)
            elif source_recovery:
                witness['reads']=[await snapshot(client,source_ctx) for _ in range(2)]
            else:
                for _ in range(2):
                    snap=await snapshot(client,parent_ctx)
                    item,_=await invoke(client,'timeline_markers','get_current_video_item',{},parent_ctx)
                    _need(item['context']==parent_ctx,'native item target changed')
                    witness['reads'].append({'snapshot':snap,'item':item['value']})
            _need(witness['dispatch_sha256']==dispatch_sha,'navigation witness has a different dispatch')
            if source_recovery:
                _need(previous_source is not None,'previous source state is missing')
                _verify_source_selection(pending,unknown,previous_source,
                                         _read(old/f'{prefix}.observed.json',4*1024*1024),witness)
                snap=witness['reads'][0]
            else:
                _verify_parent_seek(pending,unknown,parent_ctx,witness)
                snap=witness['reads'][0]['snapshot']
            target=next(t for t in snap['timelines'] if t['id']==child_id)
            select={'index':target['index'],'timeline_id':child_id}
            selection_context=source_ctx if source_recovery else parent_ctx
            intent={'context':selection_context,'params':select}
            archives={old/f'{prefix}.quarantined-authority.json':authority_bytes[active][0],
                      old/'quarantined-seek-session.json':authority_bytes[session][0]}
            response=None
            if selection_intent.exists():
                _need(_read(selection_intent)==intent and all(_owned_bytes(path)[0]==raw for path,raw in archives.items()),
                      'previous selection intent differs from the active quarantine')
            else:
                _event(old/witness_name,witness)
                for path,raw in archives.items():_create(path,raw)
                _event(selection_intent,intent)
                try:
                    response,_=await invoke(client,'timeline','select_owned_timeline',select,selection_context,snap)
                except OfficialProtocolError as exc:
                    from scripts.resolve_official_mcp import operation_failure_evidence
                    _event(old/'seek-recovery-selection-unknown.json',operation_failure_evidence(exc))
                if response is not None:
                    _need(response['context']==child_ctx and response['value'].get('timeline_id')==child_id
                          and response['value'].get('success') is True,'selection did not prove the existing color copy')
            identity=await OfficialActions(client)('connection','identity')
            _need(all(identity[k]==v for k,v in child_ctx.items()),'owned color copy is not current; no selection replay')
            before=await snapshot(client,child_ctx)
            _need(before==await snapshot(client,child_ctx),'owned color copy snapshots are unstable')
            expected_child=_with_reopened_cache_default(previous_child,before)
            _need({k:v for k,v in before.items() if k!='view'}==
                  {k:v for k,v in expected_child.items() if k!='view'},'color copy differs from its last verified snapshot')
            _event(selection_observed,{'response':response,'snapshot':before,
                                       'selection_replay':False,'readback_agreed_twice':True})
            export=parent/('native-independent-grade-readback-'+uuid.uuid4().hex)
            export.mkdir(mode=0o700)
            checkpoint=export/'CurrentGradeReadback.drp'
            metadata={'format':'montage-independent-grade-readback-1','backend':OFFICIAL,'job_id':parent.name,
                'plan_path':str(plan_path),'plan_sha256':digest,'journal_directory':str(export),
                'expected_context':child_ctx,'client_code_sha256':client_code_sha256()}
            _event(export/'binding.json',metadata)
            params={'name':before['project']['name'],'path':str(checkpoint),'expected_project_id':child_ctx['project_id']}
            spec,_,template=compile_production_action('project_manager','export_recovery_project',params,child_ctx,preflight=before)
            _need(spec.writes,'checkpoint action differs')
            record={**metadata,'operation_id':'operation-0001','tool':'project_manager','action':'export_recovery_project',
                    'params':params,'template_sha256':template,'preflight':before}
            _event(export/'operation-0001.prepared.json',record)
            _event(export/'operation-0001.dispatched.json',record)
            try:
                response,_=await invoke(client,'project_manager','export_recovery_project',params,child_ctx,before)
            except OfficialProtocolError as exc:
                from scripts.resolve_official_mcp import operation_failure_evidence
                _event(old/'seek-recovery-checkpoint-unknown.json',
                       {'directory':str(export),'failure':operation_failure_evidence(exc)})
                raise
            after=await snapshot(client,child_ctx)
            _need(after==before and response['context']==child_ctx
                  and response['value']=={'success':True,'project_id':child_ctx['project_id'],'with_stills_and_luts':True},
                  'checkpoint export changed native state or lacked its ACK')
            artifact={**_drp_artifact(checkpoint,child_ctx['project_id']),
                      'with_stills_and_luts':True,'restore_import_tested':False}
            _event(export/'operation-0001.observed.json',{'response':response,'snapshot':after})
            _event(export/'operation-0001.verified.json',{**record,'response':response,'readback':after,
                'status':'verified','artifact':artifact})
            _event(export/'operation-0001.authority.json',{'format':'montage-active-native-write-1',
                **{k:metadata[k] for k in ('backend','job_id','plan_sha256','journal_directory','expected_context')},
                'operation_id':'operation-0001'})
        _need(client.close_evidence()['parent_exit_observed'] is True,'checkpoint client did not close')
        _event(export/'retired-authority.json',{**metadata,'format':'montage-official-native-session-1'})
        _event(export/'business-result.json',{'status':'independent_current_owned_project_export_verified',
            'native_operations':1,'grade_mutations':0,'new_timelines':0,'artifact':artifact,
            'context':child_ctx,'view_preserved':True,'failed_claim_and_unknown_preserved':True,
            'preserved_failed_inputs':sha_inputs})
        return publish_verified_export(export)


def publish_checkpoint_recovery(workspace,parent_plan_path,digest,failed_receipt_path,export_directory):
    """Publish a new task; no SDK call, retry, imported project or approval."""
    workspace = _directory(workspace)
    with host_instance(workspace):
        return _publish_checkpoint_recovery_locked(workspace,parent_plan_path,digest,failed_receipt_path,export_directory)


def _publish_checkpoint_recovery_locked(workspace,parent_plan_path,digest,failed_receipt_path,export_directory,
                                        *, job_id=None, continuation=None):
    """Private publication primitive; its caller must hold the workspace lease."""
    workspace=_directory(workspace)
    if job_id is not None and (type(job_id) is not str or not JOB.fullmatch(job_id)):
        raise ValueError('invalid reserved recovery job identity')
    if continuation is not None and (type(continuation) is not dict
            or set(continuation)!={'source_job_id','claim_sha256'}
            or type(continuation['source_job_id']) is not str or not JOB.fullmatch(continuation['source_job_id'])
            or type(continuation['claim_sha256']) is not str or not re.fullmatch('[0-9a-f]{64}',continuation['claim_sha256'])):
        raise ValueError('invalid capture continuation staging binding')
    basis = inspect_recovery_basis(workspace,parent_plan_path,digest,failed_receipt_path,export_directory,verify_sources=True)
    job = workspace/'work'/(job_id or 'openmontage-app-'+uuid.uuid4().hex);job.mkdir(mode=0o700)
    if continuation is not None:
        _create(job/'capture-continuation-pending.json',canonical({
            'format':'montage-capture-continuation-pending-1','job_id':job.name,
            'plan_sha256':digest,**continuation}))
    return _finish_checkpoint_recovery_locked(workspace,job,parent_plan_path,digest,basis)


def _finish_checkpoint_recovery_locked(workspace,job,parent_plan_path,digest,basis):
    # Kept separate so ordinary recovery and staged continuation use the
    # same exact receipt derivation and original publication validation.
    pending_raw=canonical({'format':'openmontage-color-recovery-publication-pending-1',
                           'job_id':job.name,'plan_sha256':digest})
    _create(job/PENDING,pending_raw)
    raw_plan = Path(parent_plan_path).read_bytes()
    _need(hashlib.sha256(raw_plan).hexdigest() == basis['inputs'][str(parent_plan_path)], 'parent plan changed')
    recovery = _recovery_record(basis,job,digest); recovery_raw = canonical(recovery)
    receipt = _derive_receipt(basis,job,hashlib.sha256(recovery_raw).hexdigest())
    raw_drp = Path(basis['checkpoint']['path']).read_bytes()
    _need(hashlib.sha256(raw_drp).hexdigest() == basis['checkpoint']['sha256'], 'checkpoint changed during copy')
    payloads={'assembly-plan.json':raw_plan,PIN:canonical(_binding(job/'assembly-plan.json',digest,OFFICIAL)),
              'RecoveredCheckpoint.drp':raw_drp,'source-color-recovery.json':recovery_raw,
              'resolve-receipt.json':canonical(receipt),PENDING:pending_raw}
    for name,raw in payloads.items():
        if name!=PENDING:_create(job/name,raw)
    # The seal is written last. Any interruption before it remains unreadable.
    for name,stamp in basis['stamps'].items():
        _need(_Files.stamp(Path(name).stat()) == tuple(stamp),'origin changed before publication')
    _idle(workspace)
    _create(job/SEAL,canonical({'format':'openmontage-color-recovery-publication-1','job_id':job.name,
        'plan_sha256':digest,'file_sha256':{n:hashlib.sha256(raw).hexdigest() for n,raw in payloads.items()}}))
    validate_checkpoint_recovery(workspace,job,basis['plan'],digest,receipt)
    return {'status':STATUS,'job_id':job.name,'plan_path':str(job/'assembly-plan.json'),
            'plan_sha256':digest,'native_operations':0,'new_grade_applications':0,
            'original_retry_allowed':False,'requires_picture_review':True,'write_authorized':False}


def validate_checkpoint_recovery(workspace,job,plan,digest,receipt):
    """Pure-file loader. Loading never authorizes the recovered native context."""
    workspace = _directory(workspace); job = _directory(job);files = _Files()
    _need(job.parent == workspace/'work' and JOB.fullmatch(job.name), 'invalid recovered task directory')
    _need({k for k in receipt if k.endswith('_variant')} == {'source_color_variant'}, 'unsupported recovery combination')
    seal = files.obj(job/SEAL,job)
    _need(seal.get('format') == 'openmontage-color-recovery-publication-1' and seal.get('job_id') == job.name
          and seal.get('plan_sha256') == digest and set(seal.get('file_sha256',{})) == FILES,
          'recovery publication is partial or changed')
    for name,sha in seal['file_sha256'].items():files.read(job/name,root=job,expected=sha)
    _need(files.obj(job/PENDING,job)=={'format':'openmontage-color-recovery-publication-pending-1',
          'job_id':job.name,'plan_sha256':digest},'recovery staging identity changed')
    _need(files.obj(job/'assembly-plan.json',job) == plan
          and files.obj(job/PIN,job) == _binding(job/'assembly-plan.json',digest,OFFICIAL)
          and files.obj(job/'resolve-receipt.json',job) == receipt,'recovery files differ from the sealed task')
    _plan(workspace,str(job/'assembly-plan.json'),digest)
    recovery = files.obj(job/'source-color-recovery.json',job)
    origin = recovery.get('origin',{})
    _need(set(origin) == {'parent_plan_path','failed_receipt_path','export_directory'},'missing recovery origin')
    basis = inspect_recovery_basis(workspace,origin['parent_plan_path'],digest,
        origin['failed_receipt_path'],origin['export_directory'],allow_pending_read=True)
    _need(files.hashes[str(job/'assembly-plan.json')] == basis['inputs'][origin['parent_plan_path']],
          'recovered plan must preserve the exact approved parent bytes')
    _need(not any(os.path.lexists(job/n) for n in ('source-color-operation.json',
              'source-color-execution-claim.json','source-color-execution-current.json'))
          and not list(job.glob('native-official-assembly-*')), 'recovery may not impersonate normal execution')
    _need(job.name not in {basis['parent_job_id'],basis['failed_child_job_id']}
          and _recovery_record_matches(recovery, _recovery_record(basis,job,digest))
          and receipt == _derive_receipt(basis,job,files.hashes[str(job/'source-color-recovery.json')])
          and files.hashes[str(job/'RecoveredCheckpoint.drp')] == basis['checkpoint']['sha256'],
          'recovery derivation or original failure boundary changed')
    files.finish()
    return {'format':'montage-recovered-color-child-binding-1','job_id':job.name,
            'context':basis['snapshot']['context'],'baseline':basis['snapshot'],
            'source_baseline':basis['parent_baseline'],'registered_timeline_ids':basis['roles'],
            'anchors':{**basis['inputs'],**files.hashes},'sources':basis['sources'],
            'visual_verified':False,'write_authorized':False,'current_live_verified':False}
