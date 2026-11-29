"""Prepare colour decisions tied to verified HDR inputs, without writing to Resolve."""
import asyncio
from pathlib import Path
import hashlib
import tempfile

from scripts.openmontage_preview import load_job
from scripts.openmontage_source_color import DOLBY_TARGET, _fingerprint, _run_json
from scripts.openmontage_source_color_job import inspection_state
from scripts.resolve_offline_drx import offline_drx
from scripts.resolve_official_actions import MANAGED_HDR_SLOG3_PROBE_SETTINGS
from scripts.source_color_receipts import publish_json, read_object_with_sha
from scripts.source_color_registry import _read_regular, load_verified_recipe

STATUS = 'hdr_mapping_candidates_prepared_pending_native_verification'
POINTER = 'hdr-technical-candidates-current.json'
PROFILES = frozenset({'sony_sgamut3cine_slog3','tagged_rec709'})
MANAGED_POINTER = 'hdr-managed-technical-current.json'
MANAGED_FORMAT = 'openmontage-hdr-managed-technical-1'
MANAGED_POLICY_REVISION = 2
SONY_PROFILE = 'sony_sgamut3cine_slog3'
MANAGED_RECIPES = {SONY_PROFILE:-2.1,'rec709_scene':1.0214797274104515}


def _inputs(job,plan,receipt,digest):
    if plan.get('finishing_intent',{}).get('delivery')!='dolby_vision':
        raise ValueError('HDR candidates require a Dolby Vision approved plan')
    current=inspection_state(job,digest,target_pipeline=DOLBY_TARGET)
    path=current['source_color_receipt_path']
    if not path:
        raise ValueError('HDR candidates require source inspection')
    source,sha=read_object_with_sha(Path(path))
    if source.get('hdr_project_target_verified') is not True:
        raise ValueError('HDR candidates require confirmed Rec.2020 PQ project settings')
    if source['review_timeline']['id']!=receipt['working_timeline']['id']:
        raise ValueError('HDR inspection timeline does not match the assembled copy')
    shots=plan['shots']
    rows=source['native_source_bindings']
    items=receipt['timeline_items']
    profiles={}
    for group in source['sources']:
        if group.get('status')!='profile_identified' or group['classification']['profile'] not in PROFILES:
            raise ValueError('HDR candidate source requires a supported mapping and complete metadata')
        for cut in group['cut_indices']:
            if type(cut) is not int or cut in profiles:
                raise ValueError('HDR inspection has ambiguous cut coverage')
            profiles[cut]=group
    if set(profiles)!=set(range(1,len(shots)+1)) or len(rows)!=len(shots) or len(items)!=len(shots):
        raise ValueError('HDR inspection does not cover the exact cut list')
    cuts=[]
    for index,(row,shot,item) in enumerate(zip(rows,shots,items,strict=True),1):
        group=profiles[index]
        if (row['cut_index']!=index or row['source_path']!=shot['source_path']
                or row['timeline_item_id']!=item['id']
                or group['evidence']['fingerprint']['sha256']!=shot['source_sha256']
                or group['evidence']['source_path']!=shot['source_path']
                or group['evidence']['native']!=row['native']):
            raise ValueError('HDR candidate source or item identity changed')
        cuts.append({'cut_index':index,'source_path':shot['source_path'],
            'source_fingerprint':group['evidence']['fingerprint'],'timeline_item_id':item['id'],
            'media_pool_item_id':row['media_pool_item_id'],'profile':group['classification']['profile'],
            'normalization_goal':group['classification']['normalization']})
    return {'job_id':job.name,'plan_sha256':digest,'working_timeline_id':receipt['working_timeline']['id'],
            'source_inspection_path':path,'source_inspection_sha256':sha,'cuts':cuts}


def _summary(value,path):
    return {'hdr_technical_can_prepare':False,'hdr_technical_status':STATUS,'hdr_technical_receipt_path':str(path),
            'hdr_technical_cut_count':len(value['cuts']),
            'hdr_technical_template_count':len(value['templates'])}


def hdr_technical_state(job,plan,receipt,digest):
    try:
        basis=_inputs(job,plan,receipt,digest)
    except ValueError:
        return {}
    pointer=job/POINTER
    if not pointer.exists() and not pointer.is_symlink():
        return {'hdr_technical_can_prepare':True}
    if pointer.is_symlink():
        raise ValueError('HDR candidate pointer must stay inside the job')
    selected,_=read_object_with_sha(pointer)
    path=Path(selected['receipt_path'])
    if (path.parent.parent!=job or path.name!='operation.json'
            or not path.parent.name.startswith('hdr-technical-candidates-') or path.resolve(strict=True)!=path):
        raise ValueError('Invalid HDR candidate publication location')
    value,sha=read_object_with_sha(path)
    if (sha!=selected['receipt_sha256'] or value.get('status')!=STATUS
            or value.get('format')!='openmontage-hdr-technical-candidates-1'
            or value.get('visual_verified') is not False
            or value.get('native_verified') is not False or value.get('grade_applied') is not False
            or value.get('job_id')!=job.name or value.get('plan_sha256')!=digest):
        raise ValueError('HDR candidate publication does not match the current source inspection')
    if value['source_inspection_path']!=basis['source_inspection_path']:
        return {'hdr_technical_can_prepare':True}
    if any(value.get(k)!=v for k,v in basis.items()):
        raise ValueError('HDR candidate publication source binding changed')
    if set(value['templates'])!={cut['profile'] for cut in value['cuts']}:
        raise ValueError('HDR candidate templates do not cover all profiles')
    for profile,template in value['templates'].items():
        output=path.parent/(profile+'.drx')
        if (template.get('path')!=str(output)
                or hashlib.sha256(_read_regular(output,128*1024)).hexdigest()!=template.get('sha256')):
            raise ValueError('HDR candidate template changed')
    return _summary(value,path)


async def prepare_hdr_technical_candidates(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    basis=_inputs(job,plan,receipt,digest)
    source_refs={cut['source_path']:cut['source_fingerprint'] for cut in basis['cuts']}
    for path,fingerprint in source_refs.items():
        if _fingerprint(Path(path))[0]!=fingerprint:
            raise ValueError('HDR candidate source fingerprint changed')
    existing=hdr_technical_state(job,plan,receipt,digest)
    if existing.get('hdr_technical_status')==STATUS:
        return existing
    prototype=load_verified_recipe('sony_sgamut3cine_slog3')
    raw=_read_regular(Path(prototype['path']),128*1024)
    if hashlib.sha256(raw).hexdigest()!=prototype['sha256']:
        raise ValueError('Native CST prototype changed')
    folder=Path(tempfile.mkdtemp(prefix='hdr-technical-candidates-',dir=job))
    templates={}
    for profile in sorted({cut['profile'] for cut in basis['cuts']}):
        output=folder/(profile+'.drx')
        authored=await offline_drx('author_hdr_candidate',{
            'baseContent':raw.decode(),'profile':profile,'outputPath':str(output)})
        if (authored.get('outputPath')!=str(output) or authored.get('native_verified') is not False
                or authored.get('tool_bytes_preserved_except_named_parameters') is not True):
            raise ValueError('HDR candidate codec receipt did not roundtrip')
        output.chmod(0o400)
        templates[profile]={'path':str(output),'sha256':hashlib.sha256(_read_regular(output,128*1024)).hexdigest(),
                            'requested':authored['requested']}
    if basis!=_inputs(job,plan,receipt,digest):
        raise ValueError('HDR inspection changed while authoring candidates')
    for path,fingerprint in source_refs.items():
        if _fingerprint(Path(path))[0]!=fingerprint:
            raise ValueError('HDR candidate source changed before publication')
    value={**basis,'format':'openmontage-hdr-technical-candidates-1','status':STATUS,
           'prototype_sha256':prototype['sha256'],'templates':templates,'native_verified':False,
           'grade_applied':False,'visual_verified':False}
    operation=folder/'operation.json'
    publish_json(operation,value)
    _,sha=read_object_with_sha(operation)
    publish_json(job/POINTER,{'receipt_path':str(operation),'receipt_sha256':sha})
    return hdr_technical_state(job,plan,receipt,digest)


def _managed_inputs(basis, source):
    by_index={index:group['evidence'] for group in source['sources'] for index in group['cut_indices']}
    media={}
    cuts=[]
    for cut in basis['cuts']:
        index=cut['cut_index']
        evidence=by_index[index]
        if cut['profile']==SONY_PROFILE:
            choice={'input_color_space':'S-Gamut3.Cine/S-Log3','recipe':SONY_PROFILE,
                    'decision':'camera_colour_metadata'}
        elif evidence['native'].get('Input Color Space')=='Rec.709 (Scene)' and evidence['native'].get('Input Gamma') in {None,'Rec.709'}:
            choice={'input_color_space':'Rec.709 (Scene)','recipe':'rec709_scene','decision':'native_scene_input'}
        else:
            choice={'input_color_space':None,'recipe':None,'decision':'display_transfer_unverified'}
        entry={'source_path':cut['source_path'],'source_fingerprint':cut['source_fingerprint'],**choice}
        if entry!=media.setdefault(cut['media_pool_item_id'],entry):
            raise ValueError('A shared HDR media item has conflicting input declarations')
        cuts.append({**cut,**choice})
    return cuts


def _managed_status(value,path):
    return {'hdr_managed_can_prepare':False,'hdr_managed_status':value['status'],
            'hdr_managed_receipt_path':str(path),'hdr_managed_unverified_cuts':value['unverified_cuts']}


def hdr_managed_plan_state(job,plan,receipt,digest):
    try:
        basis=_inputs(job,plan,receipt,digest)
    except ValueError:
        return {}
    pointer=job/MANAGED_POINTER
    if not pointer.exists() and not pointer.is_symlink():
        return {'hdr_managed_can_prepare':True}
    selected,_=read_object_with_sha(pointer)
    path=Path(selected['receipt_path'])
    if (path.parent.parent!=job or path.name!='operation.json'
            or not path.parent.name.startswith('hdr-managed-technical-') or path.resolve(strict=True)!=path):
        raise ValueError('Invalid managed HDR preparation location')
    value,sha=read_object_with_sha(path)
    if (sha!=selected['receipt_sha256'] or value.get('format')!=MANAGED_FORMAT
            or value.get('plan_sha256')!=digest or value.get('job_id')!=job.name
            or value.get('native_applied') is not False or value.get('parent_project_writes') is not False):
        raise ValueError('Managed HDR preparation belongs to another job or plan')
    if (value['source_inspection_sha256']!=basis['source_inspection_sha256']
            or value.get('policy_revision')!=MANAGED_POLICY_REVISION):
        return {'hdr_managed_can_prepare':True}
    source,_=read_object_with_sha(Path(basis['source_inspection_path']))
    expected=_managed_inputs(basis,source)
    observed=[{k:row[k] for k in reference} for row,reference in zip(value['cuts'],expected,strict=True)]
    if (observed!=expected or value['project_settings']!=MANAGED_HDR_SLOG3_PROBE_SETTINGS
            or value['source_inspection_path']!=basis['source_inspection_path']
            or value['working_timeline_id']!=basis['working_timeline_id']
            or value['project_scope']!='independent_project_copy'):
        raise ValueError('Managed HDR preparation changed its restore or source policy')
    for profile,template in value['templates'].items():
        output=path.parent/(profile+'.drx')
        if (profile not in MANAGED_RECIPES or template['path']!=str(output)
                or hashlib.sha256(_read_regular(output,128*1024)).hexdigest()!=template['sha256']):
            raise ValueError('Managed HDR preparation template changed')
    expected_recipes={row['recipe'] for row in value['cuts'] if row['recipe'] in MANAGED_RECIPES and row['source_range']=='pc'}
    outstanding=[row['cut_index'] for row in value['cuts'] if row['recipe'] not in expected_recipes or row['source_range']!='pc']
    if (set(value['templates'])!=expected_recipes or value['unverified_cuts']!=outstanding
            or value['status']!=('managed_hdr_waiting_source_mapping' if outstanding else 'managed_hdr_plan_prepared')):
        raise ValueError('Managed HDR preparation has incomplete recipe coverage')
    return _managed_status(value,path)


def _fresh_colour_range(cut):
    path=Path(cut['source_path'])
    before,_=_fingerprint(path)
    result=_run_json(['ffprobe','-v','error','-select_streams','v','-show_entries',
                      'stream=color_range:stream_disposition=attached_pic','-of','json',str(path)],
                     timeout=30,max_output=4096)
    streams=[row for row in result['streams'] if row.get('disposition',{}).get('attached_pic')==0]
    if before!=cut['source_fingerprint'] or _fingerprint(path)[0]!=before or len(streams)!=1:
        raise ValueError('Managed HDR source fingerprint or stream binding changed')
    value=streams[0].get('color_range')
    return value if value in {'pc','tv'} else None


async def prepare_hdr_managed_plan(workspace,plan_path,digest):
    from scripts.resolve_task_backend import _task_lock

    job,plan,receipt=load_job(workspace,plan_path,digest)
    with _task_lock(job):
        return await _prepare_hdr_managed_plan(job,plan,receipt,digest)


async def _prepare_hdr_managed_plan(job,plan,receipt,digest):
    basis=_inputs(job,plan,receipt,digest)
    source,sha=read_object_with_sha(Path(basis['source_inspection_path']))
    if sha!=basis['source_inspection_sha256']:
        raise ValueError('Managed HDR inspection changed before preparing')
    cuts=_managed_inputs(basis,source)
    existing=hdr_managed_plan_state(job,plan,receipt,digest)
    ranges={}
    for cut in cuts:
        if cut['source_path'] not in ranges:
            ranges[cut['source_path']]=await asyncio.to_thread(_fresh_colour_range,cut)
        cut['source_range']=ranges[cut['source_path']]
    if existing.get('hdr_managed_receipt_path'):
        current,_=read_object_with_sha(Path(existing['hdr_managed_receipt_path']))
        if current['cuts']==cuts:
            return existing
        raise ValueError('Managed HDR source range changed since preparation')
    recipes={cut['recipe'] for cut in cuts if cut['recipe'] in MANAGED_RECIPES and cut['source_range']=='pc'}
    outstanding=[cut['cut_index'] for cut in cuts if cut['recipe'] not in recipes or cut['source_range']!='pc']
    folder=Path(tempfile.mkdtemp(prefix='hdr-managed-technical-',dir=job))
    templates={}
    for profile in sorted(recipes):
        output=folder/(profile+'.drx')
        authored=await offline_drx('author_managed_hdr_candidate',{'profile':profile,'outputPath':str(output)})
        if (authored['outputPath']!=str(output) or authored['native_verified'] is not False
                or authored['exposure_stops']!=MANAGED_RECIPES[profile]):
            raise ValueError('Managed HDR recipe codec did not roundtrip')
        output.chmod(0o400)
        templates[profile]={'path':str(output),'sha256':hashlib.sha256(_read_regular(output,128*1024)).hexdigest()}
    if basis!=_inputs(job,plan,receipt,digest):
        raise ValueError('Managed HDR inspection changed before publication')
    value={**basis,'cuts':cuts,'templates':templates,'unverified_cuts':outstanding,'native_applied':False,
           'parent_project_writes':False,'format':MANAGED_FORMAT,'policy_revision':MANAGED_POLICY_REVISION,
           'project_scope':'independent_project_copy',
           'project_settings':MANAGED_HDR_SLOG3_PROBE_SETTINGS,
           'status':'managed_hdr_waiting_source_mapping' if outstanding else 'managed_hdr_plan_prepared'}
    output=folder/'operation.json'
    publish_json(output,value)
    _,sha=read_object_with_sha(output)
    publish_json(job/MANAGED_POINTER,{'receipt_path':str(output),'receipt_sha256':sha})
    return hdr_managed_plan_state(job,plan,receipt,digest)
