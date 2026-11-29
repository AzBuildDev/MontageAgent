"""Publish an existing styled SDR timeline as a resumable production task."""
import copy
import hashlib
import os
from pathlib import Path
import tempfile

from scripts.resolve_backend import canonical
from scripts.resolve_color_child_binding import JOB, _Files, _check_attachment_authority, _directory, _rows
from scripts.resolve_task_backend import CREATIVE_PENDING as PENDING, CREATIVE_SEAL as SEAL
from scripts.resolve_task_backend import OFFICIAL, PIN, _binding, _plan

KIND = 'creative_finishing'
PROOF = 'creative-delivery-inputs.json'
REVIEW = 'picture-check-creative.json'
POINTER = 'picture-check-current.json'
FILES = {PENDING, PROOF, REVIEW, POINTER, PIN, 'assembly-plan.json', 'resolve-receipt.json'}


def _need(ok, message):
    if not ok:
        raise ValueError('创意调色交付：'+message)


def _assembly_receipt(files, parent, parent_receipt, inputs):
    identity = parent_receipt['source_color_variant']['parent_job_id']
    _need(JOB.fullmatch(identity), '缺少原组装任务身份。')
    plan_digest = inputs['plan_sha256']
    directory = _directory(parent.parent/identity)
    receipt = files.obj(directory/'resolve-receipt.json',directory)
    _need(receipt['working_timeline']['id']==inputs['grade_inputs']['preserved_assembly_id']
          and receipt['openmontage_plan_sha256']==plan_digest
          and receipt['shots']==parent_receipt['shots'],'原组装收据与任务范围不符。')
    return receipt


def _receipt(parent, job, parent_receipt, assembly_receipt, inputs):
    receipt = copy.deepcopy(parent_receipt)
    snapshot = inputs['styled_timeline']
    rows = _rows(snapshot)
    original = _rows(inputs['technical_timeline'])
    before = receipt['timeline_items']
    keys = ('name', 'start', 'end', 'duration')
    assembled = assembly_receipt['timeline_items']
    _need(len(before) == len(rows) == len(original) == len(assembled), '调色副本镜头数量变化。')
    mapping = {}
    clock_mapping = {}
    for item, old, new, assembly in zip(before, original, rows, assembled, strict=True):
        _need(item['id'] == old['timeline_item_id']
              and all(item[key] == old[key] == new[key] == assembly[key] for key in keys),
              '父级和创意副本的镜头范围变化。')
        mapping[item['id']] = new['timeline_item_id']
        clock_mapping[assembly['id']] = new['timeline_item_id']
    for key in ('picture_check_receipt', 'picture_preview', 'native_recovery', 'revision_parent'):
        receipt.pop(key, None)
    for key in ('native_source_ranges', 'frame_qc'):
        _need(receipt.get(key)==assembly_receipt.get(key),'继承的源时间与组装回执不符。')
        for entry in receipt.get(key, []):
            item = entry['timeline_item_id']
            entry['timeline_item_id'] = clock_mapping[item]
            projection = entry.get('source_clock', {}).get('native_getter_projection')
            if projection is not None:
                _need(projection['timeline_item_id'] == item, '父级逐镜源时间证明变化。')
                projection['timeline_item_id'] = clock_mapping[item]
    roles = inputs['roles']
    timelines = {row['id']:row for row in snapshot['timelines']}
    receipt.update(source_timeline=timelines[roles['parent']], working_timeline=timelines[roles['child']],
        timeline_items=[{'id':row['timeline_item_id'], **{key:row[key] for key in keys}} for row in rows],
        project_export=inputs['grade_inputs']['original_backup']['path'],
        editing_authorized=False, human_confirmation_required=True,
        source_clock_derivation={'method':'preserved_parent_duplicate_pending_fresh_child_export',
            'parent_job_id':parent.name,'timeline_item_map':mapping,'fresh_child_export_verified':False})
    receipt['source_color_variant'] = {'publication_kind':KIND, 'parent_job_id':parent.name,
        'operation_receipt_path':str(job/PROOF)}
    return receipt


def _picture(files, job, inputs):
    review_path = Path(inputs['picture_review']['path'])
    review = files.obj(review_path, job, inputs['picture_review']['sha256'])
    frames = inputs['after_frames']
    capture_path = Path(frames[0]['path']).parents[1]/'capture-1.json'
    capture = files.obj(capture_path, job)
    timeline = inputs['roles']['child']
    rows = _rows(inputs['styled_timeline'])
    candidates = capture['candidates']
    _need(capture['success'] is True and capture['timeline_id']==timeline
          and len(candidates)==len(rows) and len(frames)==3*len(rows), '终版采帧覆盖变化。')
    result = {'success':True,'status':'repaired_frames_verified','review_method':'flash_creative_comparison',
              'plan_sha256':inputs['plan_sha256'],'timeline_id':timeline,'candidate_count':len(rows),
              'source_color_review':'flash_creative_comparison','ai_report_path':str(review_path),'candidates':[]}
    for index,(candidate,row) in enumerate(zip(candidates,rows,strict=True)):
        item = row['timeline_item_id']
        samples = frames[index*3:index*3+3]
        _need(candidate['timeline_item_id']==item and len(candidate['frames'])==3
              and all(sample['cut_index']==index+1 and sample['record_frame']==frame['record_frame']
                      and sample['path']==frame['absolute_path'] and sample['sha256']==frame['bytes_sha256']
                      for sample,frame in zip(samples,candidate['frames'],strict=True)), '采样存在跨镜头或帧号差异。')
        result['candidates'].append({'timeline_item_id':item,
            'frames':[{'absolute_path':sample['path'],'record_frame':sample['record_frame']} for sample in samples],
            'frame_observations':review['observations'][index*3:index*3+3],
            'picture_repair':{'verification_status':'verified','status':'checked_no_change',
                'timeline_item_id':item,'duplicate_timeline_id':timeline,
                'transform_after':candidate['transform_before'],'crop_after':candidate['crop_before']}})
    return result


def _stage(path, raw):
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.creative-stage-') as stream:
        stream.write(raw)
        stream.flush()
        os.fchmod(stream.fileno(),0o400)
        os.fsync(stream.fileno())
        try:
            os.link(stream.name,path,follow_symlinks=False)
        except FileExistsError:
            _Files().read(path, root=path.parent, expected=hashlib.sha256(raw).hexdigest())


async def publish_creative_job(workspace, plan_path, digest):
    from scripts.openmontage_creative_review import bind_creative_delivery_inputs
    workspace = _directory(workspace)
    parent_plan, plan = _plan(workspace, plan_path, digest)
    parent = parent_plan.parent
    inputs = await bind_creative_delivery_inputs(workspace, parent_plan, digest)
    job = _directory(Path(inputs['picture_review']['path']).parent.parent)
    _need(job.parent==workspace/'work' and JOB.fullmatch(job.name) and job!=parent,'子任务位置或身份有误。')
    _check_attachment_authority(workspace,job,digest,None)
    files = _Files()
    parent_receipt = files.obj(parent/'resolve-receipt.json',parent)
    _need(parent_receipt['source_color_variant'].get('technical_baseline') is True
          and parent_receipt['working_timeline']['id']==inputs['roles']['parent'], '父级技术基线变化。')
    assembly_receipt = _assembly_receipt(files,parent,parent_receipt,inputs)
    picture = _picture(files,job,inputs)
    plan_sha = files.read(parent_plan,root=parent)
    plan_raw = parent_plan.read_bytes()
    _need(hashlib.sha256(plan_raw).hexdigest()==plan_sha,'父级计划变化。')
    inputs['anchors'].update(files.hashes)
    inputs['origin_plan_path'] = str(parent_plan)
    identity = {'kind':KIND,'job_id':job.name,'plan_sha256':digest}
    receipt = _receipt(parent,job,parent_receipt,assembly_receipt,inputs)
    payloads = {PENDING:canonical(identity), PROOF:canonical(inputs), REVIEW:canonical(picture),
        POINTER:canonical({'plan_sha256':digest,'receipt_path':str(job/REVIEW)}),
        PIN:canonical(_binding(job/'assembly-plan.json',digest,OFFICIAL)),
        'assembly-plan.json':plan_raw,'resolve-receipt.json':canonical(receipt)}
    _stage(job/PENDING,payloads[PENDING])
    for name,raw in payloads.items():
        if name!=PENDING:
            _stage(job/name,raw)
    files.finish()
    _check_attachment_authority(workspace,job,digest,None)
    seal = {**identity,'file_sha256':{name:hashlib.sha256(raw).hexdigest() for name,raw in payloads.items()}}
    _verify(workspace,job,plan,digest,receipt,seal)
    _check_attachment_authority(workspace,job,digest,None)
    _stage(job/SEAL,canonical(seal))
    return {'status':'creative_delivery_published','job_id':job.name,'plan_path':str(job/'assembly-plan.json'),
            'plan_sha256':digest,'timeline_id':inputs['roles']['child']}


def _verify(workspace,job,plan,digest,receipt,seal):
    files = _Files()
    identity = {'kind':KIND,'job_id':job.name,'plan_sha256':digest}
    _need(job.parent==workspace/'work' and JOB.fullmatch(job.name)
          and {k:v for k,v in seal.items() if k!='file_sha256'}==identity
          and set(seal.get('file_sha256',{}))==FILES,'任务尚未完成发布。')
    for name,sha in seal['file_sha256'].items():
        files.read(job/name,root=job,expected=sha)
    _need(files.obj(job/PENDING,job)==identity and files.obj(job/'assembly-plan.json',job)==plan
          and files.obj(job/PIN,job)==_binding(job/'assembly-plan.json',digest,OFFICIAL)
          and files.obj(job/'resolve-receipt.json',job)==receipt,'任务计划或回执变化。')
    inputs = files.obj(job/PROOF,job)
    origin = Path(inputs['origin_plan_path'])
    parent = _directory(origin.parent)
    _need(origin.name=='assembly-plan.json' and parent.parent==job.parent and parent!=job
          and inputs['plan_sha256']==digest and inputs['format']=='openmontage-creative-delivery-inputs-1'
          and files.hashes[str(job/'assembly-plan.json')]==inputs['anchors'][str(origin)],'父级计划身份有误。')
    for name,sha in inputs['anchors'].items():
        path = Path(name)
        files.read(path,root=workspace/'work',expected=sha,large_artifact=path.suffix=='.drp',
                   native_artifact=path.suffix.lower() in {'.png','.drx','.drp','.fcpxml'})
    old = files.obj(parent/'resolve-receipt.json',parent)
    assembled = _assembly_receipt(files,parent,old,inputs)
    _need(receipt==_receipt(parent,job,old,assembled,inputs) and files.obj(job/REVIEW,job)==_picture(files,job,inputs)
          and files.obj(job/POINTER,job)=={'plan_sha256':digest,'receipt_path':str(job/REVIEW)},
          '制作回执与已图检副本不一致。')
    files.finish()
    snapshot = inputs['styled_timeline']
    return {'format':'montage-completed-color-child-binding-1','job_id':job.name,'plan':plan,'receipt':receipt,
            'context':snapshot['context'],'baseline':snapshot,'source_baseline':inputs['technical_timeline'],
            'registered_timeline_ids':inputs['roles'],'preserved_assembly_id':inputs['grade_inputs']['preserved_assembly_id'],
            'grade_inputs':inputs['grade_inputs'],'sources':{shot['source_path']:shot['source_sha256'] for shot in plan['shots']},
            'anchors':files.hashes,'visual_verified':False,'current_live_verified':False,'write_authorized':False}


def validate_creative_job(workspace,job,plan,digest,receipt):
    workspace = _directory(workspace)
    job = _directory(job)
    files = _Files()
    seal = files.obj(job/SEAL,job)
    result = _verify(workspace,job,plan,digest,receipt,seal)
    files.finish()
    result['anchors'].update(files.hashes)
    return result
