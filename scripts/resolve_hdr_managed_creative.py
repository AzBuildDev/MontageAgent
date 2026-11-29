"""Bind a verified film-type look to the checked HDR technical timeline."""
import asyncio
import copy
import hashlib
import os
import secrets
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from scripts.openmontage_creative_finishing import _graph, style_nodes
from scripts.openmontage_hdr_technical import hdr_managed_plan_state
from scripts.openmontage_preview import load_job
from scripts.openmontage_resolve import plan_sha256
from scripts.openmontage_source_clock import native_rate
from scripts.openmontage_source_color import _run_json
from scripts.resolve_backend import (_create, _read, canonical, official_capability_backend,
    read_hdr_parent, rec2020_master_xml, verify_dolby_xml)
from scripts.resolve_hdr_managed_review import (CREATIVE_CLAIM, CREATIVE_RENDER_RECOVERY, NAME, REVIEW_MEASURED,
    _render_and_scan, _sample_frames, _video_packets,
    _stable_managed_snapshot, managed_peak_revision_state, managed_review_state)
from scripts.resolve_hdr_managed_work import (WORK_READY, _check_managed_layout, _closed_native_operation, _context,
    _without_video_integer_projection, hdr_managed_work_state, verify_live_hdr_source_clock)
from scripts.resolve_offline_drx import offline_drx
from scripts.resolve_production_backend import _sha
from scripts.resolve_task_backend import _task_lock
from scripts.production_model import job_binding, model_id, picture_plan_binding, picture_plan_setting, plan_binding
from scripts.source_color_receipts import publish_json, read_object_with_sha

POINTER='hdr-managed-creative-checked-current.json'
FAILED_CLAIM='hdr-managed-creative-review-claim.json'
DOLBY_CLAIM='hdr-managed-creative-dolby-claim.json'
MASTER_STATUS='hdr_master_pending_playback'
FLASH_STYLE='hdr-flash-style.json'
FLASH_PICTURE='hdr-flash-picture.json'
MATCH_KEYS=('source_path','source_sha256','source_in_seconds','source_out_seconds','record_in_seconds','record_out_seconds')


def _shot_binding(plan):
    return [[shot[key] for key in MATCH_KEYS] for shot in plan['shots']]


def _style_binding(card):
    return {key:value for key,value in card.items() if key!='hdr_constraints'}


def _hdr_style_card(intent, decision):
    if 'style_card' in intent:
        return intent['style_card']
    style_nodes(decision)
    palette={
        'preserve':'保留原有冷暖关系', 'cool_subtle':'轻微冷调',
        'cool_moderate':'柔和冷调', 'warm_subtle':'轻微暖调',
    }[decision['palette']]
    return {
        'reference_source':intent['creative_direction'],
        'palette':palette,
        'white_balance':'保留技术还原后的白平衡',
        'contrast_density':{'soft':'柔和密度','neutral':'接近技术基线','firm':'略增密度'}[decision['density']],
        'black_point':{'hold':'保持黑位','slightly_lift':'轻微抬黑，保留暗部层次'}[decision['black_point']],
        'highlight_behavior':'保留 PQ 高光层次，风格化后逐帧检查峰值',
        'saturation':{'muted':'降低饱和度','slightly_muted':'轻微降低饱和度',
                      'preserve':'保留饱和度','slightly_richer':'轻微提高饱和度'}[decision['saturation']],
        'skin_handling':'保持自然肤色，如有可辨识肤色则在风格复核时检查',
        'texture':'保留原有纹理，不增加颗粒或锐化',
        'hdr_constraints':'保留 PQ 输出，禁用 SDR LUT，按 1,000 尼特上限复核。',
    }


def _find_compatible_style(job,plan):
    intent=plan['finishing_intent']
    if 'style_card' not in intent:
        raise ValueError('HDR finishing without a saved style card requires current Flash frame evidence')
    matching=[]
    for prepared in sorted(job.parent.glob('openmontage-app-*/creative-finishing/preparation.json')):
        try:
            value,sha=read_object_with_sha(prepared)
            if (value.get('status')!='creative_prepared'
                    or _style_binding(value.get('style_card',{}))!=_style_binding(intent['style_card'])):
                continue
            parent=job.parent/value['job_id']
            old,_=read_object_with_sha(parent/'assembly-plan.json')
            if (parent.parent!=job.parent or old.get('plan_sha256')!=value['plan_sha256']
                    or plan_sha256(old)!=value['plan_sha256']
                    or old['finishing_intent']['film_type']!=intent['film_type']
                    or plan_binding(old)!=plan_binding(plan)
                    or picture_plan_setting(old)!=picture_plan_setting(plan)
                    or _shot_binding(old)!=_shot_binding(plan)):
                continue
            operation,operation_sha=read_object_with_sha(prepared.parent/'operation.json')
            review,review_sha=read_object_with_sha(prepared.parent/'picture-review.json')
            if (operation['preparation_sha256']!=sha or operation['plan_sha256']!=value['plan_sha256']
                    or review['execution_sha256']!=operation_sha or review['plan_sha256']!=value['plan_sha256']
                    or review['status']!='creative_picture_checked' or review['model_id']!=model_id(picture_plan_binding(plan))
                    or not review['observations'] or not all(row['acceptable'] is True for row in review['observations'])):
                continue
            style_nodes(value['decision'])
            matching.append({'source_preparation_path':str(prepared),'source_preparation_sha256':sha,
                             'source_review_sha256':review_sha,'decision':value['decision']})
        except (OSError,ValueError,TypeError,KeyError):
            continue
    if not matching:
        raise ValueError('No checked Flash style recommendation matches these HDR cuts and style card')
    enums={tuple(row['decision'][key] for key in ('palette','density','saturation','black_point')) for row in matching}
    if len(enums)!=1:
        raise ValueError('More than one checked Flash look matches these cuts')
    return matching[0]


def _hdr_nodes(decision):
    style_nodes(decision)
    shift={'preserve':0.,'cool_subtle':.0015,'cool_moderate':.0025,'warm_subtle':-.0015}[decision['palette']]
    saturation={'muted':46,'slightly_muted':48,'preserve':50,'slightly_richer':52}[decision['saturation']]
    lift={'hold':0.,'slightly_lift':.001}[decision['black_point']]
    exposure={'soft':-.10,'neutral':-.04,'firm':.02}[decision['density']]
    return [
        {'label':'HDR Creative Palette','params':{'space':'drx','saturation':saturation,
                                                'offset':{'r':-shift,'g':0.,'b':shift},'lift':{'master':lift}}},
        {'label':'HDR Creative Density','params':{'space':'drx','hdrGlobal':{'exposure':exposure}}},
    ]


def _verify_hdr_style_parameters(grade,nodes):
    palette,density=grade[1:]
    params=palette['params']
    need=nodes[0]['params']
    saturation=params['saturation']
    # The codec reports the panel default of 50 when a neutral saturation block is omitted.
    if saturation==50:
        saturation=1.
    if (abs(saturation-need['saturation']/50)>1e-5
            or abs(params.get('lift',{}).get('master',0.)-need['lift']['master'])>1e-5
            or any(abs(params.get('offset',{}).get(key,0.)-target)>1e-5
                   for key,target in need['offset'].items())):
        raise ValueError('HDR creative palette parameters differ from the requested native units')
    zones=density['params'].get('hdrZones') or []
    if (len(zones)!=1 or zones[0]['name']!='Global'
            or abs(zones[0]['exposure']-nodes[1]['params']['hdrGlobal']['exposure'])>1e-5
            or zones[0]['saturation']!=1.):
        raise ValueError('HDR creative exposure parameters did not roundtrip')


def verify_hdr_creative_roundtrip(authored,exported,nodes):
    """Allow Resolve to sort independent HDR palette controls on export."""
    if len(authored['nodes'])!=3 or len(exported['nodes'])!=3:
        return False
    if [row['label'] for row in authored['nodes']]!=[row['label'] for row in exported['nodes']]:
        return False
    desired=copy.deepcopy(_graph(authored))
    actual=copy.deepcopy(_graph(exported))
    for content,_ in (desired,actual):
        palette=content[1].get('correctors')
        if not palette or palette[0]['type']!=1 or palette[0]['enabled'] is not True:
            return False
        parameters=palette[0]['parameters']
        ids=[row['id'] for row in parameters]
        if len(set(ids))!=len(ids) or not set(ids)<={100663301,100663323,100663421,100663422,100663423}:
            return False
        palette[0]['parameters']=sorted(parameters,key=lambda row:row['id'])
    if desired!=actual:
        return False
    _verify_hdr_style_parameters(actual[0],nodes)
    return True


def _technical_input(job,plan,receipt,digest):
    state=hdr_managed_plan_state(job,plan,receipt,digest)
    ready=hdr_managed_work_state(job,Path(state['hdr_managed_receipt_path']),digest)
    if ready.get('hdr_managed_work_status')!=WORK_READY:
        raise ValueError('HDR creative finishing requires the verified technical project')
    path=Path(ready['hdr_managed_work_receipt_path'])
    baseline=managed_review_state(job,path,digest)
    measured={**baseline,**managed_peak_revision_state(job,path,digest,baseline)}
    if measured['hdr_managed_review_status']!=REVIEW_MEASURED or measured['hdr_managed_review_peak_exceeded']:
        raise ValueError('HDR creative finishing requires a full-frame technical peak pass')
    scan=Path(measured['hdr_managed_review_receipt_path'])
    work,_=read_object_with_sha(path)
    original,_=read_object_with_sha(path.parent/'plan.json')
    recipes=[{'path':row['path'],'sha256':row['sha256'],'profile':row['recipe']} for row in original['cuts']]
    if baseline['hdr_managed_review_peak_exceeded']:
        journal=scan.parent
        native,_=read_object_with_sha(journal/'apply-revision.verified.json')
        review,_=read_object_with_sha(journal/'plan.json')
        if native['status']!='verified' or native['action']!='apply_managed_hdr_work_grade' or review['work_sha256']!=_sha(path):
            raise ValueError('HDR creative source lacks the exact native revision checkpoint')
        working=native['readback_result']
        recipes[review['revision']['cut_index']-1]={'path':str(journal/'PeakRevision.drx'),
            'sha256':review['revision']['template_sha256'],
            'profile':'sony_exposure_revision' if review['revision'].get('method')=='exposure' else 'sony_peak_revision'}
    else:
        working=work['working']
    return {'working':working,'technical_scan_path':str(scan),'technical_scan_sha256':_sha(scan),
            'base_recipes':recipes}


def _creative_recovery(job,crash_receipt,synthetic_receipt,digest):
    old,_=read_object_with_sha(job/FAILED_CLAIM)
    origin=Path(old['directory'])
    if (origin.parent!=job.parent or origin.resolve(strict=True)!=origin or old['plan_sha256']!=digest
            or {path.name for path in origin.glob('*.unknown.json')}!={'style-001.unknown.json'}):
        raise ValueError('HDR creative recovery requires the untouched first-write crash record')
    parent_plan,_=read_object_with_sha(origin/'plan.json')
    crash=Path(crash_receipt)
    synthetic=Path(synthetic_receipt)
    if (crash.parent.parent!=job.parent or synthetic.parent.parent!=job.parent
            or not crash.parent.name.startswith('resolve-official-managed-hdr-crash-recovery-')
            or not synthetic.parent.name.startswith('resolve-official-probe-hdr-')):
        raise ValueError('HDR creative recovery evidence left the isolated work directory')
    recovery,recovery_sha=read_object_with_sha(crash)
    recovery_plan,_=read_object_with_sha(crash.parent/'plan.json')
    proof,proof_sha=read_object_with_sha(synthetic)
    grade=synthetic.parent/'calibration-cst.drx'
    if (recovery['status']!='original_timeline_restored' or recovery['source_edit_replayed'] is not False
            or recovery['identity']!=parent_plan['parent'] or recovery_plan['origin_path']!=str(origin)
            or recovery_plan['origin_sha256']!=_sha(origin/'plan.json')
            or proof['status']!='creative_synthetic_pq_verified' or proof['parent']!=recovery['identity']
            or proof['peak_channel_nits']>1000 or proof['recipe_sha256']!=_sha(grade)):
        raise ValueError('HDR creative recovery requires independently restored context and a checked replacement template')
    return {'crash_receipt':str(crash),'crash_sha256':recovery_sha,'synthetic_receipt':str(synthetic),
            'synthetic_sha256':proof_sha,'synthetic_template':str(grade)}


def _style_recommendation(job,plan,source,digest):
    saved=job/FLASH_STYLE
    if not os.path.lexists(saved):
        return _find_compatible_style(job,plan)
    from scripts.resolve_hdr_flash import PROXY_VERSION, _shots
    value,sha=read_object_with_sha(saved)
    technical=_read(Path(source['technical_scan_path']).parent/'result.json')
    if (value['status']!='hdr_flash_style_checked' or value['plan_sha256']!=digest
            or value['proxy']!=PROXY_VERSION or value['video_sha256']!=[technical['output_sha256']]
            or value['model']!=model_id(picture_plan_binding(plan))
            or [{key: row[key] for key in ('cut_index','record_frame')} for row in value['observations']]
               !=_shots(source['working']['rows'])
            or not all(row['orientation_and_framing_ok'] is True for row in value['observations'])):
        raise ValueError('HDR Flash style does not match the current technical frame observations')
    return {'style_receipt_path':str(saved),'style_receipt_sha256':sha,
            'film_type':value['film_type'],'decision':value['decision']}


async def prepare_hdr_creative(workspace,plan_path,digest,*,crash_receipt=None,synthetic_receipt=None,
                               cloud_images_approved=False):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        source=_technical_input(job,plan,receipt,digest)
        pointer=job/POINTER
        if pointer.exists() or pointer.is_symlink():
            return _prepared(job,source,_style_recommendation(job,plan,source,digest),digest)[0]
        recovered=None
        if (job/FAILED_CLAIM).exists() or (job/FAILED_CLAIM).is_symlink():
            if not crash_receipt or not synthetic_receipt:
                raise ValueError('HDR creative preparation requires the saved crash and corrected template evidence')
            recovered=_creative_recovery(job,crash_receipt,synthetic_receipt,digest)
        if recovered is None and not os.path.lexists(job/FLASH_STYLE):
            from scripts.resolve_hdr_flash import suggest_hdr_style
            technical=_read(Path(source['technical_scan_path']).parent/'result.json')
            style=await asyncio.to_thread(suggest_hdr_style,workspace,job/'hdr-flash-technical-batches',
                digest,source['working'],technical,plan['finishing_intent'],approved=cloud_images_approved,provider=picture_plan_binding(plan))
            publish_json(job/FLASH_STYLE,style)
        recommendation=_style_recommendation(job,plan,source,digest)
        card=_hdr_style_card(plan['finishing_intent'],recommendation['decision'])
        folder=Path(tempfile.mkdtemp(prefix='hdr-managed-style-',dir=job))
        nodes=_hdr_nodes(recommendation['decision'])
        cuts=[]
        for index,base in enumerate(source['base_recipes'],1):
            if _sha(Path(base['path']))!=base['sha256']:
                raise ValueError('Verified HDR technical grade bytes changed')
            path=folder/f'Creative-{index:03d}.drx'
            technical,_=_graph(await offline_drx('parse',{'drxPath':base['path']}))
            await offline_drx('author_managed_hdr_creative',{
                'profile':base['profile'],'nodes':nodes,'outputPath':str(path)})
            grade,edges=_graph(await offline_drx('parse',{'drxPath':str(path)}))
            if (len(technical)!=1 or grade[:1]!=technical or len(grade)!=3
                    or edges!=[(0,1,64,64),(1,2,64,64)]):
                raise ValueError('HDR creative graph did not preserve its sealed technical node')
            _verify_hdr_style_parameters(grade,nodes)
            if index==1 and recovered:
                tested,test_edges=_graph(await offline_drx('parse',{'drxPath':recovered['synthetic_template']}))
                if grade!=tested or edges!=test_edges:
                    raise ValueError('HDR creative first cut differs from the native synthetic validation')
            path.chmod(0o400)
            cuts.append({'cut_index':index,'path':str(path),'sha256':_sha(path)})
        result={**source,'job_id':job.name,'plan_sha256':digest,'cuts':cuts,'flash_recommendation':recommendation,
                'style_card':card,'nodes':nodes,
                'status':'hdr_creative_prepared','final_film':False}
        if recovered:
            result['recovery']=recovered
        path=folder/'preparation.json'
        publish_json(path,result)
        publish_json(pointer,{'path':str(path),'sha256':_sha(path)})
        return _prepared(job,source,recommendation,digest)[0]


def _prepared(job,source,recommendation,digest):
    pointer,_=read_object_with_sha(job/POINTER)
    path=Path(pointer['path'])
    if path.parent.parent!=job or path.name!='preparation.json' or not path.parent.name.startswith('hdr-managed-style-'):
        raise ValueError('HDR creative preparation left its exact task')
    value,sha=read_object_with_sha(path)
    if (sha!=pointer['sha256'] or value['plan_sha256']!=digest or value['job_id']!=job.name
            or value['flash_recommendation']!=recommendation or value['nodes']!=_hdr_nodes(recommendation['decision'])
            or any(value[key]!=entry for key,entry in source.items())
            or value['status']!='hdr_creative_prepared' or value['final_film'] is not False):
        raise ValueError('HDR creative preparation does not bind the checked technical input')
    if (job/FAILED_CLAIM).exists() or (job/FAILED_CLAIM).is_symlink():
        recovery=value.get('recovery',{})
        if not recovery or recovery!=_creative_recovery(job,recovery['crash_receipt'],recovery['synthetic_receipt'],digest):
            raise ValueError('HDR creative preparation does not bind the preserved recovery evidence')
    for index,cut in enumerate(value['cuts'],1):
        if cut!={'cut_index':index,'path':str(path.parent/f'Creative-{index:03d}.drx'),
                 'sha256':_sha(path.parent/f'Creative-{index:03d}.drx')}:
            raise ValueError('HDR creative template changed or moved')
    state={'hdr_creative_status':value['status'],'hdr_creative_receipt_path':str(path)}
    if 'film_type' in recommendation:
        state['hdr_creative_film_type']=recommendation['film_type']
    return state,value


def hdr_creative_stage(job,plan,receipt,digest):
    pointer=job/POINTER
    if not pointer.exists() and not pointer.is_symlink():
        status=('hdr_creative_ready_to_prepare' if os.path.lexists(job/FLASH_STYLE) or os.path.lexists(job/FAILED_CLAIM)
                else 'hdr_creative_flash_required')
        return {'hdr_creative_status':status}
    source=_technical_input(job,plan,receipt,digest)
    state,_=_prepared(job,source,_style_recommendation(job,plan,source,digest),digest)
    claim=job/CREATIVE_CLAIM
    if not claim.exists() and not claim.is_symlink():
        return state
    measured=managed_review_state(job,Path(state['hdr_creative_receipt_path']),digest,revision='creative')
    status={'managed_hdr_review_resume_available':'hdr_creative_resume_available',
            'managed_hdr_review_scan_ready':'hdr_creative_resume_available',
            'managed_hdr_review_queue_recoverable':'hdr_creative_queue_recoverable',
            REVIEW_MEASURED:'hdr_creative_pq_reviewed'}.get(measured['hdr_managed_review_status'],
                                                           'hdr_creative_requires_inspection')
    if status=='hdr_creative_requires_inspection' and not os.path.lexists(job/CREATIVE_RENDER_RECOVERY):
        if _verified_creative_proof(job,digest):
            status='hdr_creative_existing_grade_ready'
    review_path=measured.get('hdr_managed_review_receipt_path',state['hdr_creative_receipt_path'])
    if (status=='hdr_creative_pq_reviewed' and measured['hdr_managed_review_peak_exceeded'] is False
            and os.path.lexists(job/FLASH_STYLE)):
        proof=Path(review_path).parent/FLASH_PICTURE
        if not os.path.lexists(proof):
            status='hdr_creative_picture_review_required'
        elif _read(proof)['status']!='hdr_flash_picture_checked':
            status='hdr_creative_picture_needs_review'
            review_path=str(proof)
    return {**state,'hdr_creative_status':status,'hdr_creative_receipt_path':review_path,
            'hdr_creative_peak_exceeded':measured.get('hdr_managed_review_peak_exceeded')}


async def apply_hdr_creative(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        source=_technical_input(job,plan,receipt,digest)
        state,value=_prepared(job,source,_style_recommendation(job,plan,source,digest),digest)
        path=Path(state['hdr_creative_receipt_path'])
        revision={'method':'creative','technical_scan_sha256':source['technical_scan_sha256'],'cuts':value['cuts']}
        if not os.path.lexists(job/CREATIVE_RENDER_RECOVERY):
            proof=_verified_creative_proof(job,digest)
            if proof:
                await _queue_verified_creative(workspace,job,receipt,digest,path,proof,value['nodes'])
        result=await _render_and_scan(workspace,job,receipt,digest,path,revision=revision)
        return {'hdr_creative_status':'hdr_creative_pq_reviewed','hdr_creative_receipt_path':result['hdr_managed_review_receipt_path'],
                'hdr_creative_peak_exceeded':result['hdr_managed_review_peak_exceeded']}


def _verified_creative_proof(job,digest):
    marker=job/CREATIVE_CLAIM
    if not marker.is_file():
        return None
    claim=_read(marker)
    origin=Path(claim['directory'])
    if (claim['plan_sha256']!=digest or origin.parent!=job.parent or origin.resolve(strict=True)!=origin
            or not origin.name.startswith('resolve-official-managed-hdr-review-')):
        raise ValueError('Creative recovery left the bound task')
    old=_read(origin/'plan.json')
    cuts=old['revision']['cuts']
    last=f"style-{cuts[-1]['cut_index']:03d}"
    if ({row.name for row in origin.glob('*.unknown.json')}!={last+'.unknown.json'}
            or any((origin/(step+'.dispatched.json')).exists() for step in
                   ('queue-review','start-review','restore-parent'))):
        return None
    dispatch=origin/(last+'.dispatched.json')
    requested=_read(dispatch)['params']
    wanted={key:requested[key] for key in ('project_id','timeline_id','item_id')}
    options=[]
    for path in job.parent.glob('resolve-official-managed-hdr-creative-proof-*/result.json'):
        result=_read(path)
        if result.get('origin')!=str(origin) or result.get('assembly_sha256')!=digest:
            continue
        proof_plan=_read(path.parent/'plan.json')
        export=Path(result['drx'])
        template=Path(requested['path'])
        if (path.resolve(strict=True)!=path or result['status']!='native_hdr_creative_grade_exact'
                or result['grade_reapplied'] is not False or result['target']!=wanted
                or result['dispatch_sha256']!=_sha(dispatch)
                or export.parent!=path.parent/'export' or export.resolve(strict=True)!=export
                or _sha(export)!=result['drx_sha256'] or template.parent!=origin
                or _sha(template)!=result['template_sha256'] or result['template_sha256']!=cuts[-1]['sha256']
                or _sha(path.parent/'export-grade.verified.json')!=result['export_receipt_sha256']
                or _read(path.parent/'backend-binding.json')['plan_sha256']!=hashlib.sha256(canonical(proof_plan)).hexdigest()
                or _closed_native_operation(path.parent,'export-grade')['params']!=proof_plan['export-grade']):
            raise ValueError('Creative recovery native grade proof changed')
        for step in ['load-work','duplicate-revision','select-revision',
                     *(f"style-{r['cut_index']:03d}" for r in cuts[:-1])]:
            _closed_native_operation(origin,step)
        options.append({'origin':origin,'proof':path,'export':export,'template':template,'requested':wanted})
    if len(options)>1:
        raise ValueError('Creative recovery has more than one native grade proof')
    return options[0] if options else None


async def _queue_verified_creative(workspace,job,receipt,digest,work_path,proof,nodes):
    from scripts.resolve_internal_instance import host_instance
    from scripts.resolve_official_actions import OfficialActions
    from scripts.resolve_official_mcp import OfficialMCP
    old=_read(proof['origin']/'plan.json')
    if old['work_sha256']!=_sha(work_path):
        raise ValueError('Creative render recovery lost its approved preparation')
    original=await offline_drx('parse',{'drxPath':str(proof['template'])})
    exported=await offline_drx('parse',{'drxPath':str(proof['export'])})
    if not verify_hdr_creative_roundtrip(original,exported,nodes):
        raise ValueError('Existing creative grade differs from the approved template')
    local_clock=receipt.get('source_clock_validation')
    with host_instance(workspace):
        async with OfficialMCP() as client:
            native=OfficialActions(client)
            snapshot=await native('capability','managed_hdr_creative_readback',proof['requested'])
            from_export=_closed_native_operation(proof['proof'].parent,'export-grade')['readback_result']
            if _stable_managed_snapshot(snapshot,local_clock)!=_stable_managed_snapshot(from_export,local_clock):
                raise ValueError('Live creative grade changed after its independent export')
            working={k:v for k,v in snapshot.items() if k!='creative_labels'}
            if local_clock:
                await _check_managed_layout(native,working,None,receipt,receipt['shots'],True)
    token='managed-hdr-review-'+secrets.token_hex(8)
    directory=job.parent/('resolve-official-'+token)
    directory.mkdir(mode=0o700)
    (directory/'media').mkdir(mode=0o700)
    native_plan={**old,'frames':_sample_frames(working),'verified_creative':{
        'origin':str(proof['origin']),'proof':str(proof['proof']),'proof_sha256':_sha(proof['proof']),
        'working':working}}
    _create(directory/'plan.json',native_plan)
    for name in ('parent-before.json','parent-settings-before.json'):
        _create(directory/name,_read(proof['origin']/name))
    _create(job/CREATIVE_RENDER_RECOVERY,{'directory':str(directory),'plan_sha256':digest,'work_sha256':_sha(work_path)})
    target=_context(working['identity'])
    async with official_capability_backend(workspace,directory,job_id=token,
            plan_sha256=hashlib.sha256(canonical(native_plan)).hexdigest()) as native:
        queued=await native.write('queue-review','capability','queue_managed_hdr_review',{
            **target,'output_directory':str(directory/'media'),'output_name':NAME,
            'range_start':working['start'],'range_end':working['end']})
        await native.write('start-review','capability','start_managed_hdr_review',{**target,'job_id':queued['result']['job_id']})


async def review_hdr_creative(workspace,plan_path,digest,*,cloud_images_approved):
    from scripts.resolve_hdr_flash import review_hdr_style
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        state=hdr_creative_stage(job,plan,receipt,digest)
        if state['hdr_creative_status'] not in {'hdr_creative_picture_review_required',
                'hdr_creative_picture_needs_review','hdr_creative_pq_reviewed'} or state['hdr_creative_peak_exceeded'] is not False:
            raise ValueError('HDR 调色前后图检需要通过全帧亮度核验的创意副本。')
        review=Path(state['hdr_creative_receipt_path']).parent
        output=review/FLASH_PICTURE
        if os.path.lexists(output):
            return _read(output)
        source=_technical_input(job,plan,receipt,digest)
        technical=_read(Path(source['technical_scan_path']).parent/'result.json')
        creative=_read(review/'result.json')
        result=await asyncio.to_thread(review_hdr_style,workspace,review/'flash-picture-batches',digest,
            source['working'],technical,creative,approved=cloud_images_approved,provider=picture_plan_binding(plan))
        result['technical_scan_path']=source['technical_scan_path']
        publish_json(output,result)
        return result


def _flash_picture_sha(path,working,original,render,digest,provider=None):
    from scripts.resolve_hdr_flash import PROXY_VERSION, _shots
    result,sha=read_object_with_sha(path)
    baseline=Path(result['technical_scan_path'])
    if (baseline.parent.parent!=path.parent.parent or baseline.name!='full-pq-peak-scan.json'
            or _sha(baseline)!=original['revision']['technical_scan_sha256']):
        raise ValueError('HDR Flash comparison lost the exact technical baseline')
    technical=_read(baseline.parent/'result.json')
    observations=result['observations']
    flags=('geometry_preserved','shadow_and_highlight_detail_preserved','acceptable')
    if (result['status']!='hdr_flash_picture_checked' or result['plan_sha256']!=digest
            or result['model']!=model_id(provider) or result['proxy']!=PROXY_VERSION
            or result['video_sha256']!=[technical['output_sha256'],render['output_sha256']]
            or [{key:row[key] for key in ('cut_index','record_frame')} for row in observations]!=_shots(working['rows'])
            or not all(all(row[key] is True for key in flags) for row in observations)):
        raise ValueError('HDR Flash comparison does not verify every sampled creative cut')
    return sha


def _dolby_inputs(scan_path,digest,provider=None):
    review=scan_path.parent
    original=_read(review/'plan.json')
    recovered=original.get('verified_creative')
    native_journal=Path(recovered['origin']) if recovered else review
    native_plan=_read(native_journal/'plan.json')
    selection=_read(native_journal/'select-revision.verified.json')
    cuts=original['revision']['cuts']
    original_sha=hashlib.sha256(canonical(native_plan)).hexdigest()
    if (original['plan_sha256']!=digest or original['revision']['method']!='creative'
            or not cuts or selection['status']!='verified' or selection['plan_sha256']!=original_sha
            or native_plan['revision']!=original['revision']):
        raise ValueError('Dolby Vision requires the checked native creative selection')
    for cut in cuts:
        index=cut['cut_index']
        if recovered and index==cuts[-1]['cut_index']:
            path=Path(recovered['proof'])
            proof=_read(path)
            if (native_journal.parent!=review.parent or path.parent.parent!=review.parent
                    or _sha(path)!=recovered['proof_sha256'] or proof['assembly_sha256']!=digest
                    or proof['origin']!=str(native_journal) or proof['template_sha256']!=cut['sha256']
                    or _sha(Path(proof['drx']))!=proof['drx_sha256']
                    or _sha(path.parent/'export-grade.verified.json')!=proof['export_receipt_sha256']):
                raise ValueError('Dolby Vision lost the recovered final grade proof')
            grade=_closed_native_operation(path.parent,'export-grade')
            if grade['params']['item_id']!=proof['target']['item_id']:
                raise ValueError('Dolby Vision recovered grade left its exact cut')
        else:
            grade=_read(native_journal/f'style-{index:03d}.verified.json')
            if grade['plan_sha256']!=original_sha:
                raise ValueError('Dolby Vision creative grade plan changed')
        working=dict(grade['readback_result'])
        labels=working.pop('creative_labels')
        row=working['rows'][index-1]
        if (grade['status']!='verified'
                or grade['params']['item_id']!=row['id'] or row['node_count']!=3
                or labels!=[row['first_node'],'HDR Creative Palette','HDR Creative Density']
                or working['identity']['timeline_id']!=selection['result']['id']):
            raise ValueError('Dolby Vision source lost per-cut creative verification')
    render=_read(review/'result.json')
    flash=review/FLASH_PICTURE
    if os.path.lexists(flash):
        return working,render,_flash_picture_sha(flash,working,original,render,digest,provider)
    picture=review/'picture-check'
    checked=_read(picture/'picture-review.json')
    binding=picture/'frame-binding.json'
    if (checked['scope']!='representative_matches_local_sdr_proxy'
            or checked['frame_binding_sha256']!=_sha(binding)
            or _read(binding)['native_paths'][-1]!=render['video_path']
            or len(checked['samples'])!=len(working['rows'])):
        raise ValueError('Dolby Vision requires picture review for this exact creative render')
    for index,(sample,row) in enumerate(zip(checked['samples'],working['rows'],strict=True),1):
        if (sample['cut_index']!=index or not row['start']<=sample['record_frame']<row['end']
                or any(sample[f'{side}_sha256']!=_sha(picture/f'cut-{index:02d}-{side}.png')
                       for side in ('before','after'))):
            raise ValueError('Dolby Vision picture evidence no longer matches the checked cuts')
    return working,render,_sha(picture/'picture-review.json')


def hdr_dolby_stage(job,creative,digest):
    if (creative.get('hdr_creative_status')!='hdr_creative_pq_reviewed'
            or creative.get('hdr_creative_peak_exceeded') is not False):
        return {}
    scan=Path(creative['hdr_creative_receipt_path'])
    marker=job/DOLBY_CLAIM
    if not marker.exists() and not marker.is_symlink():
        if not (scan.parent/'picture-check'/'picture-review.json').is_file() and not os.path.lexists(scan.parent/FLASH_PICTURE):
            return {}
        _dolby_inputs(scan,digest,job_binding(job))
        return {'hdr_dolby_status':'hdr_dolby_ready'}
    claim=_read(marker)
    directory=Path(claim['directory'])
    if (directory.parent!=job.parent or directory.resolve(strict=True)!=directory
            or not directory.name.startswith('resolve-official-managed-hdr-dolby-')):
        raise ValueError('Dolby Vision claim points outside its isolated run')
    frozen=_read(directory/'plan.json')
    if (frozen['assembly_sha256']!=digest or frozen['scan_sha256']!=_sha(scan)
            or claim['plan_sha256']!=hashlib.sha256(canonical(frozen)).hexdigest()):
        raise ValueError('Dolby Vision claim no longer matches the creative timeline')
    output=directory/'rec2020-pair.json'
    if output.is_file():
        result=_read(output)
        paired=result['xml']['artifact']
        if (result['native_receipt_sha256']!=_sha(directory/'result.json')
                or paired['path']!=str(directory/'DolbyVision-Rec2020.xml')
                or paired['sha256']!=_sha(directory/'DolbyVision-Rec2020.xml')
                or result['video_sha256']!=frozen['video_sha256']):
            raise ValueError('Dolby Vision pair differs from the checked reference')
        return {'hdr_dolby_status':result['status'],'hdr_dolby_receipt_path':str(output),
                **hdr_master_state(directory,output,digest)}
    output=directory/'result.json'
    if output.is_file():
        result=_read(output)
        artifact=result['xml']['artifact']
        if (result['analysis_sha256']!=_sha(directory/'analyze-dolby.verified.json')
                or artifact['path']!=str(directory/'DolbyVision.xml')
                or artifact['sha256']!=_sha(directory/'DolbyVision.xml')
                or result['video_sha256']!=frozen['video_sha256']):
            raise ValueError('Dolby Vision result differs from the native metadata or reference movie')
        status='hdr_dolby_pair_ready' if result['xml']['matches_requested_mastering_display'] else result['status']
        return {'hdr_dolby_status':status,'hdr_dolby_receipt_path':str(output)}
    unresolved=any(not entry.with_name(entry.name.replace('.prepared.json','.verified.json')).is_file()
                   for entry in directory.glob('*.prepared.json'))
    return {'hdr_dolby_status':'hdr_dolby_requires_inspection' if unresolved else 'hdr_dolby_ready',
            'hdr_dolby_receipt_path':str(marker)}


def _pair_rec2020_reference(directory,render,native,xml_scope):
    movie=Path(render['video_path'])
    stream=render['video']
    rate='/'.join(map(str,xml_scope['expected_rate']))
    if (movie.resolve(strict=True)!=movie or not movie.is_file()
            or (stream['color_primaries'],stream['color_transfer'],stream['color_space'],stream['r_frame_rate'])
              !=('bt2020','smpte2084','bt2020nc',rate)
            or int(stream['nb_frames'])!=native['xml']['verified_frame_count']
            or _sha(movie)!=native['video_sha256']):
        raise ValueError('Dolby Vision XML pairing requires the verified Rec.2020 PQ reference bytes')
    data=rec2020_master_xml(directory/'DolbyVision.xml',expected_sha256=native['xml']['artifact']['sha256'],
        expected_rate=xml_scope['expected_rate'],frame_ranges=xml_scope['frame_ranges'])
    digest=hashlib.sha256(data).hexdigest()
    paired=directory/'DolbyVision-Rec2020.xml'
    with tempfile.NamedTemporaryFile(dir=directory,prefix='.dolby-pair-') as temp:
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
        try:
            os.link(temp.name,paired)
        except FileExistsError:
            pass
    xml=verify_dolby_xml(paired,expected_sha256=digest,**xml_scope)
    if not xml['matches_requested_color_encoding'] or not xml['matches_requested_mastering_display']:
        raise ValueError('Dolby Vision reference pair does not match the mastering specification')
    result={'status':'hdr_dolby_metadata_paired_for_pq_reference','xml':xml,'video_path':str(movie),
            'native_receipt_sha256':_sha(directory/'result.json'),'video_sha256':native['video_sha256'],
            'parent_restored':True,'final_film':False}
    out=directory/'rec2020-pair.json'
    if not out.exists():
        _create(out,result)
    elif _read(out)!=result:
        raise ValueError('Dolby Vision pair publication changed')
    return {**result,'receipt_path':str(out)}


def hdr_master_state(directory,pair_path,digest):
    output=directory/'delivery'/'master-receipt.json'
    if not os.path.lexists(output):
        return {}
    result=_read(output)
    movie,metadata=output.parent/'Master.mov',output.parent/'Master-DolbyVision.xml'
    size=movie.stat()
    if (result['plan_sha256']!=digest or result['pair_sha256']!=_sha(pair_path)
            or result['status']!=MASTER_STATUS or result['movie_path']!=str(movie)
            or movie.resolve(strict=True)!=movie or result['movie_bytes']!=size.st_size
            or result['movie_mtime_ns']!=size.st_mtime_ns or result['xml_sha256']!=_sha(metadata)):
        raise ValueError('HDR master receipt or published media changed')
    playback=output.parent/'playback-review.json'
    status=result['status']
    if os.path.lexists(playback):
        reviewed=_read(playback)
        if (reviewed['master_receipt_sha256']!=_sha(output) or reviewed['movie_sha256']!=result['movie_sha256']
                or reviewed['xml_sha256']!=result['xml_sha256'] or reviewed['watched_full'] is not True
                or reviewed['audio_heard'] is not True or not reviewed['observation'].strip()):
            raise ValueError('HDR playback must confirm the exact master and accompanying XML')
        status='hdr_master_playback_confirmed'
    return {'hdr_master_status':status,'hdr_master_output_path':str(movie),'hdr_master_receipt_path':str(output)}


def _media_streams(path):
    return _run_json(['ffprobe','-v','error','-show_entries',
        'stream=codec_type,codec_name,codec_tag_string,pix_fmt,width,height,color_range,color_primaries,'
        'color_transfer,color_space,r_frame_rate,time_base,start_pts,duration_ts,nb_frames,'
        'sample_rate,channels:stream_tags=timecode','-of','json',str(path)],
        timeout=20,max_output=16384)['streams']


def _pcm_sha(path):
    output=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-i',str(path),
        '-map','0:a:0','-c:a','pcm_s24le','-f','hash','-hash','sha256','pipe:1'],
        capture_output=True,check=True,timeout=60,text=True).stdout.strip()
    _,_,digest=output.partition('SHA256=')
    if len(digest)!=64 or any(character not in '0123456789abcdef' for character in digest):
        raise ValueError('HDR master audio did not produce an exact PCM digest')
    return digest


def _master_media_proof(movie,reference,sound,frames,rate):
    source=_media_streams(reference)
    target=_media_streams(movie)
    video=[row for row in source if row['codec_type']=='video']
    tracks=[row for row in target if row['codec_type']=='audio']
    if (len(video)!=1 or len(tracks)!=1 or [row for row in target if row['codec_type']!='audio']!=source
            or video[0]['nb_frames']!=str(frames) or Fraction(video[0]['r_frame_rate'])!=rate
            or int(video[0]['start_pts'])!=0 or Fraction(video[0]['time_base'])*int(video[0]['duration_ts'])!=frames/rate):
        raise ValueError('HDR master changed picture format, clock, timecode or track layout')
    track=tracks[0]
    if (track['codec_name']!='pcm_s24le' or track['sample_rate']!='48000' or track['channels']!=2
            or track['start_pts']!=0 or Fraction(track['time_base'])!=Fraction(1,48000)
            or abs(Fraction(track['duration_ts'],48000)-frames/rate)>Fraction(1,48000)):
        raise ValueError('HDR master PCM does not cover the exact picture duration')
    if _video_packets(movie,frames)!=_video_packets(reference,frames):
        raise ValueError('HDR master changed one or more graded video packets or their timestamps')
    pcm=_pcm_sha(movie)
    if _pcm_sha(sound)!=pcm:
        raise ValueError('HDR master soundtrack PCM differs from the prepared input')
    return {'video_packets_identical':frames,'edit_rate':[rate.numerator,rate.denominator],
            'timecode':video[0].get('tags',{}).get('timecode'),'audio_samples':track['duration_ts'],
            'audio_pcm_sha256':pcm}


def _mux_hdr_master(delivery,reference,sound,frames,rate,lock):
    pending,movie=delivery/'.pending-master.mov',delivery/'Master.mov'
    if os.path.lexists(movie):
        if movie.resolve(strict=True)!=movie:
            raise ValueError('HDR master must be a canonical task file')
        return movie,_master_media_proof(movie,reference,sound,frames,rate)
    if os.path.lexists(pending):
        if pending.resolve(strict=True)!=pending:
            raise ValueError('HDR staging movie must be a canonical task file')
        try:
            _media_streams(pending)
        except ValueError as exc:
            if str(exc)!='source color probe failed or returned no output':
                raise
            # An interrupted mux may have no trailer. The inherited lock excludes an active writer.
            pending.unlink()
    if not os.path.lexists(pending):
        video,=[row for row in _media_streams(reference) if row['codec_type']=='video']
        clock=video['time_base']
        subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-n','-i',str(reference),'-i',str(sound),
            '-map','0:v:0','-map','1:a:0','-map_metadata','0','-c','copy',
            '-video_track_timescale',str(Fraction(clock).denominator),'-movflags','+write_colr',str(pending)],
            capture_output=True,check=True,timeout=180,pass_fds=(lock,))
    proof=_master_media_proof(pending,reference,sound,frames,rate)
    os.link(pending,movie)
    pending.unlink()
    return movie,proof


def _publish_hdr_companion(source,destination,expected_sha):
    from scripts.source_color_registry import _read_regular
    data=_read_regular(source,1024*1024)
    if hashlib.sha256(data).hexdigest()!=expected_sha:
        raise ValueError('HDR companion differs from the verified source')
    if not os.path.lexists(destination):
        with tempfile.NamedTemporaryFile(dir=destination.parent,prefix='.companion-') as temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            os.link(temp.name,destination)
    if _sha(destination)!=expected_sha:
        raise ValueError('HDR companion differs from the verified source')


def export_hdr_master(workspace,plan_path,digest):
    from scripts.openmontage_audio import music_state
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job) as lock:
        creative=hdr_creative_stage(job,plan,receipt,digest)
        stage=hdr_dolby_stage(job,creative,digest)
        if stage.get('hdr_dolby_status')!='hdr_dolby_metadata_paired_for_pq_reference':
            raise ValueError('HDR master requires matched native picture and Dolby Vision metadata')
        if stage.get('hdr_master_status') in {MASTER_STATUS,'hdr_master_playback_confirmed'}:
            output=Path(stage['hdr_master_receipt_path'])
            previous=_read(output)
            if previous['movie_sha256']!=_sha(Path(previous['movie_path'])):
                raise ValueError('Previously published HDR master movie changed')
            return {**previous,'status':stage['hdr_master_status'],'receipt_path':str(output)}
        music=music_state(job,digest)
        if music['music_status']!='soundtrack_ready_for_listening':
            raise ValueError('HDR master requires the current prepared soundtrack')
        sound=Path(music['soundtrack_path'])
        music_path=Path(music['music_receipt_path'])
        track=_read(music_path)
        if track['soundtrack_sha256']!=_sha(sound):
            raise ValueError('HDR soundtrack has changed since preparation')
        pair_path=Path(stage['hdr_dolby_receipt_path'])
        pair=_read(pair_path)
        reference=Path(pair['video_path'])
        xml=Path(pair['xml']['artifact']['path'])
        if _sha(reference)!=pair['video_sha256']:
            raise ValueError('HDR reference no longer matches the checked Dolby Vision metadata')
        delivery=pair_path.parent/'delivery'
        delivery.mkdir(mode=0o700,exist_ok=True)
        if delivery.resolve(strict=True)!=delivery:
            raise ValueError('HDR master destination must be a canonical task directory')
        intent={'plan_sha256':digest,'pair_sha256':_sha(pair_path),'music_receipt_sha256':_sha(music_path),
                'reference_sha256':pair['video_sha256'],'soundtrack_sha256':track['soundtrack_sha256']}
        claim=delivery/'master-intent.json'
        if not os.path.lexists(claim):
            _create(claim,intent)
        elif _read(claim)!=intent:
            raise ValueError('HDR master export inputs changed during the attempt')
        movie,proof=_mux_hdr_master(delivery,reference,sound,pair['xml']['verified_frame_count'],
                                    Fraction(*pair['xml']['edit_rate']),lock)
        if _sha(reference)!=intent['reference_sha256'] or _sha(sound)!=intent['soundtrack_sha256']:
            raise ValueError('HDR inputs changed while the master was being muxed')
        metadata=delivery/'Master-DolbyVision.xml'
        _publish_hdr_companion(xml,metadata,pair['xml']['artifact']['sha256'])
        if track.get('credits_path'):
            credits=Path(track['credits_path'])
            if credits.parent!=music_path.parent or credits.resolve(strict=True)!=credits:
                raise ValueError('HDR master credits do not belong to the prepared soundtrack')
            published=delivery/'CREDITS.md'
            _publish_hdr_companion(credits,published,_sha(credits))
        movie_sha=_sha(movie)
        info=movie.stat()
        result={**intent,**proof,'status':MASTER_STATUS,'movie_path':str(movie),'movie_sha256':movie_sha,
                'movie_bytes':info.st_size,'movie_mtime_ns':info.st_mtime_ns,'xml_path':str(metadata),
                'xml_sha256':pair['xml']['artifact']['sha256'],'dolby_vision_metadata':'sidecar_xml',
                'audio_review':'audio_not_reviewed','final_film':False}
        output=delivery/'master-receipt.json'
        _create(output,result)
        return {**result,'receipt_path':str(output)}


def confirm_hdr_master(workspace,plan_path,digest,receipt_path,review):
    if (type(review) is not dict or set(review)!={'watched_full','audio_heard','observation'}
            or review['watched_full'] is not True or review['audio_heard'] is not True
            or not isinstance(review['observation'],str) or not 0<len(review['observation'].strip())<=2000):
        raise ValueError('HDR master acceptance requires complete picture and audio playback observations')
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        stage=hdr_dolby_stage(job,hdr_creative_stage(job,plan,receipt,digest),digest)
        if (stage.get('hdr_master_status') not in {MASTER_STATUS,'hdr_master_playback_confirmed'}
                or stage['hdr_master_receipt_path']!=receipt_path):
            raise ValueError('HDR playback review must bind the currently exported master receipt')
        path=Path(receipt_path)
        master=_read(path)
        if _sha(Path(master['movie_path']))!=master['movie_sha256']:
            raise ValueError('HDR master changed since the playback review was opened')
        recorded={**review,'observation':review['observation'].strip(),'master_receipt_sha256':_sha(path),
                  'movie_sha256':master['movie_sha256'],'xml_sha256':master['xml_sha256']}
        output=path.parent/'playback-review.json'
        if not os.path.lexists(output):
            _create(output,recorded)
        elif _read(output)!=recorded:
            raise ValueError('This HDR master already has a playback review')
        return {'status':'hdr_master_playback_confirmed','receipt_path':str(output)}


async def analyze_hdr_creative_dolby(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        local_clock=receipt.get('source_clock_validation')
        stage=hdr_creative_stage(job,plan,receipt,digest)
        if stage['hdr_creative_status']!='hdr_creative_pq_reviewed' or stage['hdr_creative_peak_exceeded'] is not False:
            raise ValueError('Dolby Vision requires a creative render inside the mastering limit')
        scan=Path(stage['hdr_creative_receipt_path'])
        working,render,picture_sha=_dolby_inputs(scan,digest,job_binding(job))
        base={'format':'official-managed-hdr-dolby-1','assembly_sha256':digest,
              'working':working,'video_sha256':render['output_sha256'],
              'scan_sha256':_sha(scan),'picture_review_sha256':picture_sha}
        marker=job/DOLBY_CLAIM
        parent,before,settings=await read_hdr_parent(workspace)
        if marker.exists() or marker.is_symlink():
            claim=_read(marker)
            directory=Path(claim['directory'])
            if (directory.parent!=job.parent or directory.resolve(strict=True)!=directory
                    or not directory.name.startswith('resolve-official-managed-hdr-dolby-')):
                raise ValueError('Dolby Vision claim points outside its isolated run')
            frozen=_read(directory/'plan.json')
            if (any(frozen.get(key)!=value for key,value in base.items())
                    or claim['plan_sha256']!=hashlib.sha256(canonical(frozen)).hexdigest()):
                raise ValueError('Dolby Vision run no longer matches the approved creative input')
        else:
            if parent['project_id']!=receipt['project']['id'] or before['identity']!=parent or not parent['timeline_id']:
                raise ValueError('Dolby Vision requires the original task as the active starting project')
            if await asyncio.to_thread(_sha,Path(render['video_path']))!=render['output_sha256']:
                raise ValueError('Dolby Vision reference movie changed after the creative scan')
            directory=job.parent/('resolve-official-managed-hdr-dolby-'+secrets.token_hex(8))
            directory.mkdir(mode=0o700)
            frozen={**base,'parent':parent,'restore_target':{
                'target_'+key:parent[key] for key in ('project_id','project_name','timeline_id')}}
            _create(directory/'plan.json',frozen)
            _create(directory/'parent-before.json',before)
            _create(directory/'parent-settings-before.json',settings)
            claim={'directory':str(directory),'plan_sha256':hashlib.sha256(canonical(frozen)).hexdigest()}
            _create(marker,claim)
        target=_context(working['identity'])
        metadata=directory/'DolbyVision.xml'
        restored=directory/'restore-parent.verified.json'
        analysis_receipt=directory/'analyze-dolby.verified.json'
        if not restored.is_file():
            for record in directory.glob('*.prepared.json'):
                if not record.with_name(record.name.replace('.prepared.json','.verified.json')).is_file():
                    raise ValueError('Dolby Vision has an unresolved native operation; inspect without replay')
            async with official_capability_backend(workspace,directory,
                    job_id=directory.name.removeprefix('resolve-official-'),plan_sha256=claim['plan_sha256']) as native:
                if not (directory/'load-creative.verified.json').is_file():
                    await native.write('load-creative','capability','load_managed_hdr_work',{
                        **_context(frozen['parent']),**{'target_'+key:working['identity'][key]
                                                   for key in ('project_id','project_name','timeline_id')}})
                try:
                    live=await native('capability','managed_hdr_work_state')
                    if _stable_managed_snapshot(live,local_clock)!=_stable_managed_snapshot(working,local_clock):
                        raise ValueError('Dolby Vision live creative timeline differs from the reviewed timeline')
                    if local_clock:
                        await _check_managed_layout(native,live,None,receipt,receipt['shots'],True)
                    if not analysis_receipt.is_file():
                        await native.write('analyze-dolby','capability','analyze_managed_hdr_creative',{
                            **target,'metadata_path':str(metadata),
                            'cut_ranges':canonical([[row['id'],row['start'],row['end']] for row in working['rows']]).decode()})
                finally:
                    # A pending dispatch stays blocked until reconciled, even if XML appeared.
                    if not (directory/'analyze-dolby.prepared.json').exists() or analysis_receipt.is_file():
                        await native.write('restore-parent','capability','restore_project',{
                            **target,**frozen['restore_target']})
            parent,before,settings=await read_hdr_parent(workspace)
        expected_parent=_read(directory/'parent-before.json')
        if local_clock:
            from scripts.resolve_internal_instance import host_instance
            from scripts.resolve_official_actions import OfficialActions
            from scripts.resolve_official_mcp import OfficialMCP
            with host_instance(workspace):
                async with OfficialMCP() as client:
                    native=OfficialActions(client)
                    clock=await native('capability','managed_hdr_source_clock',_context(frozen['parent']))
                    await verify_live_hdr_source_clock(native,clock,receipt,receipt['shots'])
            observed_layout=_without_video_integer_projection(before)
            expected_layout=_without_video_integer_projection(expected_parent)
        else:
            observed_layout,expected_layout=before,expected_parent
        if (not analysis_receipt.is_file() or _read(restored)['status']!='verified'
                or parent!=frozen['parent'] or observed_layout!=expected_layout
                or settings!=_read(directory/'parent-settings-before.json')):
            raise ValueError('Dolby Vision requires verified analysis and exact original-project restoration')
        native_xml=_read(analysis_receipt)['metadata_artifact']
        rate=native_rate(float(working['fps']))
        scope={'expected_rate':(rate.numerator,rate.denominator),
               'frame_ranges':[(row['start'],row['end']) for row in working['rows']],
               'expected_primaries':'rec2020','expected_mastering_display':{'id':21,'peak_nits':1000,'primaries':'rec2020'}}
        xml=verify_dolby_xml(metadata,expected_sha256=native_xml['sha256'],**scope)
        status=('hdr_dolby_metadata_verified' if xml['matches_requested_color_encoding']
                and xml['matches_requested_mastering_display'] else 'hdr_dolby_metadata_color_requires_review')
        result={'status':status,'xml':xml,'analysis_sha256':_sha(analysis_receipt),
                'video_sha256':render['output_sha256'],'parent_restored':True,'final_film':False}
        output=directory/'result.json'
        if not output.exists():
            _create(output,result)
        elif _read(output)!=result:
            raise ValueError('Dolby Vision metadata publication changed')
        if xml['matches_requested_mastering_display']:
            return await asyncio.to_thread(_pair_rec2020_reference,directory,render,result,scope)
        return {**result,'receipt_path':str(output)}
