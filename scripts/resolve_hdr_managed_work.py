"""Execute the calibrated technical recipes in a separate Resolve project."""
import asyncio
import copy
import hashlib
import os
from fractions import Fraction
from pathlib import Path
import secrets
from tempfile import mkdtemp

from scripts.openmontage_hdr_technical import hdr_managed_plan_state
from scripts.openmontage_preview import load_job
from scripts.openmontage_source_color import _fingerprint
from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY, capture_source_clock, native_rate
from scripts.resolve_backend import _create, _read, canonical, official_capability_backend, read_hdr_parent
from scripts.resolve_official_actions import MANAGED_HDR_WORK_PREFIX, MANAGED_HDR_WORK_SETTINGS
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_task_backend import _task_lock
from scripts.source_color_receipts import read_object_with_sha
from scripts.source_color_registry import _read_regular

CLAIM='hdr-managed-work-claim.json'
CONTINUATION='hdr-managed-work-continuation.json'
WORK_READY='managed_hdr_applied_pending_pq_review'
NODE_LABELS={
    'sony_sgamut3cine_slog3':'S-Log3 highlight calibration',
    'rec709_scene':'HDR reference white calibration',
}


def _context(identity):
    return {key:identity[key] for key in ('project_id','timeline_id')}


def _layout(snapshot):
    return [{key:row[key] for key in ('source_path','source_start','source_end','start','end')}
            for row in snapshot['rows']]


def _check_layout(snapshot,expected):
    if (_layout(snapshot)!=expected or not expected or snapshot['start']!=expected[0]['start']
            or snapshot['end']!=expected[-1]['end']
            or any(a['end']!=b['start'] for a,b in zip(expected,expected[1:]))):
        raise ValueError('Imported HDR assembly has different source or record bounds')


class _HDRClockNeedsFCPXML(ValueError):
    """A Resolve source-time projection needs exact live timeline evidence."""


def verify_hdr_source_clock(snapshot,receipt,shots,*,live_clock=None):
    """Compare true source-clock observations with the sealed assembly ranges."""
    if not shots or len(snapshot['rows'])!=len(shots):
        raise ValueError('HDR source clock does not cover the assembled cut list')
    tolerance=Fraction(1,100_000)  # Floating Resolve seconds versus rational source frames.
    records=[]
    needs_xml=False
    for index,(row,item,qc,shot) in enumerate(zip(snapshot['rows'],receipt['timeline_items'],
                                               receipt['frame_qc'],shots,strict=True),1):
        evidence=qc['source_clock']
        rate=native_rate(row['source_fps'])
        start,end=Fraction(evidence['source_start']),Fraction(evidence['source_end'])
        observed_start=Fraction(str(row['left_offset']))
        observed_length=(Fraction(str(row['source_end_time']))-Fraction(str(row['source_start_time'])))*rate
        if (row['source_path']!=shot['source_path'] or (row['start'],row['end'])!=(item['start'],item['end'])
                or Fraction(evidence['source_rate'])!=rate or start>=end
                or abs(observed_start-start)>tolerance):
            raise ValueError(f'HDR cut {index} differs from the verified source or record interval')
        end_error=observed_start+observed_length-end
        if abs(end_error)>tolerance:
            # Resolve 21.1 reports the next half-source-frame on some odd
            # 59.94 record boundaries. Require both integer endpoints and
            # live FCPXML to agree before accepting this getter convention.
            record_length=row['end']-row['start']
            half_source_phase=(
                rate==Fraction(30000,1001) and evidence.get('timeline_rate')=='60000/1001'
                and row['start']%2==row['end']%2==1 and record_length>0
                and (end-start)*2==record_length
                and type(row.get('source_start')) is int and row['source_start']==start
                and type(row.get('source_end')) is int and row['source_end']==end
                and abs(end_error-Fraction(1,2))<=tolerance)
            if not half_source_phase:
                raise ValueError(f'HDR cut {index} differs from the verified source or record interval')
            needs_xml=True
        records.append({'cut_index':index,'record_start':row['start'],'record_end':row['end'],
                        'source_start':str(start),'source_end':str(end),'source_rate':str(rate)})
    if ((snapshot['start'],snapshot['end'])!=(records[0]['record_start'],records[-1]['record_end'])
            or any(a['record_end']!=b['record_start'] for a,b in zip(records,records[1:]))):
        raise ValueError('HDR source clock record coverage differs from the assembled timeline')
    if needs_xml:
        if live_clock is None:
            raise _HDRClockNeedsFCPXML('HDR source interval requires a current exact FCPXML export')
        fields=('source_start','source_end','source_rate','timeline_rate')
        if ([tuple(row['source_clock'][key] for key in fields) for row in live_clock]
                !=[tuple(qc['source_clock'][key] for key in fields) for qc in receipt['frame_qc']]):
            raise ValueError('Live HDR FCPXML differs from the verified source intervals')
    return records


async def verify_live_hdr_source_clock(native,measured,receipt,shots):
    try:
        return verify_hdr_source_clock(measured,receipt,shots)
    except _HDRClockNeedsFCPXML:
        pass
    binding=receipt.get('source_clock_validation',{})
    xml=Path(binding.get('xml_path',''))
    job=Path(receipt['project_export']).parent
    if (binding.get('policy')!=SOURCE_CLOCK_POLICY or xml.parent.parent!=job
            or xml.resolve(strict=True)!=xml
            or hashlib.sha256(_read_regular(xml,8*1024*1024)).hexdigest()!=binding.get('xml_sha256')):
        raise ValueError('HDR source clock lacks its sealed assembly FCPXML')
    context=_context(measured['identity'])
    snapshot_params={'full':True,'inspection':True}
    _,snapshot_script,snapshot_sha=compile_production_action('production','snapshot',snapshot_params,context)
    before=await native.client._fixed_script(snapshot_script)
    state=copy.deepcopy(before['value'])
    structure=state['structure']
    items=sorted(structure['tracks']['video']['tracks'][0]['items'],key=lambda row:row['start'])
    fields=('timeline_item_id','file_path','start','end','source_start','native_source_end')
    clock_fields=('id','source_path','start','end','source_start','source_end')
    if (before['context']!=context or state['rendering'] is not False
            or [tuple(row[key] for key in fields) for row in items]
            !=[tuple(row[key] for key in clock_fields) for row in measured['rows']]):
        raise ValueError('HDR timeline changed before its FCPXML export')
    for track in structure['tracks']['audio']['tracks']:
        for row in track['items']:
            row['file_exists']=Path(row['file_path']).is_file()
    inventory={row['file_path']:row for row in state['inventory']['clips']}
    ranges=[{'timeline_item_id':row['timeline_item_id'],'source_start':row['source_start'],
             'source_end':row['native_source_end'],'right_offset':row['right_offset']} for row in items]
    directory=Path(mkdtemp(prefix='hdr-live-source-clock-',dir=job))
    export_template=None

    async def clock_call(tool,action,params):
        nonlocal export_template
        if (tool,action)==('timeline','export'):
            path=Path(params['path'])
            if (path.parent!=directory or os.path.lexists(path) or export_template is not None
                    or not path.name.startswith('native-source-clock-') or path.suffix!='.fcpxml'):
                raise ValueError('HDR live clock export destination does not bind its evidence directory')
            _,script,export_template=compile_production_action(tool,action,params,context,preflight=before['value'])
            _create(directory/'export-intent.json',{'context':context,'params':params,
                'assembly_fcpxml_sha256':binding['xml_sha256'],'template_sha256':export_template})
        elif (tool,action) in {('timeline_item','get_unique_id'),('timeline_item','get_source_start_time'),
                               ('timeline_item','get_source_end_time')} and params.get('track_type')=='audio':
            _,script,_=compile_production_action(tool,action,params,context)
        else:
            raise ValueError('Unsupported action in the HDR clock proof')
        response=await native.client._fixed_script(script)
        if response['context']!=context:
            raise ValueError('HDR context changed while exporting its source clock')
        return response['value']

    live_clock,artifact=await capture_source_clock(clock_call,directory,shots,inventory,structure,
        state['inspection']['timeline_frame_rate'],ranges)
    if await native.client._fixed_script(snapshot_script)!=before:
        raise ValueError('HDR timeline changed during its FCPXML clock proof')
    records=verify_hdr_source_clock(measured,receipt,shots,live_clock=live_clock)
    _create(directory/'proof.json',{'context':context,'snapshot_template_sha256':snapshot_sha,
        'export_template_sha256':export_template,'source_clock':artifact,'ranges':records})
    return records


def _structure(snapshot):
    return [{key:value for key,value in row.items() if key not in {'node_count','first_node','input_color_space'}}
            for row in snapshot['rows']]


async def _check_managed_layout(native,snapshot,expected,receipt,shots,strict_clock):
    if not strict_clock:
        _check_layout(snapshot,expected)
        return
    measured=await native('capability','managed_hdr_source_clock',_context(snapshot['identity']))
    keys=('id','source_path','start','end')
    if (measured['identity']!=snapshot['identity']
            or [[row[key] for key in keys] for row in measured['rows']]
               !=[[row[key] for key in keys] for row in snapshot['rows']]):
        raise ValueError('HDR timeline changed while reading its exact source clock')
    await verify_live_hdr_source_clock(native,measured,receipt,shots)


def _without_video_integer_projection(snapshot):
    return {**snapshot,'items':[
        {key:value for key,value in row.items() if key not in {'source_start','source_end'}}
        if row['kind']=='video' else row for row in snapshot['items']]}


def _closed_native_operation(directory,name):
    proof=_read(directory/(name+'.verified.json'))
    dispatch=_read(directory/(name+'.dispatched.json'))
    pin=_read(directory/'backend-binding.json')
    if (proof['status']!='verified' or proof['operation_id']!=name
            or any(proof.get(k)!=v for k,v in pin.items())
            or any(proof.get(k)!=v for k,v in dispatch.items() if k!='dispatched_at')):
        raise ValueError('Managed HDR native evidence is incomplete')
    return proof


def _verified_clock_recovery(job,origin,digest):
    if ({p.name for p in origin.glob('*.dispatched.json')}
            !={'import-project.dispatched.json','restore-parent.dispatched.json'}
            or {p.name for p in origin.glob('*.prepared.json')}
            !={'import-project.prepared.json','restore-parent.prepared.json'}
            or any(origin.glob('*.unknown.json'))):
        return None
    before=_read(origin/'plan.json')
    imported=_closed_native_operation(origin,'import-project')['result']
    restored=_closed_native_operation(origin,'restore-parent')['readback_result']
    pin=_read(origin/'backend-binding.json')
    if (before['plan_sha256']!=digest or before['parent']!=restored
            or pin['plan_sha256']!=hashlib.sha256(canonical(before)).hexdigest()
            or not imported['project_name'].startswith(MANAGED_HDR_WORK_PREFIX)):
        raise ValueError('Managed HDR import-only recovery lost its original binding')
    matches=[]
    for probe in job.parent.glob('resolve-official-managed-hdr-source-clock-*'):
        result=probe/'result.json'
        if not result.is_file():
            continue
        probe_plan=_read(probe/'plan.json')
        if probe_plan.get('origin')!=str(origin) or probe_plan.get('assembly_sha256')!=digest:
            continue
        value,sha=read_object_with_sha(result)
        if (probe.resolve(strict=True)!=probe or any(probe.glob('*.unknown.json'))
                or value['status']!='hdr_source_clock_matches_assembly' or value['plan_sha256']!=digest
                or value['parent_restored'] is not True or value['grade_applied'] is not False
                or _read(probe/'backend-binding.json')['plan_sha256']!=hashlib.sha256(canonical(probe_plan)).hexdigest()
                or _closed_native_operation(probe,'load-existing-copy')['readback_result']!=imported
                or _closed_native_operation(probe,'restore-parent')['readback_result']!=restored):
            raise ValueError('Managed HDR recovery source clock proof changed')
        snapshots=('source-clock-before.json','imported-clock.json','source-clock-restored.json')
        if set(value['clock_receipts'])!=set(snapshots):
            raise ValueError('Managed HDR recovery source clock proof lost its snapshots')
        for name in snapshots:
            _,actual=read_object_with_sha(probe/name)
            if actual!=value['clock_receipts'][name]:
                raise ValueError('Managed HDR recovery snapshot changed after verification')
        matches.append({'origin':str(origin),'identity':imported,'clock_receipt':str(result),'clock_sha256':sha,
                        'assembly_fcpxml_sha256':value['assembly_fcpxml_sha256']})
    if len(matches)>1:
        raise ValueError('More than one source clock proof claims this HDR continuation')
    return matches[0] if matches else None


def hdr_managed_work_state(job,managed_path,digest):
    path=job/CLAIM
    if not path.exists() and not path.is_symlink():
        return {'hdr_managed_work_can_apply':True}
    claim=_read(path)
    journal=Path(claim['directory'])
    if (journal.parent!=job.parent or journal.resolve(strict=True)!=journal
            or not journal.name.startswith('resolve-official-managed-hdr-work-')
            or claim['plan_sha256']!=digest
            or claim['managed_sha256']!=read_object_with_sha(managed_path)[1]):
        raise ValueError('Managed HDR work claim differs from this job')
    origin=journal
    continuation=job/CONTINUATION
    recovery=None
    if continuation.exists() or continuation.is_symlink():
        recovery=_verified_clock_recovery(job,origin,digest)
        marker=_read(continuation)
        journal=Path(marker['directory'])
        if (recovery is None or marker['recovery']!=recovery or journal.parent!=job.parent
                or journal.resolve(strict=True)!=journal
                or not journal.name.startswith('resolve-official-managed-hdr-work-')
                or marker['plan_sha256']!=digest or marker['managed_sha256']!=claim['managed_sha256']):
            raise ValueError('Managed HDR continuation claim changed')
        path=continuation
    result=journal/'result.json'
    if not result.exists():
        if path.name==CLAIM and _verified_clock_recovery(job,origin,digest):
            return {'hdr_managed_work_can_apply':True,'hdr_managed_work_status':'managed_hdr_continue_import',
                    'hdr_managed_work_receipt_path':str(path)}
        return {'hdr_managed_work_status':'managed_hdr_write_requires_inspection',
                'hdr_managed_work_receipt_path':str(path)}
    value=_read(result)
    if (value['status']!=WORK_READY or value['plan_sha256']!=digest
            or value['managed_sha256']!=claim['managed_sha256']
            or value['parent_restored'] is not True or any(journal.glob('*.unknown.json'))):
        raise ValueError('Managed HDR result failed its closed native boundary')
    plan=_read(journal/'plan.json')
    pin=_read(journal/'backend-binding.json')
    operations=['load-existing-copy' if recovery else 'import-project','configure-hdr','duplicate','select-copy',
                *(f"apply-{row['cut_index']:03d}" for row in plan['cuts']),'restore-parent']
    if (plan['format']!='official-managed-hdr-work-1' or plan['plan_sha256']!=digest
            or plan['managed_sha256']!=claim['managed_sha256'] or plan.get('recovery')!=recovery
            or hashlib.sha256(canonical(plan)).hexdigest()!=pin['plan_sha256']):
        raise ValueError('Managed HDR work plan changed after dispatch')
    closed={}
    for operation in operations:
        closed[operation]=_closed_native_operation(journal,operation)
    if (closed[operations[-2]]['readback_result']!=value['working']
            or _context(closed['restore-parent']['readback_result'])!=_context(plan['parent'])):
        raise ValueError('Managed HDR receipt differs from native final or restore readback')
    return {'hdr_managed_work_status':value['status'],'hdr_managed_work_receipt_path':str(result)}


def hdr_managed_stage(job,plan,receipt,digest):
    state=hdr_managed_plan_state(job,plan,receipt,digest)
    if state.get('hdr_managed_status')=='managed_hdr_plan_prepared':
        state.update(hdr_managed_work_state(job,Path(state['hdr_managed_receipt_path']),digest))
        if state.get('hdr_managed_work_status')==WORK_READY:
            from scripts.resolve_hdr_managed_review import managed_peak_revision_state, managed_review_state
            work=Path(state['hdr_managed_work_receipt_path'])
            review=managed_review_state(job,work,digest)
            state.update(review)
            state.update(managed_peak_revision_state(job,work,digest,review))
            if state.get('hdr_managed_review_status')=='managed_hdr_pq_review_measured' and state.get('hdr_managed_review_peak_exceeded') is False:
                from scripts.resolve_hdr_managed_creative import hdr_creative_stage, hdr_dolby_stage
                state.update(hdr_creative_stage(job,plan,receipt,digest))
                state.update(hdr_dolby_stage(job,state,digest))
    return state


async def apply_hdr_managed_work(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        return await _apply(workspace,job,plan,receipt,digest)


async def _apply(workspace,job,plan,receipt,digest):
    state=hdr_managed_plan_state(job,plan,receipt,digest)
    if state.get('hdr_managed_status')!='managed_hdr_plan_prepared' or state.get('hdr_managed_unverified_cuts')!=[]:
        raise ValueError('Managed HDR needs verified recipes for all cuts before writing')
    path=Path(state['hdr_managed_receipt_path'])
    recovery=None
    if (job/CLAIM).exists() or (job/CLAIM).is_symlink():
        previous=hdr_managed_work_state(job,path,digest)
        if previous.get('hdr_managed_work_status')!='managed_hdr_continue_import':
            return previous
        origin=Path(_read(job/CLAIM)['directory'])
        recovery=_verified_clock_recovery(job,origin,digest)
    managed,sha=read_object_with_sha(path)
    local_clock=receipt.get('source_clock_validation')
    if local_clock:
        xml=Path(local_clock['xml_path'])
        if (not xml.is_relative_to(job) or xml.resolve(strict=True)!=xml
                or hashlib.sha256(_read_regular(xml,8*1024*1024)).hexdigest()!=local_clock['xml_sha256']):
            raise ValueError('Managed HDR exact assembly source clock changed before import')
    if recovery and (not local_clock or recovery['assembly_fcpxml_sha256']!=local_clock['xml_sha256']):
        raise ValueError('Managed HDR continuation requires its verified source clock')
    expected=[]
    checked={}
    for cut,timeline,native in zip(managed['cuts'],receipt['timeline_items'],receipt['native_source_ranges'],strict=True):
        source=cut['source_path']
        if source not in checked:
            checked[source]=await asyncio.to_thread(_fingerprint,Path(source))
        if checked[source][0]!=cut['source_fingerprint']:
            raise ValueError('Managed HDR source bytes changed before import')
        expected.append({'source_path':source,'start':timeline['start'],'end':timeline['end'],
            'source_start':native['source_start'],'source_end':native['source_end']})
    export=Path(receipt['project_export'])
    if export.parent!=job or export.suffix!='.drp' or export.resolve(strict=True)!=export:
        raise ValueError('Managed HDR needs the exact saved assembly export')
    backup=_read_regular(export,32*1024*1024)
    parent,before,parent_settings=await read_hdr_parent(workspace)
    if (parent['project_id']!=receipt['project']['id'] or parent['project_name']!=receipt['project']['name']
            or not parent['timeline_id'] or before['identity']!=parent):
        raise ValueError('Managed HDR requires the owned source job to be active')
    if recovery:
        saved=_read(Path(recovery['origin'])/'plan.json')['parent']
        if parent!=saved:
            raise ValueError('Managed HDR continuation requires the recorded parent timeline')
    token='managed-hdr-work-'+secrets.token_hex(8)
    directory=job.parent/('resolve-official-'+token)
    directory.mkdir(mode=0o700)
    archive=directory/'assembly-export.drp'
    if not recovery:
        with archive.open('xb') as file:
            file.write(backup)
    templates={}
    for profile,template in managed['templates'].items():
        data=_read_regular(Path(template['path']),128*1024)
        if hashlib.sha256(data).hexdigest()!=template['sha256']:
            raise ValueError('Managed HDR grade bytes changed')
        target=directory/(profile+'.drx')
        with target.open('xb') as file:
            file.write(data)
        templates[profile]={'path':str(target),'sha256':template['sha256'],'node_label':NODE_LABELS[profile]}
    cuts=[{**row,**templates[row['recipe']]} for row in managed['cuts']]
    project_name=MANAGED_HDR_WORK_PREFIX+token
    plan_native={'format':'official-managed-hdr-work-1','parent':parent,'timeline_name':receipt['working_timeline']['name'],
        'restore_target':{'target_project_id':parent['project_id'],'target_project_name':parent['project_name'],
                          'target_timeline_id':parent['timeline_id']},
        'duplicate_name':'_mcp_OfficialProbe_RCM_Technical_'+token,'backup_sha256':hashlib.sha256(backup).hexdigest(),
        'plan_sha256':digest,'managed_sha256':sha,'cuts':cuts}
    if recovery:
        plan_native['recovery']=recovery
    _create(directory/'plan.json',plan_native)
    _create(directory/'parent-before.json',before)
    _create(directory/'parent-settings-before.json',parent_settings)
    claim={'directory':str(directory),'plan_sha256':digest,'managed_sha256':sha}
    output=None
    async with official_capability_backend(workspace,directory,job_id=token,
            plan_sha256=hashlib.sha256(canonical(plan_native)).hexdigest()) as native:
        current=await native('capability','snapshot')
        if local_clock:
            same_structure=_without_video_integer_projection(current)==_without_video_integer_projection(before)
            clock=await native('capability','managed_hdr_source_clock',_context(parent))
            await verify_live_hdr_source_clock(native,clock,receipt,plan['shots'])
        else:
            same_structure=current==before
        if await native('connection','identity')!=parent or not same_structure:
            raise ValueError('Original project changed before managed HDR import')
        if recovery:
            _create(job/CONTINUATION,{**claim,'recovery':recovery})
        else:
            _create(job/CLAIM,claim)
        if recovery:
            imported=await native.write('load-existing-copy','capability','load_managed_hdr_work',{
                **_context(parent),**{'target_'+key:recovery['identity'][key]
                                     for key in ('project_id','project_name','timeline_id')}})
        else:
            imported=await native.write('import-project','capability','import_managed_hdr_work',{
                **_context(parent),'name':project_name,'backup_path':str(archive),'timeline_name':plan_native['timeline_name']})
        target=_context(imported['result'])
        try:
            imported_state=await native('capability','managed_hdr_work_state')
            if recovery and imported_state['identity']!=recovery['identity']:
                raise ValueError('Managed HDR continuation opened a different imported project')
            await _check_managed_layout(native,imported_state,expected,receipt,plan['shots'],local_clock)
            configured=await native.write('configure-hdr','capability','configure_managed_hdr_work',target)
            await _check_managed_layout(native,configured['readback_result'],expected,receipt,plan['shots'],local_clock)
            dup=await native.write('duplicate','capability','duplicate',{**target,'name':plan_native['duplicate_name']})
            target['timeline_id']=dup['result']['current_timeline_id']
            await native.write('select-copy','capability','select',{**target,'target_id':dup['result']['id']})
            target['timeline_id']=dup['result']['id']
            working=await native('capability','managed_hdr_work_state')
            await _check_managed_layout(native,working,expected,receipt,plan['shots'],local_clock)
            if working['settings']!=MANAGED_HDR_WORK_SETTINGS:
                raise ValueError('Managed HDR work copy lost its calibrated settings')
            _create(directory/'working-before.json',working)
            for cut,row in zip(cuts,working['rows'],strict=True):
                applied=await native.write(f"apply-{cut['cut_index']:03d}",'capability','apply_managed_hdr_work_grade',{
                    **target,'item_id':row['id'],'media_id':row['media_id'],'source_path':cut['source_path'],
                    'input_color_space':cut['input_color_space'],'path':cut['path'],'node_label':cut['node_label']})
                if _structure(applied['readback_result'])!=_structure(working):
                    raise ValueError('Managed HDR native grade changed protected cut geometry or bounds')
            output=await native('capability','managed_hdr_work_state')
            await _check_managed_layout(native,output,expected,receipt,plan['shots'],local_clock)
            if any((row['input_color_space'],row['first_node'],row['node_count']) !=
                   (cut['input_color_space'],cut['node_label'],1) for row,cut in zip(output['rows'],cuts,strict=True)):
                raise ValueError('Managed HDR final cut readback did not retain every mapped recipe')
        finally:
            if not any(directory.glob('*.unknown.json')):
                current=await native('connection','identity')
                await native.write('restore-parent','capability','restore_project',{
                    **_context(current),**plan_native['restore_target']})
        live_parent=await native('capability','snapshot')
        if local_clock:
            if _without_video_integer_projection(live_parent)!=_without_video_integer_projection(before):
                raise ValueError('Original Resolve project failed structural restoration verification')
            measured=await native('capability','managed_hdr_source_clock',_context(parent))
            await verify_live_hdr_source_clock(native,measured,receipt,plan['shots'])
        if ((not local_clock and live_parent!=before) or await native('capability','hdr_probe_settings')!=parent_settings):
            raise ValueError('Original Resolve project failed restoration verification')
    for source,probe in checked.items():
        if await asyncio.to_thread(_fingerprint,Path(source))!=probe:
            raise ValueError('Managed HDR source bytes changed across isolated execution')
    _create(directory/'result.json',{'status':WORK_READY,'plan_sha256':digest,'managed_sha256':sha,
        'working':output,'parent_restored':True,'rendered_pixels_verified':False,'final_film':False})
    return hdr_managed_work_state(job,path,digest)
