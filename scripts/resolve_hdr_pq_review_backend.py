"""One official PQ review render from a closed HDR technical duplicate."""
import asyncio
import fcntl
import math
import os
from pathlib import Path
import stat
import uuid

from scripts.openmontage_hdr_technical import hdr_technical_state
from scripts.openmontage_preview import load_job
from scripts.openmontage_source_clock import native_rate
from scripts.resolve_capture_backend import frame_timecode
from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment
from scripts.resolve_hdr_technical_backend import CLAIM, CONTINUATION, NATIVE_READY, _closed_journal, hdr_native_state
from scripts.resolve_production_backend import _event
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION, DELIVERY_RETIREMENT_BLOCKER
from scripts.resolve_timeline_backend import OfficialTimelineBackend

NAME = 'PQ-Technical-Review.mov'
CLAIM_FILE = 'hdr-pq-review-claim.json'
RECOVERY_FILE = 'hdr-pq-queue-adoption.json'
START_CLAIM = 'hdr-pq-adopted-start-claim.json'
COMPLETE_FILE = 'pq-completed-reconciliation.json'


def pq_review_state(job,digest):
    files=_Files()
    if not os.path.lexists(job/CLAIM_FILE):
        return {'hdr_pq_review_status':'hdr_pq_ready_to_render'}
    claim=files.obj(job/CLAIM_FILE,job)
    queue=_directory(claim['journal_directory'])
    if queue.parent!=job or claim['plan_sha256']!=digest:
        raise ValueError('PQ review claim left its exact task')
    output=Path(claim['output_path'])
    if output!=queue/'media'/NAME:
        raise ValueError('PQ review claimed output changed')
    journal=queue
    if os.path.lexists(job/START_CLAIM):
        start=files.obj(job/START_CLAIM,job)
        journal=_directory(start['journal_directory'])
        if journal.parent!=job or start['plan_sha256']!=digest:
            raise ValueError('PQ render start claim left its exact task')
    for name in (COMPLETE_FILE,'business-result.json'):
        path=journal/name
        if path.is_file():
            record=files.obj(path,journal)
            if (record['status']!='hdr_pq_review_measured' or record['plan_sha256']!=digest
                    or record['timeline_id']!=claim['timeline_id'] or record['output_path']!=str(output)
                    or record['reference_white_verified'] is not False
                    or output.resolve(strict=True)!=output or not record['samples']):
                raise ValueError('Measured PQ output or its receipt changed')
            current = _Files.stamp(output.lstat())
            saved = record['output_identity']
            if list(current) != saved:
                # An external volume can receive a new device number at mount.
                # Rebind only that change and prove the original rendered bytes.
                expected = record.get('output_sha256')
                if (not isinstance(saved, list) or len(saved) != len(current)
                        or any(type(value) is not int for value in saved)
                        or saved[1:] != list(current[1:]) or current[0] != job.stat().st_dev
                        or current[7] != os.getuid() or not isinstance(expected, str)):
                    raise ValueError('Measured PQ output identity changed beyond a remount')
                # Resolve can write its native movie with mode 0666. This
                # particular file is now checksum-bound input to readback.
                files.read(output, root=queue, expected=expected, source=True)
                if files.stamps[str(output)] != current:
                    raise ValueError('Measured PQ output changed during remount verification')
            if name==COMPLETE_FILE and not (journal/'retired-pq-queue-authority'/'completed-retirement.json').is_file():
                raise ValueError('PQ completion still has pending native retirement')
            files.finish()
            return {'hdr_pq_review_status':record['status'],'hdr_pq_review_receipt_path':str(path),
                    'hdr_pq_mastering_peak_exceeded':any(s['pixels_above_1000_nits']>0 for s in record['samples'])}
    if journal==queue and (queue/RECOVERY_FILE).is_file():
        return {'hdr_pq_review_status':'hdr_pq_ready_job_adopted'}
    return {'hdr_pq_review_status':'hdr_pq_attempt_requires_inspection'}


def pq_pending_advice(workspace,job,digest):
    claim=job/CLAIM_FILE
    active=workspace/'work'/ACTIVE_NATIVE_WRITE
    if not claim.is_file() or not active.is_file():
        return {}
    files=_Files()
    selected=files.obj(job/START_CLAIM,job) if (job/START_CLAIM).is_file() else files.obj(claim,job)
    owner=files.obj(active,active.parent)
    journal=Path(selected['journal_directory'])
    if (journal.parent!=job or owner.get('journal_directory')!=str(journal)
            or owner.get('job_id')!=job.name or owner.get('plan_sha256')!=digest):
        return {}
    if any(journal.glob('operation-*.unknown.json')) and (journal/'unknown-client-close.json').is_file():
        return {'hdr_pq_review_status':'hdr_pq_reconciliation_available',
                'hdr_pq_review_receipt_path':str(journal/'unknown-client-close.json')}
    return {}


def _bind_native_result(job,digest,prepared_path,project_id,parent_id):
    state=hdr_native_state(job,prepared_path,digest)
    if state.get('hdr_native_status')!=NATIVE_READY:
        raise ValueError('PQ review needs a closed HDR technical roundtrip')
    files=_Files()
    operation=Path(state['hdr_native_receipt_path'])
    child=_directory(operation.parent)
    result=files.obj(operation,child)
    claim=files.obj(job/CLAIM,job)
    original=_directory(claim['journal_directory'])
    roles={'parent':parent_id,'child':result['working_timeline']['id']}
    manifest=_closed_journal(files,original,job,digest)
    latest=original
    prior=None
    if os.path.lexists(job/CONTINUATION):
        link=files.obj(job/CONTINUATION,job)
        latest=_directory(link['journal_directory'])
        retained=files.obj(latest/'retained-hdr-duplicate-failure.json',latest,link['retained_failure_sha256'])
        if retained['grade_applied'] is not False or retained['applied']:
            raise ValueError('PQ review requires an ungraded original continuation boundary')
        prior=_operation_segment(files,original,manifest,retained['native_operations'],roles,child,project_id)
        manifest=_closed_journal(files,latest,job,digest)
    business=files.obj(latest/'business-result.json',latest)
    if (business.get('receipt_sha256')!=files.hashes[str(operation)]
            or business.get('receipt_path')!=str(operation) or business.get('status')!=NATIVE_READY):
        raise ValueError('PQ review needs the closed native application receipt')
    records,states,current=_operation_segment(files,latest,manifest,business['native_operations'],
                                               roles,child,project_id,prior=prior)
    ordered=list(records.values())
    if (current!=states['child'] or sum(r['action']=='duplicate_color_child' for r in ordered)!=1
            or sum(r['action']=='apply_bound_drx' for r in ordered)!=len(result['applied'])
            or [{k:row[k] for k in ('cut_index','record_frame','path')} for row in result['after_frames']] != [
                {'cut_index':r['params']['item_index']+1,'record_frame':r['params']['record_frame'],'path':r['params']['path']}
                for r in ordered if r['action']=='capture_frame']):
        raise ValueError('PQ review source differs from the closed applied timeline and samples')
    files.finish()
    return child,current,result,files.hashes


class OfficialHDRPQReviewBackend(OfficialTimelineBackend):
    def __init__(self,workspace,plan_path,digest):
        super().__init__(workspace,plan_path,digest)
        prepared=hdr_technical_state(self.job,self.plan,self.receipt,digest)
        path=prepared.get('hdr_technical_receipt_path')
        if not path:
            raise ValueError('PQ review needs its HDR technical candidates')
        child,snapshot,result,anchors=_bind_native_result(
            self.job,digest,Path(path),self.owned_project_id,self.work_id)
        self.purpose='render_hdr_pq_review'
        self.directory=self.job/('native-official-hdr-pq-review-'+uuid.uuid4().hex)
        self.child=child
        self.expected_context=dict(snapshot['context'])
        self.baseline=snapshot
        self.result=result
        self.anchors.update(anchors)
        self.output_directory=self.directory/'media'
        self.output=self.output_directory/NAME
        self.directory_identity=None
        self.bound_job=None
        self.start_dispatched=False
        structure=snapshot['structure']
        self.parameters={'output_directory':str(self.output_directory),
                         'start':structure['start_frame'],'end':structure['end_frame'],
                         'fps':float(snapshot['inspection']['timeline_frame_rate'])}

    def _snapshot_params(self):
        return {'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}

    def _check_scope(self,snapshot):
        if (snapshot['context']!=self.expected_context or snapshot['timelines']!=self.baseline['timelines']
                or self._check_inventory(snapshot)!=self.media):
            raise ValueError('PQ review timeline or original media inventory changed')

    def _same_content(self,snapshot,*,rendering=False):
        self._check_scope(snapshot)
        if (not rendering and snapshot.get('rendering') is not False
                or any(snapshot.get(k)!=v for k,v in self.baseline.items() if k not in {'view','rendering'})):
            raise ValueError('PQ review changed the bound native grade, timeline or settings')

    def _require_empty_target(self):
        info=self.output_directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o022
                or self.output_directory.resolve(strict=True)!=self.output_directory
                or (info.st_dev,info.st_ino)!=self.directory_identity or any(self.output_directory.iterdir())):
            raise ValueError('PQ review output must be empty and stay in its exact directory')

    def _validate(self,tool,action,params,snapshot,*,parent_export=False):
        self._check_anchors()
        self._assert_live(snapshot)
        self._require_empty_target()
        key=tool,action
        if parent_export or snapshot!=self.metadata:
            raise ValueError('PQ review requires its exact closed current timeline')
        if key==('render','hdr_review_create_job') and self.bound_job is None and params==self.parameters:
            return
        if (key==('render','hdr_review_start_job') and not self.start_dispatched and self.bound_job is not None
                and params=={'job_id':self.bound_job['JobId'],'bound_job':self.bound_job}):
            self.start_dispatched=True
            return
        raise ValueError('Action is outside the single scoped PQ render')

    def _check_created(self,value,after,*,require_empty=True):
        self._same_content(after)
        if require_empty:
            self._require_empty_target()
        job=value['job']
        expected={'JobId':value['job_id'],'TargetDir':str(self.output_directory),'OutputFilename':NAME,
                      'TimelineName':after['structure']['name'],'RenderMode':'Single clip',
                      'MarkIn':self.parameters['start'],'MarkOut':self.parameters['end']-1,
                      'IsExportVideo':True,'IsExportAudio':False,'FormatWidth':1920,'FormatHeight':1080,
                      'VideoCodec':value['codec_label'],'VideoFormat':value['format_label']}
        rate=float(job['FrameRate'])
        if (set(job)!=set(expected)|{'FrameRate'}
                or any(type(job[k]) is not type(v) or job[k]!=v for k,v in expected.items())
                or not math.isfinite(rate) or abs(rate-self.parameters['fps'])>0.001):
            raise ValueError('Resolve PQ render job differs from its approved scope')
        return job

    def _check_create_view(self,before,after):
        end=self.parameters['end']
        fps=self.parameters['fps']
        if before['view']!=after['view'] and (
                before['view']['page']!=after['view']['page']
                or before['view']['timecode']!=frame_timecode(end,fps)
                or after['view']['timecode']!=frame_timecode(end-1,fps)):
            raise ValueError('PQ review view moved outside its exact end-frame clamp')

    def _verify(self,tool,action,params,value,before,after,*,parent_export=False):
        if (tool,action)==('render','hdr_review_create_job'):
            self._check_create_view(before,after)
            self.bound_job=self._check_created(value,after)
            self.baseline=after
        elif (tool,action)==('render','hdr_review_start_job'):
            self._same_content(after,rendering=True)
            if value.get('job_id')!=self.bound_job['JobId'] or type(value.get('start_acknowledged')) is not bool:
                raise ValueError('PQ render start reply did not identify the one bound job')
        else:
            raise ValueError('PQ review has no postcondition for this action')
        self.metadata=after


def _queued_attempt(backend,files,*,require_empty=True):
    claim=files.obj(backend.job/CLAIM_FILE,backend.job)
    journal=_directory(claim['journal_directory'])
    if journal.parent!=backend.job or not journal.name.startswith('native-official-hdr-pq-review-'):
        raise ValueError('PQ queue claim left its original job')
    backend.output_directory=_directory(journal/'media')
    backend.output=backend.output_directory/NAME
    if claim!={'plan_sha256':backend.digest,'timeline_id':backend.expected_context['timeline_id'],
              'journal_directory':str(journal),'output_path':str(backend.output)}:
        raise ValueError('PQ queue claim identity changed')
    info=backend.output_directory.lstat()
    backend.directory_identity=(info.st_dev,info.st_ino)
    if require_empty:
        backend._require_empty_target()
    backend.parameters['output_directory']=str(backend.output_directory)
    binding=files.obj(journal/'binding.json',journal)
    prepared,dispatched,observed=[
        files.obj(journal/f'operation-0001.{stage}.json',journal)
        for stage in ('prepared','dispatched','observed')]
    verified_create=(journal/'operation-0001.verified.json').is_file()
    if (binding.get('job_id')!=backend.job.name or binding.get('plan_sha256')!=backend.digest
            or binding.get('plan_path')!=str(backend.plan_path) or binding.get('purpose')!=backend.purpose
            or prepared.get('action')!='hdr_review_create_job' or prepared.get('tool')!='render'
            or prepared.get('params')!=backend.parameters or prepared.get('expected_context')!=backend.expected_context
            or any(prepared.get(k)!=v for k,v in binding.items())
            or {k:v for k,v in dispatched.items() if k!='dispatched_at'}!=prepared):
        raise ValueError('PQ queue adoption is limited to the original create and end-frame clamp')
    before,after=prepared['preflight'],observed['snapshot']
    backend._assert_live(before)
    backend._check_create_view(before,after)
    job=backend._check_created(observed['value'],after,require_empty=require_empty)
    if verified_create:
        verified=files.obj(journal/'operation-0001.verified.json',journal)
        authority=files.obj(journal/'operation-0001.authority.json',journal)
        if (require_empty or any(verified.get(k)!=v for k,v in prepared.items())
                or verified.get('status')!='verified' or verified.get('value')!=observed['value']
                or verified.get('readback')!=after or authority.get('operation_id')!='operation-0001'
                or authority.get('job_id')!=backend.job.name or authority.get('journal_directory')!=str(journal)):
            raise ValueError('Verified PQ create did not retain its exact ACK and authority')
        return journal,job,after,None
    unknown=files.obj(journal/'operation-0001.unknown.json',journal)
    if (set(p.name for p in journal.glob('operation-*.json'))!={
            f'operation-0001.{stage}.json' for stage in ('prepared','dispatched','observed','unknown')}
            or before['view']==after['view']
            or unknown!={'status':'unknown','automatic_retry_allowed':False,'failure':{'kind':'local_or_transport_failure'}}):
        raise ValueError('PQ queue adoption did not stop at the observed end-frame clamp')
    closed=files.obj(journal/'unknown-client-close.json',journal)
    from scripts.resolve_delivery_restart import _checked_close
    _checked_close(closed.get('client'))
    if (closed.get('job_id')!=backend.job.name or closed.get('plan_sha256')!=backend.digest
            or closed.get('journal_directory')!=str(journal) or closed.get('operation_outcome')!='unknown'
            or closed.get('automatic_retry_allowed') is not False):
        raise ValueError('PQ queue adoption lacks the original stopped official client')
    return journal,job,after,closed


def _started_attempt(backend,files,queue,row,snapshot):
    start=files.obj(backend.job/START_CLAIM,backend.job)
    journal=_directory(start['journal_directory'])
    confirmed_create=journal==queue
    if not confirmed_create:
        adoption=files.obj(queue/RECOVERY_FILE,queue)
        if (adoption['status']!='hdr_pq_ready_job_adopted' or adoption['job']!=row
                or adoption['directory_identity']!=list(backend.directory_identity)
                or adoption['snapshot_sha256']!=files.hashes[str(queue/'operation-0001.observed.json')]
                or not (queue/'retired-pq-queue-authority'/'completed-retirement.json').is_file()):
            raise ValueError('PQ completion has no exact previously adopted queue')
    if (start['plan_sha256']!=backend.digest or start['job_id']!=row['JobId']
            or journal.parent!=backend.job or not journal.name.startswith('native-official-hdr-pq-review-')
            or confirmed_create and not (queue/'operation-0001.verified.json').is_file()):
        raise ValueError('PQ completion has no exact adopted queue and single start')
    operation='operation-0002' if confirmed_create else 'operation-0001'
    expected_files={f'{operation}.{stage}.json' for stage in ('prepared','dispatched','unknown')}
    if confirmed_create:
        expected_files|={f'operation-0001.{stage}.json'
                         for stage in ('prepared','dispatched','observed','verified','authority')}
    binding=files.obj(journal/'binding.json',journal)
    prepared,dispatched,unknown=[files.obj(journal/f'{operation}.{stage}.json',journal)
                                 for stage in ('prepared','dispatched','unknown')]
    diagnostic={'kind':'official_protocol_error','diagnostic':{
        'error_sha256':'e0e8a7d828f3b6f7b549d6dc3088553e053ed3012e3cb362f07af5150afe6d31',
        'exception_type':'ValueError','reason':'official_script_error','reported_fixed_assertion':None}}
    if (set(p.name for p in journal.glob('operation-*.json'))!=expected_files
            or binding.get('job_id')!=backend.job.name or binding.get('plan_sha256')!=backend.digest
            or binding.get('plan_path')!=str(backend.plan_path) or binding.get('purpose')!=backend.purpose
            or prepared.get('tool')!='render' or prepared.get('action')!='hdr_review_start_job'
            or prepared.get('params')!={'job_id':row['JobId'],'bound_job':row}
            or prepared.get('expected_context')!=backend.expected_context or prepared.get('preflight')!=snapshot
            or any(prepared.get(k)!=v for k,v in binding.items())
            or {k:v for k,v in dispatched.items() if k!='dispatched_at'}!=prepared
            or unknown!={'status':'unknown','automatic_retry_allowed':False,'failure':diagnostic}):
        raise ValueError('PQ completion cannot prove the original start boundary')
    from scripts.resolve_delivery_restart import _checked_close
    closed=files.obj(journal/'unknown-client-close.json',journal)
    _checked_close(closed.get('client'))
    if (closed.get('job_id')!=backend.job.name or closed.get('plan_sha256')!=backend.digest
            or closed.get('journal_directory')!=str(journal) or closed.get('operation_outcome')!='unknown'
            or closed.get('automatic_retry_allowed') is not False):
        raise ValueError('PQ completion lacks the original stopped renderer client')
    return journal,closed,operation


async def reconcile_hdr_pq_queue(workspace,plan_path,digest):
    """Adopt one existing queue row or completed render without new render mutations."""
    from scripts.resolve_official_mcp import OfficialMCP
    from scripts.resolve_pending_quarantine import _sync
    from scripts.resolve_production_actions import compile_production_action
    backend=OfficialHDRPQReviewBackend(workspace,plan_path,digest)
    root=backend.workspace/'work'
    lock=root/'.resolve-internal-host.lock'
    fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        identity=os.fstat(fd)
        if not stat.S_ISREG(identity.st_mode) or identity.st_uid!=os.getuid() or identity.st_nlink!=1 or identity.st_mode&0o077:
            raise ValueError('PQ queue recovery lock is unsafe')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        files=_Files()
        completed=os.path.lexists(backend.job/START_CLAIM)
        journal,row,snapshot,closed=_queued_attempt(backend,files,require_empty=not completed)
        operation='operation-0001'
        if completed:
            journal,closed,operation=_started_attempt(backend,files,journal,row,snapshot)
        recovery=journal/(COMPLETE_FILE if completed else RECOVERY_FILE)
        if recovery.is_file() and not os.path.lexists(root/DELIVERY_RETIREMENT_BLOCKER):
            return files.obj(recovery,journal)
        blocker=root/DELIVERY_RETIREMENT_BLOCKER
        marker={'purpose':'publish_hdr_pq_completion' if completed else 'adopt_hdr_pq_queue',
                'journal_directory':str(journal),'plan_sha256':digest}
        if os.path.lexists(blocker) and files.obj(blocker,root)!=marker:
            raise ValueError('Another native retirement owns the global blocker')
        archive=journal/'retired-pq-queue-authority'
        archive.mkdir(mode=0o700,exist_ok=True)
        _directory(archive)
        pinned={}
        for name,key in ((ACTIVE_NATIVE_WRITE,'active_authority_sha256'),
                         (OFFICIAL_NATIVE_SESSION,'session_authority_sha256')):
            live=root/name
            archived=archive/name
            if os.path.lexists(live)==os.path.lexists(archived):
                raise ValueError('PQ queue recovery cannot uniquely locate its original native authority')
            source=live if os.path.lexists(live) else archived
            value=files.obj(source,source.parent,closed[key])
            if (value.get('plan_sha256')!=digest or value.get('job_id')!=backend.job.name
                    or value.get('journal_directory')!=str(journal)
                    or name==ACTIVE_NATIVE_WRITE and (value.get('operation_id')!=operation
                        or value.get('expected_context')!=backend.expected_context)):
                raise ValueError('Foreign native authority blocks PQ queue adoption')
            if name==OFFICIAL_NATIVE_SESSION:
                try:
                    os.kill(value['owner_pid'],0)
                except ProcessLookupError:
                    pass
                else:
                    raise ValueError('Original PQ queue process is still alive')
            pinned[name]=source
        bound={'job_id':row['JobId'],'bound_job':row}
        expected_status={'job_id':row['JobId'],'rendering':False,'status':{
            'JobStatus':'Complete' if completed else 'Ready','CompletionPercentage':100 if completed else 0}}
        snapshots=[]
        async with OfficialMCP() as client:
            for _ in range(2):
                for tool,action,params,expected in (
                    ('production','snapshot',backend._snapshot_params(),snapshot),
                    ('render','hdr_review_job_status',bound,expected_status),
                ):
                    spec,script,_=compile_production_action(tool,action,params,backend.expected_context)
                    if spec.writes:
                        raise ValueError('Queue adoption only admits official readback')
                    result=await client._fixed_script(script)
                    if result.get('context')!=backend.expected_context:
                        raise ValueError('PQ review returned another native context')
                    if completed and tool=='production':
                        backend._same_content(result['value'])
                        snapshots.append(result['value'])
                    elif result['value']!=expected:
                        raise ValueError('PQ review queue or native timeline changed during adoption')
        if completed and snapshots[0]!=snapshots[1]:
            raise ValueError('PQ completion native state is unstable')
        files.finish()
        measurements={}
        if completed:
            from scripts.openmontage_hdr_pq_measurement import inspect_pq_review
            before=_Files.stamp(backend.output.lstat())
            measurements=await asyncio.to_thread(inspect_pq_review,backend.output,native_rate(backend.parameters['fps']),
                backend.parameters['end']-backend.parameters['start'],backend.parameters['start'],backend.result['after_frames'])
            if _Files.stamp(backend.output.lstat())!=before:
                raise ValueError('PQ completed movie changed during measurement')
            files.finish()
        else:
            backend._require_empty_target()
        if (lock.lstat().st_dev,lock.lstat().st_ino)!=(identity.st_dev,identity.st_ino):
            raise ValueError('PQ queue recovery lost its lease')
        record={'status':'hdr_pq_review_measured' if completed else 'hdr_pq_ready_job_adopted',
                'plan_sha256':digest,'timeline_id':backend.expected_context['timeline_id'],
                'job':row,'output_path':str(backend.output),'directory_identity':list(backend.directory_identity),
                'snapshot_sha256':None if completed else files.hashes[str(journal/'operation-0001.observed.json')],
                'new_job_creates':0,'new_render_starts':0}
        if completed:
            record.update(measurements,receipt_path=str(recovery),original_start_outcome='unknown',
                          reference_white_verified=False,visual_verified=False,final_film=False,
                          output_identity=list(before),terminal_status=expected_status)
        if not os.path.lexists(blocker):
            _event(blocker,marker)
        if os.path.lexists(recovery):
            if files.obj(recovery,journal)!=record:
                raise ValueError('PQ queue adoption receipt changed')
        else:
            _event(recovery,record)
        for name,path in pinned.items():
            if path.parent==root:
                os.rename(path,archive/name)
                _sync(archive)
                _sync(root)
        os.rename(blocker,archive/'completed-retirement.json')
        _sync(archive)
        _sync(root)
        return record
    finally:
        os.close(fd)


async def render_hdr_pq_review(workspace,plan_path,digest):
    from scripts.openmontage_hdr_pq_measurement import inspect_pq_review
    backend=OfficialHDRPQReviewBackend(workspace,plan_path,digest)
    adopted=os.path.lexists(backend.job/CLAIM_FILE)
    if adopted:
        files=_Files()
        journal,job,snapshot,_=_queued_attempt(backend,files)
        recovery=files.obj(journal/RECOVERY_FILE,journal)
        if (recovery['status']!='hdr_pq_ready_job_adopted' or recovery['job']!=job
                or recovery['snapshot_sha256']!=files.hashes[str(journal/'operation-0001.observed.json')]
                or recovery['directory_identity']!=list(backend.directory_identity)):
            raise ValueError('PQ review already has an unresolved queue attempt')
        backend.anchors.update(files.hashes)
        backend.baseline=snapshot
        backend.bound_job=job
    async with backend:
        await backend('resolve_control','launch')
        if not adopted:
            backend.output_directory.mkdir(mode=0o700)
            info=backend.output_directory.stat()
            backend.directory_identity=(info.st_dev,info.st_ino)
            _event(backend.job/CLAIM_FILE,{'plan_sha256':digest,'timeline_id':backend.expected_context['timeline_id'],
                   'journal_directory':str(backend.directory),'output_path':str(backend.output)})
            await backend._write('render','hdr_review_create_job',backend.parameters)
        # A render is never started a second time after interrupted evidence.
        _event(backend.job/START_CLAIM,{'plan_sha256':digest,'job_id':backend.bound_job['JobId'],
                                      'journal_directory':str(backend.directory)})
        bound={'job_id':backend.bound_job['JobId'],'bound_job':backend.bound_job}
        start=await backend._write('render','hdr_review_start_job',bound)
        for _ in range(240):
            status,context,_=await backend._script('render','hdr_review_job_status',bound)
            if context!=backend.expected_context:
                raise ValueError('PQ review status came from another Resolve timeline')
            state=status['status']['JobStatus']
            if state not in {'Ready','Rendering'} and status['rendering'] is False:
                break
            await asyncio.sleep(.5)
        else:
            raise ValueError('PQ review observation expired; keep the bound render for reconciliation')
        _event(backend.directory/'render-terminal.json',status)
        if state!='Complete':
            raise ValueError('Bound Resolve PQ render ended with '+state)
        backend._same_content(await backend._snapshot())
        backend._check_anchors()
        stride=backend.parameters['end']-backend.parameters['start']
        rate=native_rate(backend.parameters['fps'])
        output_identity=_Files.stamp(backend.output.lstat())
        measurements=await asyncio.to_thread(inspect_pq_review,backend.output,rate,stride,
            backend.parameters['start'],backend.result['after_frames'])
        if _Files.stamp(backend.output.lstat())!=output_identity:
            raise ValueError('PQ review output changed during measurement')
        backend._same_content(await backend._snapshot())
        backend._check_anchors()
        receipt={'status':'hdr_pq_review_measured','timeline_id':backend.expected_context['timeline_id'],
                 'plan_sha256':digest,'output_path':str(backend.output),'render_job_id':backend.bound_job['JobId'],
                 'start_acknowledged':start['start_acknowledged'],'native_operations':backend.sequence,
                 'reference_white_verified':False,'visual_verified':False,'final_film':False,
                 'output_identity':list(output_identity),**measurements}
        _event(backend.directory/'business-result.json',receipt)
    return {'status':receipt['status'],'timeline_id':receipt['timeline_id'],'output_path':receipt['output_path'],
            'receipt_path':str(backend.directory/'business-result.json'),
            'sample_count':len(measurements['samples']),'reference_white_verified':False}
