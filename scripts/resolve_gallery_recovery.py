"""Reconcile only a completed, view-preserving Gallery export rejected locally."""
import fcntl
import os
from pathlib import Path
import stat
import uuid
import re

from scripts.resolve_gallery_backend import OfficialGalleryBackend, frame_timecode
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha, MAX_EVENT
from scripts.resolve_task_backend import _read, OFFICIAL


async def reconcile_gallery_export(workspace,plan_path,digest,inspection_path):
    """No grade edit/replay: validate retained output and restore the prior page."""
    from scripts.resolve_internal_transport import client_code_sha256
    workspace=Path(workspace);backend=OfficialGalleryBackend(workspace,plan_path,digest,inspection_path)
    lock=workspace/'work/.resolve-internal-host.lock'
    if lock.parent.resolve()!=lock.parent:raise ValueError('gallery reconciliation lock must be canonical')
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077 or info.st_nlink!=1:
            raise ValueError('unsafe gallery reconciliation lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        active_path=workspace/'work'/ACTIVE_NATIVE_WRITE;session_path=workspace/'work'/OFFICIAL_NATIVE_SESSION
        active=_read(active_path);session=_read(session_path);journal=Path(active['journal_directory'])
        if (journal.parent!=backend.job or journal.resolve(strict=True)!=journal
                or not re.fullmatch(r'native-official-gallery-[0-9a-f]{32}',journal.name) or active.get('operation_id')!='operation-0002'
                or active.get('job_id')!=backend.job.name or active.get('plan_sha256')!=digest
                or active.get('expected_context')!=backend.expected_context
                or session.get('journal_directory')!=str(journal) or session.get('job_id')!=backend.job.name
                or session.get('plan_sha256')!=digest or (journal/'gallery-recovery-claim.json').exists()):
            raise ValueError('pending authority is not the exact unreconciled gallery export')
        pid=session.get('owner_pid')
        if type(pid) is not int or pid<=0:raise ValueError('gallery original owner PID is invalid')
        try:os.kill(pid,0)
        except ProcessLookupError:pass
        else:raise ValueError('gallery original process is still live')
        binding=_read(journal/'binding.json');first=_read(journal/'operation-0001.verified.json',MAX_EVENT)
        first_prepared=_read(journal/'operation-0001.prepared.json',MAX_EVENT)
        prepared=_read(journal/'operation-0002.prepared.json',MAX_EVENT)
        dispatched=_read(journal/'operation-0002.dispatched.json',MAX_EVENT)
        observed=_read(journal/'operation-0002.observed.json',MAX_EVENT)
        unknown=_read(journal/'operation-0002.unknown.json')
        if (binding.get('backend')!=OFFICIAL or binding.get('purpose')!='export_grade'
                or binding.get('job_id')!=backend.job.name or binding.get('plan_sha256')!=digest
                or any(prepared.get(k)!=v for k,v in binding.items())
                or prepared.get('expected_context')!=backend.expected_context
                or (prepared.get('tool'),prepared.get('action'))!=('gallery_stills','export_grade')
                or any(dispatched.get(k)!=v for k,v in prepared.items())
                or unknown.get('status')!='unknown' or (journal/'operation-0002.verified.json').exists()
                or sorted(p.name for p in journal.glob('*.unknown.json'))!=['operation-0002.unknown.json']
                or sorted(p.name for p in journal.glob('*.dispatched.json'))!=['operation-0001.dispatched.json','operation-0002.dispatched.json']
                or first.get('status')!='verified' or (first.get('tool'),first.get('action'))!=('resolve_control','open_page')
                or first.get('params')!={'page':'color'} or first.get('readback')!=prepared.get('preflight')
                or any(first.get(k)!=v for k,v in first_prepared.items())
                or not (journal/'operation-0001.authority.json').exists()):
            raise ValueError('gallery failure is not one completed export after a closed Color switch')
        before=prepared['preflight'];after=observed['snapshot'];backend._assert_live(before);backend._assert_live(after)
        if after!=before or before['view']['page']!='color':raise ValueError('gallery export changed native timeline/gallery/view state')
        original=first_prepared['preflight'];backend._assert_live(original)
        backend._verify('resolve_control','open_page',{'page':'color'},first['value'],original,before)
        params=prepared['params'];folder=Path(params['folder_path'])
        if (folder.resolve(strict=True)!=folder or folder.parent.parent!=backend.job
                or not re.fullmatch(r'native-grade-exports-[0-9a-f]{32}',folder.parent.name)):
            raise ValueError('retained gallery output left its exact owned task folder')
        _,_,template_sha=compile_production_action('gallery_stills','export_grade',params,backend.expected_context,preflight=before)
        rows=before['structure']['tracks']['video']['tracks'][0]['items'];index=params['item_index']
        if (prepared.get('template_sha256')!=template_sha or params['track_type']!='video' or params['track_index']!=1
                or not 0<=index<len(rows)):
            raise ValueError('retained gallery action differs from the exact fixed template/locator')
        row=rows[index];fps=before['inspection']['timeline_frame_rate'];drop=';' in before['structure']['start_timecode']
        if (params['timeline_item_id']!=row['timeline_item_id'] or params['media_pool_item_id']!=row['media_pool_item_id']
                or params['record_frame']!=row['start']+row['duration']//2
                or params['timecode']!=frame_timecode(params['record_frame'],fps,drop=drop)):
            raise ValueError('retained gallery export was not its bound middle frame')
        artifact=backend._verify('gallery_stills','export_grade',params,observed['value'],before,after)
        backend._check_anchors()
        for name,sha in backend.sources.items():
            if _sha(Path(name))!=sha:raise ValueError('source bytes changed during retained gallery failure')
        recovery=backend.job/('native-official-gallery-recovery-'+uuid.uuid4().hex);recovery.mkdir(mode=0o700)
        _event(journal/'gallery-recovery-claim.json',{'recovery_directory':str(recovery),'old_attempt_retry_allowed':False})
        authority={'active':_sha(active_path),'session':_sha(session_path)}
        _event(recovery/'binding.json',{'failed_journal':str(journal),'plan_path':plan_path,'plan_sha256':digest,
            'client_code_sha256':client_code_sha256(),'official_binary_sha256':_sha(OFFICIAL_BINARY),
            'authority_sha256':authority,'retained_export_artifact':artifact,'scope':'page/playhead restoration only; original attempt quarantined'})
        async with OfficialMCP() as client:
            async def snapshot():
                _,code,_=compile_production_action('production','snapshot',backend._snapshot_params(),backend.expected_context)
                value=await client._fixed_script(code)
                return value.get('value') if value.get('context')==backend.expected_context else None
            if await snapshot()!=after or await snapshot()!=after:raise ValueError('gallery current state differs from the quiescent retained observation')
            _event(recovery/'export.reconciled.json',{'status':'retained_export_artifacts_validated','artifact':artifact,'old_attempt_retry_allowed':False})
            restore=original['view'];_,code,sha=compile_production_action('resolve_control','open_page',restore,backend.expected_context,preflight=after)
            _event(recovery/'restore.prepared.json',{'params':restore,'preflight':after,'template_sha256':sha})
            _event(recovery/'restore.dispatched.json',{'automatic_retry_allowed':False})
            value=await client._fixed_script(code);restored=await snapshot()
            if value.get('value')!={'success':True,'page':restore['page']} or restored!=original:
                raise ValueError('gallery recovery has no exact original native view/gallery readback')
            _event(recovery/'restore.verified.json',{'status':'verified','readback':restored,'old_attempt_retry_allowed':False})
        backend._check_anchors()
        for name,sha in backend.sources.items():
            if _sha(Path(name))!=sha:raise ValueError('source bytes changed during gallery restoration')
        for output in artifact['artifacts']:
            if _sha(Path(output['path']))!=output['sha256']:raise ValueError('retained gallery artifact changed during restoration')
        if authority!={'active':_sha(active_path),'session':_sha(session_path)}:raise ValueError('gallery pending authority changed during restoration')
        _event(journal/'gallery-reconciliation.json',{'status':'export_validated_view_restored_original_attempt_quarantined',
            'recovery_directory':str(recovery),'old_attempt_retry_allowed':False})
        os.rename(active_path,journal/'operation-0002.reconciled-authority.json')
        os.rename(session_path,journal/'reconciled-session-authority.json')
        for directory in (active_path.parent,journal):
            handle=os.open(directory,os.O_RDONLY)
            try:os.fsync(handle)
            finally:os.close(handle)
        return {'status':'gallery_export_validated_view_restored_old_attempt_quarantined','recovery_directory':str(recovery),
            'artifact':artifact,'old_attempt_retry_allowed':False}
    finally:os.close(fd)
