"""Measure a single native PQ render of the verified managed HDR work copy."""
import asyncio
import hashlib
from fractions import Fraction
from pathlib import Path
import secrets

from scripts.openmontage_hdr_pq_measurement import inspect_pq_review, scan_pq_review_peaks
from scripts.openmontage_hdr_technical import hdr_managed_plan_state
from scripts.openmontage_preview import load_job
from scripts.openmontage_source_clock import native_rate
from scripts.openmontage_source_color import _run_json
from scripts.resolve_backend import _create, _read, canonical, official_capability_backend, read_hdr_parent
from scripts.resolve_hdr_managed_work import (WORK_READY, _check_managed_layout, _context,
    _closed_native_operation, _without_video_integer_projection, hdr_managed_work_state, verify_live_hdr_source_clock)
from scripts.resolve_offline_drx import offline_drx
from scripts.resolve_production_backend import _sha
from scripts.resolve_task_backend import _task_lock

CLAIM='hdr-managed-review-claim.json'
REVIEW_MEASURED='managed_hdr_pq_review_measured'
NAME='PQ-Technical-Review'
FULL_SCAN='full-pq-peak-scan.json'
REVISION_CLAIM='hdr-managed-peak-revision-claim.json'
EXPOSURE_CLAIM='hdr-managed-peak-exposure-claim.json'
CREATIVE_CLAIM='hdr-managed-creative-checked-review-claim.json'
CREATIVE_RENDER_RECOVERY='hdr-managed-creative-render-continuation.json'
UNCHANGED='unchanged-video-packets.json'
QUEUE_ADOPTION='queue-adoption.json'
START_RECOVERY='start-recovery.json'


def _claim_path(job,revision):
    if revision=='creative':
        recovery=job/CREATIVE_RENDER_RECOVERY
        return recovery if recovery.exists() or recovery.is_symlink() else job/CREATIVE_CLAIM
    return job/(EXPOSURE_CLAIM if revision=='exposure' else REVISION_CLAIM if revision else CLAIM)


def _queue_return_missing(directory):
    return ({p.name for p in directory.glob('*.unknown.json')}=={'queue-review.unknown.json'}
            and ((directory/'load-work.verified.json').is_file()
                 or _read(directory/'plan.json').get('verified_creative') is not None)
            and not (directory/'start-review.dispatched.json').exists()
            and not (directory/'restore-parent.dispatched.json').exists())


def _adopted_directory(origin,digest):
    pointer=origin/QUEUE_ADOPTION
    if not pointer.exists() and not pointer.is_symlink():
        return None
    claim=_read(pointer)
    directory=Path(claim['directory'])
    if (directory.parent!=origin.parent or directory.resolve(strict=True)!=directory
            or not directory.name.startswith('resolve-official-managed-hdr-render-adoption-')):
        raise ValueError('Managed PQ adoption left the scoped work directory')
    plan=_read(directory/'plan.json')
    proof=_read(directory/'adopted-queue.json')
    if (plan['format']!='official-managed-hdr-render-adoption-1' or plan['assembly_sha256']!=digest
            or plan['origin']!=str(origin) or proof['origin']!=str(origin)
            or plan['adoption_sha256']!=_sha(directory/'adopted-queue.json')
            or claim['plan_sha256']!=hashlib.sha256(canonical(plan)).hexdigest()
            or not _queue_return_missing(origin)
            or any(_sha(origin/name)!=sha for name,sha in proof['origin_sha256'].items())):
        raise ValueError('Managed PQ queue adoption proof changed')
    return directory


def _creative_start_unknown(origin):
    return ({path.name for path in origin.glob('*.unknown.json')}=={'start-review.unknown.json'}
            and not (origin/'start-review.verified.json').exists()
            and not (origin/'restore-parent.dispatched.json').exists())


def _creative_start_inputs(origin,digest):
    plan=_read(origin/'plan.json')
    if not _creative_start_unknown(origin) or plan['plan_sha256']!=digest or plan['revision']['method']!='creative':
        raise ValueError('Managed PQ recovery requires a single unknown creative start')
    pin=_read(origin/'backend-binding.json')
    prepared=_read(origin/'start-review.prepared.json')
    dispatch=_read(origin/'start-review.dispatched.json')
    queue=_closed_native_operation(origin,'queue-review')
    cuts=plan['revision']['cuts']
    selection=_closed_native_operation(origin,'select-revision')
    grades=[_closed_native_operation(origin,f"style-{row['cut_index']:03d}") for row in cuts]
    working={key:value for key,value in grades[-1]['readback_result'].items() if key!='creative_labels'}
    target=_context(working['identity'])
    expected={**target,'job_id':queue['result']['job_id']}
    if (pin['plan_sha256']!=hashlib.sha256(canonical(plan)).hexdigest()
            or any(prepared.get(key)!=value for key,value in pin.items())
            or prepared['operation_id']!='start-review' or prepared['action']!='start_managed_hdr_review'
            or prepared['params']!=expected or {k:v for k,v in dispatch.items() if k!='dispatched_at'}!=prepared
            or queue['action']!='queue_managed_hdr_review'
            or queue['params']!={**target,'output_directory':str(origin/'media'),'output_name':NAME,
                                 'range_start':working['start'],'range_end':working['end']}
            or selection['result']['id']!=target['timeline_id']
            or any(row['params']['timeline_id']!=target['timeline_id'] for row in grades)):
        raise ValueError('Managed PQ start lost its exact native queue or grade binding')
    return plan, working, queue, expected


def _creative_terminal(status, expected):
    return (status.get('job_id')==expected['job_id'] and status.get('rendering') is False
            and status.get('status')=={'JobStatus':'Complete','CompletionPercentage':100})


def _creative_start_recovery(origin,digest):
    pointer=origin/START_RECOVERY
    if not pointer.is_file():
        return None
    claim=_read(pointer)
    directory=Path(claim['directory'])
    if (directory.parent!=origin.parent or directory.resolve(strict=True)!=directory
            or not directory.name.startswith('resolve-official-managed-hdr-start-recovery-')):
        raise ValueError('Managed PQ start recovery left the task workspace')
    plan,_,_,expected=_creative_start_inputs(origin,digest)
    recovery=_read(directory/'plan.json')
    if (recovery!={'assembly_sha256':digest,'origin':str(origin),'origin_plan_sha256':_sha(origin/'plan.json'),
                   'start_dispatch_sha256':_sha(origin/'start-review.dispatched.json'),
                   'terminal':recovery['terminal'],'restore':{**_context(expected),**plan['restore_target']}}
            or not _creative_terminal(recovery['terminal'],expected)
            or claim['plan_sha256']!=hashlib.sha256(canonical(recovery)).hexdigest()):
        raise ValueError('Managed PQ completion evidence has changed')
    if not (directory/'restore-parent.verified.json').is_file() or not (directory/'parent-revalidated.json').is_file():
        return None
    restored=_closed_native_operation(directory,'restore-parent')
    if (restored['action']!='restore_project' or restored['plan_sha256']!=claim['plan_sha256']
            or restored['params']!=recovery['restore']
            or _context(restored['readback_result'])!=_context(plan['parent'])
            or _read(directory/'parent-revalidated.json')!={'restore_sha256':_sha(directory/'restore-parent.verified.json')}):
        raise ValueError('Managed PQ start recovery did not restore the bound parent')
    return directory


async def _recover_completed_creative(workspace,origin,receipt,digest,work_sha):
    from scripts.resolve_internal_instance import host_instance
    from scripts.resolve_official_actions import OfficialActions
    from scripts.resolve_official_mcp import OfficialMCP
    plan,working,queue,expected=_creative_start_inputs(origin,digest)
    pointer=origin/START_RECOVERY
    recovery_directory=_creative_start_recovery(origin,digest)
    if recovery_directory is None:
        if not pointer.exists():
            async with OfficialMCP() as client:
                with host_instance(workspace):
                    native=OfficialActions(client)
                    status=await native('capability','render_status',expected)
                    if not _creative_terminal(status,expected):
                        raise ValueError('Managed PQ start outcome is unknown until the exact native job completes')
                    jobs=await native('capability','render_jobs',_context(expected))
                    if _bound_render_queue(jobs['jobs'],queue['params'],working)['JobId']!=expected['job_id']:
                        raise ValueError('Managed PQ completion did not match the queued job')
                    current=await native('capability','managed_hdr_work_state')
                    local_clock=receipt.get('source_clock_validation')
                    if _stable_managed_snapshot(current,local_clock)!=_stable_managed_snapshot(working,local_clock):
                        raise ValueError('Managed PQ recovery lost its verified creative timeline')
                    if local_clock:
                        await _check_managed_layout(native,current,None,receipt,receipt['shots'],True)
            token='managed-hdr-start-recovery-'+secrets.token_hex(8)
            recovery_directory=origin.parent/('resolve-official-'+token)
            recovery_directory.mkdir(mode=0o700)
            recovery={'assembly_sha256':digest,'origin':str(origin),'origin_plan_sha256':_sha(origin/'plan.json'),
                      'start_dispatch_sha256':_sha(origin/'start-review.dispatched.json'),'terminal':status,
                      'restore':{**_context(expected),**plan['restore_target']}}
            _create(recovery_directory/'plan.json',recovery)
            _create(pointer,{'directory':str(recovery_directory),
                             'plan_sha256':hashlib.sha256(canonical(recovery)).hexdigest()})
        claim=_read(pointer)
        recovery_directory=Path(claim['directory'])
        recovery=_read(recovery_directory/'plan.json')
        async with official_capability_backend(workspace,recovery_directory,
                job_id=recovery_directory.name.removeprefix('resolve-official-'),plan_sha256=claim['plan_sha256']) as native:
            restored=recovery_directory/'restore-parent.verified.json'
            if not restored.is_file():
                await native.write('restore-parent','capability','restore_project',recovery['restore'])
            await _verify_restored_parent(native,plan['parent'],_read(origin/'parent-before.json'),
                                          _read(origin/'parent-settings-before.json'),receipt)
            _create(recovery_directory/'parent-revalidated.json',{'restore_sha256':_sha(restored)})
    if _creative_start_recovery(origin,digest) is None:
        raise ValueError('Managed PQ start recovery requires exact native closure')
    if not (origin/'result.json').is_file():
        await _measure_managed_review(origin,working,plan['frames'],digest,work_sha)


def managed_review_state(job,work_path,digest,*,revision=False):
    marker=_claim_path(job,revision)
    if not marker.exists() and not marker.is_symlink():
        return {'hdr_managed_review_status':'managed_hdr_review_ready'}
    claim=_read(marker)
    directory=Path(claim['directory'])
    if (directory.parent!=job.parent or directory.resolve(strict=True)!=directory
            or not directory.name.startswith('resolve-official-managed-hdr-review-')
            or claim['plan_sha256']!=digest or _sha(work_path)!=claim['work_sha256']):
        raise ValueError('Managed HDR PQ review claim does not bind the verified work copy')
    output=directory/'result.json'
    missing_return=_queue_return_missing(directory)
    adopted=_adopted_directory(directory,digest) if missing_return else None
    unknown_start=revision=='creative' and _creative_start_unknown(directory)
    if not output.exists():
        if missing_return:
            blocked=adopted is not None and any(adopted.glob('*.unknown.json'))
            return {'hdr_managed_review_status':('managed_hdr_review_requires_inspection' if blocked
                        else 'managed_hdr_review_queue_recoverable'),
                    'hdr_managed_review_receipt_path':str(marker)}
        resumable=unknown_start or ((directory/'start-review.verified.json').is_file()
                                    and not any(directory.glob('*.unknown.json')))
        return {'hdr_managed_review_status':'managed_hdr_review_resume_available' if resumable
                else 'managed_hdr_review_requires_inspection',
                'hdr_managed_review_receipt_path':str(marker)}
    result=_read(output)
    movie=directory/'media'/(NAME+'.mov')
    if (result['status']!=REVIEW_MEASURED or result['plan_sha256']!=digest
            or result['work_sha256']!=claim['work_sha256'] or result['parent_restored'] is not True
            or result['video_path']!=str(movie) or movie.resolve(strict=True)!=movie
            or result['video_bytes']!=movie.stat().st_size or result['video_mtime_ns']!=movie.stat().st_mtime_ns
            or (any(directory.glob('*.unknown.json')) and adopted is None
                and not (unknown_start and _creative_start_recovery(directory,digest)))):
        raise ValueError('Managed HDR PQ review no longer matches the native output')
    if adopted is not None:
        restored=_closed_native_operation(adopted,'restore-parent')
        started=_closed_native_operation(adopted,'start-review')
        terminal=_read(adopted/'review-terminal.json')
        plan=_read(adopted/'plan.json')
        if (any(adopted.glob('*.unknown.json')) or terminal['status'].get('JobStatus')!='Complete'
                or terminal['rendering'] is not False or terminal['job_id']!=started['result']['job_id']
                or _context(restored['readback_result'])!=_context(_read(directory/'plan.json')['parent'])
                or started['params']!=plan['start-review']):
            raise ValueError('Managed PQ adopted render has incomplete native closure')
    full=directory/FULL_SCAN
    if not full.exists() and not full.is_symlink():
        return {'hdr_managed_review_status':'managed_hdr_review_scan_ready',
                'hdr_managed_review_receipt_path':str(output),
                'hdr_managed_review_peak_exceeded':result['mastering_peak_exceeded']}
    scan=_read(full)
    plan=_read(directory/'plan.json')
    expected=[(index,row['end']-row['start']) for index,row in enumerate(plan['working']['rows'],1)]
    if (scan['plan_sha256']!=digest or scan['output_sha256']!=result['output_sha256']
            or scan['frames_scanned']!=int(result['video']['nb_frames'])
            or [(cut['cut_index'],cut['frames_scanned']) for cut in scan['cuts']]!=expected
            or scan['mastering_peak_exceeded']!=any(cut['frames_above_1000_nits']>0 for cut in scan['cuts'])):
        raise ValueError('Whole-render PQ scan differs from the verified movie and cut list')
    if revision and revision!='creative':
        revision_record=plan['revision']
        baseline=managed_review_state(job,work_path,digest)
        source_scan=Path(baseline['hdr_managed_review_receipt_path'])
        if (_sha(source_scan)!=revision_record['baseline_scan_sha256']
                or not baseline['hdr_managed_review_peak_exceeded']):
            raise ValueError('Managed HDR peak revision has lost its failed baseline')
        if revision=='exposure':
            first=managed_review_state(job,work_path,digest,revision=True)
            if (first['hdr_managed_review_status']!=REVIEW_MEASURED or not first['hdr_managed_review_peak_exceeded']
                    or _sha(Path(first['hdr_managed_review_receipt_path']))!=revision_record['previous_revision_sha256']):
                raise ValueError('Managed HDR exposure revision lacks the first measured failed correction')
        packet_path=directory/UNCHANGED
        if not packet_path.is_file():
            return {'hdr_managed_review_status':'managed_hdr_review_comparison_ready',
                    'hdr_managed_review_receipt_path':str(full)}
        packet=_read(packet_path)
        protected=[index for index in range(1,len(plan['working']['rows'])+1)
                   if index!=revision_record['cut_index']]
        if (packet['baseline_scan_sha256']!=revision_record['baseline_scan_sha256']
                or packet['revision_scan_sha256']!=_sha(full) or packet['unchanged'] is not True
                or packet['cut_index']!=revision_record['cut_index'] or packet['protected_cuts']!=protected):
            raise ValueError('Managed HDR revised review lost the unchanged-cut comparison')
    return {'hdr_managed_review_status':result['status'],'hdr_managed_review_receipt_path':str(full),
            'hdr_managed_review_peak_exceeded':result['mastering_peak_exceeded'] or scan['mastering_peak_exceeded']}


def _sample_frames(working):
    frames=[]
    sample_limit=min(5,45//len(working['rows']))
    for index,row in enumerate(working['rows'],1):
        start=row['start']
        span=row['end']-start-1
        offsets={span//2} if sample_limit==1 else {span*n//(sample_limit-1) for n in range(sample_limit)}
        for frame in sorted(start+offset for offset in offsets):
            frames.append({'cut_index':index,'record_frame':frame})
    return frames


async def render_hdr_managed_review(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        state=hdr_managed_plan_state(job,plan,receipt,digest)
        if state.get('hdr_managed_status')!='managed_hdr_plan_prepared':
            raise ValueError('Managed HDR PQ review requires current calibrated recipes')
        work_state=hdr_managed_work_state(job,Path(state['hdr_managed_receipt_path']),digest)
        if work_state.get('hdr_managed_work_status')!=WORK_READY:
            raise ValueError('Managed HDR PQ review requires completed grading and restore evidence')
        work_path=Path(work_state['hdr_managed_work_receipt_path'])
        return await _render_and_scan(workspace,job,receipt,digest,work_path)


def _bound_render_queue(rows,params,working):
    scope={'TargetDir':params['output_directory'],'OutputFilename':params['output_name']+'.mov'}
    candidates=[row for row in rows if all(row.get(key)==value for key,value in scope.items())]
    expected={'TimelineName':working['identity']['timeline_name'],'MarkIn':working['start'],
              'MarkOut':working['end']-1,'IsExportVideo':True,'IsExportAudio':False,
              'VideoCodec':'Apple ProRes 4444 XQ','VideoFormat':'QuickTime','FormatWidth':1920,
              'FormatHeight':1080,'RenderMode':'Single clip'}
    if len(candidates)!=1 or any(candidates[0].get(key)!=value for key,value in expected.items()):
        raise ValueError('Managed PQ queue must uniquely match the original job, exact timeline and output settings')
    row=candidates[0]
    if native_rate(row['FrameRate'])!=native_rate(working['fps']) or not row.get('JobId'):
        raise ValueError('Managed PQ adopted queue has a different clock or missing native job ID')
    return row


async def reconcile_hdr_managed_queue(workspace,plan_path,digest):
    from scripts.resolve_internal_instance import host_instance
    from scripts.resolve_official_actions import OfficialActions
    from scripts.resolve_official_mcp import OfficialMCP
    job,task_plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        state=hdr_managed_plan_state(job,task_plan,receipt,digest)
        work_state=hdr_managed_work_state(job,Path(state['hdr_managed_receipt_path']),digest)
        work_path=Path(work_state['hdr_managed_work_receipt_path'])
        review=managed_review_state(job,work_path,digest)
        candidates=[mode for mode in (False,True,'exposure','creative')
                    if _claim_path(job,mode).is_file()
                    and _queue_return_missing(Path(_read(_claim_path(job,mode))['directory']))
                    and not (Path(_read(_claim_path(job,mode))['directory'])/FULL_SCAN).is_file()]
        if not candidates and review['hdr_managed_review_status']==REVIEW_MEASURED:
            return review
        if len(candidates)!=1:
            raise ValueError('No unique managed PQ render queue is eligible for safe adoption')
        mode=candidates[0]
        if mode=='creative':
            from scripts.resolve_hdr_managed_creative import _prepared, _style_recommendation, _technical_input
            source=_technical_input(job,task_plan,receipt,digest)
            prepared_state,_=_prepared(job,source,_style_recommendation(job,task_plan,source,digest),digest)
            work_path=Path(prepared_state['hdr_creative_receipt_path'])
        review=managed_review_state(job,work_path,digest,revision=mode)
        if review['hdr_managed_review_status'] not in {'managed_hdr_review_queue_recoverable',
                'managed_hdr_review_scan_ready','managed_hdr_review_comparison_ready'}:
            raise ValueError('Managed PQ queue requires verified native adoption evidence')
        origin=Path(_read(_claim_path(job,mode))['directory'])
        plan=_read(origin/'plan.json')
        revision=plan.get('revision')
        if review['hdr_managed_review_status']!='managed_hdr_review_queue_recoverable':
            return await _render_and_scan(workspace,job,receipt,digest,work_path,revision=revision)
        working=_read(work_path)['working']
        if plan['working']!=working or plan['plan_sha256']!=digest:
            raise ValueError('Managed PQ adoption lost the verified technical timeline')
        entry=_context(working['identity'])
        verified_grade_names=[]
        if plan.get('verified_creative'):
            working=plan['verified_creative']['working']
        elif revision:
            verified_grade_names=(['select-revision']+[f"style-{r['cut_index']:03d}" for r in revision['cuts']]
                                  if mode=='creative' else ['select-revision','apply-revision'])
            selected=_closed_native_operation(origin,'select-revision')['result']['id']
            for name in verified_grade_names[1:]:
                grade=_closed_native_operation(origin,name)
                if grade['params']['timeline_id']!=selected:
                    raise ValueError('Managed PQ adoption lost verified grade scope')
            working={key:value for key,value in grade['readback_result'].items() if key!='creative_labels'}
        target=_context(working['identity'])
        dispatch=_read(origin/'queue-review.dispatched.json')
        prepared=_read(origin/'queue-review.prepared.json')
        params={**target,'output_directory':str(origin/'media'),'output_name':NAME,
                'range_start':working['start'],'range_end':working['end']}
        pin=_read(origin/'backend-binding.json')
        if (prepared['params']!=params or prepared['action']!='queue_managed_hdr_review'
                or prepared['operation_id']!='queue-review'
                or any(prepared.get(key)!=value for key,value in pin.items())
                or pin['plan_sha256']!=hashlib.sha256(canonical(plan)).hexdigest()
                or {k:v for k,v in dispatch.items() if k!='dispatched_at'}!=prepared
                or (not plan.get('verified_creative') and _closed_native_operation(origin,'load-work')['result']!=entry)):
            raise ValueError('Managed PQ adoption lost the exact failed queue intent')
        adopted=_adopted_directory(origin,digest)
        before,settings=(_read(origin/name) for name in ('parent-before.json','parent-settings-before.json'))
        if adopted is None:
            if list((origin/'media').iterdir()):
                raise ValueError('Unexpected media exists before managed PQ queue adoption')
            with host_instance(workspace):
                async with OfficialMCP() as client:
                    native=OfficialActions(client)
                    current=await native('capability','managed_hdr_work_state')
                    local_clock=receipt.get('source_clock_validation')
                    if _stable_managed_snapshot(current,local_clock)!=_stable_managed_snapshot(working,local_clock):
                        raise ValueError('Managed PQ queue adoption requires its exact active technical timeline')
                    if local_clock:
                        await _check_managed_layout(native,current,None,receipt,receipt['shots'],True)
                    jobs=await native('capability','render_jobs',target)
                    row=_bound_render_queue(jobs['jobs'],params,working)
                    queued=await native('capability','render_status',{**target,'job_id':row['JobId']})
                    if queued['rendering'] is not False or queued['status']!={'JobStatus':'Ready','CompletionPercentage':0}:
                        raise ValueError('Only an existing unstarted managed PQ render can be adopted')
            token='managed-hdr-render-adoption-'+secrets.token_hex(8)
            adopted=job.parent/('resolve-official-'+token)
            adopted.mkdir(mode=0o700)
            names=('plan.json','queue-review.prepared.json','queue-review.dispatched.json','queue-review.unknown.json',
                   *(() if plan.get('verified_creative') else ('load-work.verified.json',)),
                   *(name+'.verified.json' for name in verified_grade_names))
            _create(adopted/'adopted-queue.json',{'origin':str(origin),'origin_sha256':{name:_sha(origin/name) for name in names},
                                                'job':row,'status':queued})
            recovery={'format':'official-managed-hdr-render-adoption-1','assembly_sha256':digest,'origin':str(origin),
                      'adoption_sha256':_sha(adopted/'adopted-queue.json'),
                      'start-review':{**target,'job_id':row['JobId']},
                      'restore-parent':{**target,**plan['restore_target']}}
            _create(adopted/'plan.json',recovery)
            _create(origin/QUEUE_ADOPTION,{'directory':str(adopted),
                   'plan_sha256':hashlib.sha256(canonical(recovery)).hexdigest()})
        recovery=_read(adopted/'plan.json')
        status_path=adopted/'review-terminal.json'
        if not (adopted/'restore-parent.verified.json').is_file():
            async with official_capability_backend(workspace,adopted,
                    job_id=adopted.name.removeprefix('resolve-official-'),
                    plan_sha256=hashlib.sha256(canonical(recovery)).hexdigest()) as native:
                requested=recovery['start-review']
                if not (adopted/'start-review.verified.json').is_file():
                    live=await native('capability','render_jobs',target)
                    if _bound_render_queue(live['jobs'],params,working)!=_read(adopted/'adopted-queue.json')['job']:
                        raise ValueError('Managed PQ adopted job changed before start')
                    await native.write('start-review','capability','start_managed_hdr_review',requested)
                if not status_path.is_file():
                    terminal=await _wait_managed_render(native,requested)
                    _create(status_path,terminal)
                await native.write('restore-parent','capability','restore_project',recovery['restore-parent'])
                await _verify_restored_parent(native,plan['parent'],before,settings,receipt)
        terminal=_read(status_path)
        if terminal['status'].get('JobStatus')!='Complete' or terminal['rendering'] is not False:
            raise ValueError('Adopted PQ render ended without a completed output')
        _closed_native_operation(adopted,'restore-parent')
        await _measure_managed_review(origin,working,plan['frames'],digest,_sha(work_path))
        return await _render_and_scan(workspace,job,receipt,digest,work_path,revision=revision)


def _video_packets(path,packet_count):
    result=_run_json(['ffprobe','-v','error','-select_streams','v:0','-show_packets','-show_entries',
                      'packet=pts,duration,data_hash','-show_data_hash','sha256','-of','json',str(path)],
                      timeout=60,max_output=1024*1024)['packets']
    if (len(result)!=packet_count or any(type(row.get('pts')) is not int or not row.get('data_hash','').startswith('SHA256:')
                                        for row in result)
            or any(a['pts']>=b['pts'] for a,b in zip(result,result[1:]))):
        raise ValueError('PQ packet comparison requires every intra-coded frame in presentation order')
    return result


def _packet_hashes(path,packet_count):
    return [row['data_hash'] for row in _video_packets(path,packet_count)]


def _compare_revision_packets(baseline_scan,revision_scan,rows,cut_index):
    baseline=_read(baseline_scan.parent/'result.json')
    revised=_read(revision_scan.parent/'result.json')
    start,total=rows[0]['start'],rows[-1]['end']-rows[0]['start']
    before=_packet_hashes(Path(baseline['video_path']),total)
    after=_packet_hashes(Path(revised['video_path']),total)
    same=[]
    for index,row in enumerate(rows,1):
        if index==cut_index:
            continue
        bounds=slice(row['start']-start,row['end']-start)
        same.append(index)
        if before[bounds]!=after[bounds]:
            raise ValueError('PQ revision changed encoded video packets in a protected cut')
    return same


def _revision_cut(scan,working):
    affected=[cut['cut_index'] for cut in scan['cuts'] if cut['frames_above_1000_nits']]
    if (len(affected)==1 and 1<=affected[0]<=len(working['rows']) and scan['peak_channel_nits']<=1050
            and working['rows'][affected[0]-1]['input_color_space']=='S-Gamut3.Cine/S-Log3'):
        return affected[0]
    return None


def managed_peak_revision_state(job,work_path,digest,baseline):
    if baseline.get('hdr_managed_review_status')!=REVIEW_MEASURED or not baseline.get('hdr_managed_review_peak_exceeded'):
        return {}
    exposure=_claim_path(job,'exposure')
    mode='exposure' if exposure.exists() or exposure.is_symlink() else True
    if _claim_path(job,mode).exists() or _claim_path(job,mode).is_symlink():
        revised=managed_review_state(job,work_path,digest,revision=mode)
        if revised['hdr_managed_review_status']==REVIEW_MEASURED:
            return {**revised,'hdr_managed_peak_can_revise':mode is True and revised['hdr_managed_review_peak_exceeded']}
        if revised['hdr_managed_review_status']=='managed_hdr_review_queue_recoverable':
            return revised
        can_resume=revised['hdr_managed_review_status'] in {
            'managed_hdr_review_resume_available','managed_hdr_review_scan_ready','managed_hdr_review_comparison_ready'}
        return {'hdr_managed_peak_can_revise':can_resume,
                'hdr_managed_review_status':'managed_hdr_revision_in_progress' if can_resume else 'managed_hdr_revision_requires_inspection',
                'hdr_managed_review_receipt_path':revised['hdr_managed_review_receipt_path']}
    cut=_revision_cut(_read(Path(baseline['hdr_managed_review_receipt_path'])),_read(work_path)['working'])
    return {'hdr_managed_peak_can_revise':cut is not None}


async def revise_hdr_managed_peak(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        state=hdr_managed_plan_state(job,plan,receipt,digest)
        work_state=hdr_managed_work_state(job,Path(state['hdr_managed_receipt_path']),digest)
        if work_state.get('hdr_managed_work_status')!=WORK_READY:
            raise ValueError('Peak revision requires the verified managed HDR work copy')
        work_path=Path(work_state['hdr_managed_work_receipt_path'])
        baseline=managed_review_state(job,work_path,digest)
        if baseline['hdr_managed_review_status']!=REVIEW_MEASURED or not baseline['hdr_managed_review_peak_exceeded']:
            raise ValueError('Peak revision requires a measured failure at the mastering limit')
        baseline_path=Path(baseline['hdr_managed_review_receipt_path'])
        baseline_scan=_read(baseline_path)
        work=_read(work_path)['working']
        cut=_revision_cut(baseline_scan,work)
        if cut is None:
            raise ValueError('The measured high peak needs its own verified correction')
        revision={'cut_index':cut,'baseline_scan_sha256':_sha(baseline_path)}
        first=await _render_and_scan(workspace,job,receipt,digest,work_path,revision=revision)
        if not first['hdr_managed_review_peak_exceeded']:
            return first
        revision.update(method='exposure',previous_revision_sha256=_sha(Path(first['hdr_managed_review_receipt_path'])))
        return await _render_and_scan(workspace,job,receipt,digest,work_path,revision=revision)


async def _render_and_scan(workspace,job,receipt,digest,work_path,*,revision=None):
    mode=revision.get('method',True) if revision else False
    result=managed_review_state(job,work_path,digest,revision=mode)
    if result['hdr_managed_review_status']==REVIEW_MEASURED:
        return result
    if mode=='creative' and result['hdr_managed_review_status']=='managed_hdr_review_resume_available':
        origin=Path(_read(_claim_path(job,mode))['directory'])
        if _creative_start_unknown(origin):
            await _recover_completed_creative(workspace,origin,receipt,digest,_sha(work_path))
            result=managed_review_state(job,work_path,digest,revision=mode)
    if result['hdr_managed_review_status'] not in {'managed_hdr_review_scan_ready','managed_hdr_review_comparison_ready'}:
        result=await _review(workspace,job,receipt,digest,work_path,revision=revision,
                             resume=result['hdr_managed_review_status']!='managed_hdr_review_ready')
    directory=Path(result['hdr_managed_review_receipt_path']).parent
    render=_read(directory/'result.json')
    native_plan=_read(directory/'plan.json')
    rows=native_plan['working']['rows']
    full=directory/FULL_SCAN
    if not full.exists():
        ranges=[(row['start'],row['end']) for row in rows]
        scan=await asyncio.to_thread(scan_pq_review_peaks,render['video_path'],render['video'],ranges)
        _create(full,{**scan,'output_sha256':render['output_sha256'],'plan_sha256':digest})
    if revision and mode!='creative' and not (directory/UNCHANGED).is_file():
        baseline=Path(managed_review_state(job,work_path,digest)['hdr_managed_review_receipt_path'])
        unchanged=await asyncio.to_thread(_compare_revision_packets,baseline,full,rows,revision['cut_index'])
        _create(directory/UNCHANGED,{'unchanged':True,'protected_cuts':unchanged,'cut_index':revision['cut_index'],
            'baseline_scan_sha256':_sha(baseline),'revision_scan_sha256':_sha(full)})
    return managed_review_state(job,work_path,digest,revision=mode)


def _stable_managed_snapshot(state,local_clock,*,duplicated=False):
    excluded=({'source_start','source_end'} if local_clock else set())|({'id'} if duplicated else set())
    return {**state,'rows':[{key:value for key,value in row.items() if key not in excluded}
                            for row in state['rows']]}


async def _apply_revision(native,directory,plan,target,receipt):
    revision=plan['revision']
    original=plan['working']
    duplicate=await native.write('duplicate-revision','capability','duplicate',{
        **target,'name':revision['duplicate_name']})
    result=duplicate['result']
    await native.write('select-revision','capability','select',{
        **target,'timeline_id':result['current_timeline_id'],'target_id':result['id']})
    target={**target,'timeline_id':result['id']}
    before=await native('capability','managed_hdr_work_state')
    local_clock=receipt.get('source_clock_validation')
    def logical_rows(state):
        return _stable_managed_snapshot(state,local_clock,duplicated=True)['rows']
    if (logical_rows(before)!=logical_rows(original) or before['settings']!=original['settings']
            or (before['start'],before['end'])!=(original['start'],original['end'])
            or _context(before['identity'])!=target):
        raise ValueError('HDR peak revision copy differs from the verified technical timeline')
    if local_clock:
        await _check_managed_layout(native,before,None,receipt,receipt['shots'],True)
    _create(directory/'revision-before.json',before)
    if revision.get('method')=='creative':
        expected={**before,'rows':list(before['rows'])}
        for approved,row in zip(revision['cuts'],before['rows'],strict=True):
            index=approved['cut_index']
            applied=await native.write(f'style-{index:03d}','capability','apply_managed_hdr_creative_grade',{
                **target,'item_id':row['id'],'media_id':row['media_id'],'source_path':row['source_path'],
                'input_color_space':row['input_color_space'],'path':str(directory/f'Creative-{index:03d}.drx'),
                'node_label':row['first_node']})
            expected['rows'][index-1]={**row,'node_count':3}
            observed={key:value for key,value in applied['readback_result'].items() if key!='creative_labels'}
            if _stable_managed_snapshot(observed,local_clock)!=_stable_managed_snapshot(expected,local_clock):
                raise ValueError('HDR creative grade changed another cut or its protected technical attributes')
        if local_clock:
            await _check_managed_layout(native,observed,None,receipt,receipt['shots'],True)
        return target
    index=revision['cut_index']-1
    row=before['rows'][index]
    applied=await native.write('apply-revision','capability','apply_managed_hdr_work_grade',{
        **target,'item_id':row['id'],'media_id':row['media_id'],'source_path':row['source_path'],
        'input_color_space':row['input_color_space'],'path':str(directory/'PeakRevision.drx'),
        'node_label':'S-Log3 peak revision'})
    expected={**before,'rows':list(before['rows'])}
    expected['rows'][index]={**row,'first_node':'S-Log3 peak revision'}
    if _stable_managed_snapshot(applied['readback_result'],local_clock)!=_stable_managed_snapshot(expected,local_clock):
        raise ValueError('HDR peak revision modified another cut or protected technical attribute')
    if local_clock:
        await _check_managed_layout(native,applied['readback_result'],None,receipt,receipt['shots'],True)
    return target


async def _review(workspace,job,receipt,digest,work_path,*,resume,revision=None):
    work=_read(work_path)
    work_sha=_sha(work_path)
    working=work['working']
    local_clock=receipt.get('source_clock_validation')
    frames=_sample_frames(working)
    target=_context(working['identity'])
    mode=revision.get('method',True) if revision else False
    marker=_claim_path(job,mode)
    if resume:
        claim=_read(marker)
        directory=Path(claim['directory'])
        plan=_read(directory/'plan.json')
        token=directory.name.removeprefix('resolve-official-')
        if plan['work_sha256']!=work_sha or plan['working']!=working:
            raise ValueError('Managed HDR PQ resume does not bind the original work')
        before=_read(directory/'parent-before.json')
        settings=_read(directory/'parent-settings-before.json')
        # A resume may observe a known started job or measure an existing
        # completed output. It may never enqueue or start a replacement.
        if not (directory/'start-review.verified.json').is_file():
            raise ValueError('Managed HDR PQ review has no verified start; inspect the existing journal')
        if revision:
            if any(plan['revision'].get(key)!=value for key,value in revision.items()):
                raise ValueError('Managed HDR revised render no longer binds the failed cut')
            if plan.get('verified_creative'):
                target=_context(plan['verified_creative']['working']['identity'])
            else:
                target['timeline_id']=_read(directory/'select-revision.verified.json')['result']['id']
    else:
        parent,before,settings=await read_hdr_parent(workspace)
        if (parent['project_id']!=receipt['project']['id'] or parent['project_name']!=receipt['project']['name']
                or before['identity']!=parent or not parent['timeline_id']):
            raise ValueError('Managed HDR PQ review requires the original owned job to be active')
        token='managed-hdr-review-'+secrets.token_hex(8)
        directory=job.parent/('resolve-official-'+token)
        directory.mkdir(mode=0o700)
        (directory/'media').mkdir(mode=0o700)
        plan={'format':'official-managed-hdr-review-1','plan_sha256':digest,'parent':parent,
              'restore_target':{'target_'+key:parent[key] for key in ('project_id','project_name','timeline_id')},
              'work_sha256':work_sha,'working':working,'frames':frames}
        if revision:
            if mode=='creative':
                from scripts.source_color_registry import _read_regular
                for cut in revision['cuts']:
                    data=_read_regular(Path(cut['path']),128*1024)
                    if hashlib.sha256(data).hexdigest()!=cut['sha256']:
                        raise ValueError('Checked HDR creative template changed')
                    with (directory/f"Creative-{cut['cut_index']:03d}.drx").open('xb') as handle:
                        handle.write(data)
                plan['revision']={**revision,'duplicate_name':'_mcp_OfficialProbe_RCM_Style_'+token}
            else:
                template=directory/'PeakRevision.drx'
                profile,stops=('sony_exposure_revision',-.065) if mode=='exposure' else ('sony_peak_revision',-2.25)
                authored=await offline_drx('author_managed_hdr_candidate',{'profile':profile,'outputPath':str(template)})
                if authored.get('exposure_stops')!=stops or authored.get('native_verified') is not False:
                    raise ValueError('Managed HDR peak recipe codec did not roundtrip')
                plan['revision']={**revision,'template_sha256':_sha(template),
                                  'duplicate_name':'_mcp_OfficialProbe_RCM_Peak_'+token}
        _create(directory/'plan.json',plan)
        _create(directory/'parent-before.json',before)
        _create(directory/'parent-settings-before.json',settings)
        _create(marker,{'directory':str(directory),'work_sha256':work_sha,'plan_sha256':digest})
    terminal_path=directory/'review-terminal.json'
    if not (directory/'restore-parent.verified.json').is_file():
        async with official_capability_backend(workspace,directory,job_id=token,
                plan_sha256=hashlib.sha256(canonical(plan)).hexdigest()) as native:
            if not resume:
                await native.write('load-work','capability','load_managed_hdr_work',{
                    **_context(plan['parent']),**{'target_'+key:working['identity'][key]
                                               for key in ('project_id','project_name','timeline_id')}})
                current=await native('capability','managed_hdr_work_state')
                if _stable_managed_snapshot(current,local_clock)!=_stable_managed_snapshot(working,local_clock):
                    raise ValueError('Managed HDR work changed since grade verification')
                if local_clock:
                    await _check_managed_layout(native,current,None,receipt,receipt['shots'],True)
                if revision:
                    target=await _apply_revision(native,directory,plan,target,receipt)
                queued=await native.write('queue-review','capability','queue_managed_hdr_review',{
                    **target,'output_directory':str(directory/'media'),'output_name':NAME,
                    'range_start':working['start'],'range_end':working['end']})
                job_id=queued['result']['job_id']
                await native.write('start-review','capability','start_managed_hdr_review',{**target,'job_id':job_id})
            else:
                job_id=_read(directory/'start-review.verified.json')['result']['job_id']
            if terminal_path.exists():
                terminal=_read(terminal_path)
            else:
                terminal=await _wait_managed_render(native,{**target,'job_id':job_id})
                _create(terminal_path,terminal)
            await native.write('restore-parent','capability','restore_project',{**target,**plan['restore_target']})
            await _verify_restored_parent(native,plan['parent'],before,settings,receipt)
    restored=_read(directory/'restore-parent.verified.json')
    if (restored.get('status')!='verified' or restored.get('action')!='restore_project'
            or _context(restored['readback_result'])!=_context(plan['parent'])):
        raise ValueError('Managed HDR PQ review lacks the original project restore readback')
    terminal=_read(terminal_path)
    if terminal['status'].get('JobStatus')!='Complete' or terminal['rendering'] is not False:
        raise ValueError('Managed HDR PQ render ended without a completed output')
    await _measure_managed_review(directory,working,frames,digest,work_sha)
    return managed_review_state(job,work_path,digest,revision=mode)


async def _wait_managed_render(native,params):
    for _ in range(900):
        status=await native('capability','render_status',params)
        if status['status'].get('JobStatus') in {'Complete','Failed','Cancelled'} and status['rendering'] is False:
            return status
        await asyncio.sleep(1)
    raise ValueError('Managed HDR PQ render still needs terminal native readback')


async def _verify_restored_parent(native,parent,before,settings,receipt):
    current=await native('capability','snapshot')
    local_clock=receipt.get('source_clock_validation')
    if local_clock:
        if _without_video_integer_projection(current)!=_without_video_integer_projection(before):
            raise ValueError('Managed HDR PQ review did not restore the original project structure')
        clock=await native('capability','managed_hdr_source_clock',_context(parent))
        await verify_live_hdr_source_clock(native,clock,receipt,receipt['shots'])
    if ((not local_clock and current!=before) or await native('capability','hdr_probe_settings')!=settings):
        raise ValueError('Managed HDR PQ review did not restore the original project boundary')


async def _measure_managed_review(directory,working,frames,digest,work_sha):
    movie=directory/'media'/(NAME+'.mov')
    before_movie=movie.stat()
    rate=native_rate(float(working['fps']))
    measured=await asyncio.to_thread(inspect_pq_review,movie,Fraction(rate),working['end']-working['start'],
                                     working['start'],frames)
    after_movie=movie.stat()
    if (before_movie.st_size,before_movie.st_mtime_ns,before_movie.st_ino)!=(
            after_movie.st_size,after_movie.st_mtime_ns,after_movie.st_ino):
        raise ValueError('Managed HDR PQ output changed during measurement')
    exceeded=any(sample['pixels_with_channel_above_1000_nits'] for sample in measured['samples'])
    _create(directory/'result.json',{**measured,'status':REVIEW_MEASURED,'plan_sha256':digest,
        'work_sha256':work_sha,'video_path':str(movie),'video_bytes':after_movie.st_size,
        'video_mtime_ns':after_movie.st_mtime_ns,'mastering_peak_exceeded':exceeded,
        'parent_restored':True,'reference_white_verified_on_live_scene':False,'final_film':False})
