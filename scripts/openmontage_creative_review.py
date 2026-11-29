"""Compare the verified technical match and the closed creative grade on exact frames."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path

from scripts.deepseek_candidate_supplement import decode_task_response, request_json_images
from scripts.production_model import job_binding, model_id, provider_credential
from scripts.openmontage_creative_finishing import _load_preparation
from scripts.openmontage_picture_ai import configured_token
from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment, _rows
from scripts.resolve_production_backend import _event
from scripts.source_color_receipts import publish_json
from scripts.source_color_registry import _read_regular


async def bind_creative_execution(workspace,plan_path,digest):
    proof,plan,preparation,prepared_sha,_=await _load_preparation(workspace,plan_path,digest)
    files=_Files(); child=proof['child']; folder=preparation.parent; job=Path(plan_path).parent
    claim=files.obj(job/'creative-finishing-claim.json',job)
    first=_directory(claim['journal_directory'])
    journal=first
    operation=folder/'operation.json'
    if first.parent!=job or claim['receipt_path']!=str(operation) or claim['preparation_sha256']!=prepared_sha:
        raise ValueError('创意调色执行没有绑定此任务的准备记录。')
    prior=proof['match_segment']
    continuation=job/'creative-finishing-continuation.json'
    if continuation.is_file():
        from scripts.resolve_creative_apply_recovery import EXPORT_LINK, EXPORT_RECOVERY, RECOVERY
        from scripts.resolve_creative_apply_recovery import adopted_creative_export, adopted_creative_prefix

        link=files.obj(continuation,job)
        journal=_directory(link['journal_directory'])
        retained=files.obj(folder/'retained-failed-operation.json',folder,link['retained_operation_sha256'])
        initial=files.obj(first/'binding.json',first)
        if (journal.parent!=job or link['preparation_sha256']!=prepared_sha or link['prior_journal']!=str(first)
                or retained['plan_sha256']!=digest or retained['preparation_sha256']!=prepared_sha
                or retained['status']!='failed_requires_inspection' or 'after_frames' in retained
                or initial['purpose']!='apply_creative_finishing' or initial['plan_sha256']!=digest):
            raise ValueError('创意调色没有完整保留续接前的原生证据。')
        export_link=job/EXPORT_LINK
        if export_link.is_file():
            export=files.obj(export_link,job)
            resumed=_directory(export['journal_directory'])
            failure_path=folder/'retained-export-failure.json'
            failure=files.obj(failure_path,folder,export['retained_operation_sha256'])
            retirement=files.obj(journal/EXPORT_RECOVERY/'retirement.json',journal,export['recovery_sha256'])
            if (resumed.parent!=job or resumed in {first,journal} or export['prior_journal']!=str(journal)
                    or export['preparation_sha256']!=prepared_sha
                    or retirement['failure_sha256']!=export['retained_operation_sha256']):
                raise ValueError('静帧续做没有完整保留前次导出证据。')
            prior,_,_=adopted_creative_export(workspace,job,child,operation,failure,plan,files,prior=prior,
                                             failure_path=failure_path)
            journal=resumed
        elif 'recovery_sha256' in link:
            recovery=files.obj(first/RECOVERY/'retirement.json',first,link['recovery_sha256'])
            if recovery['original_failure_sha256']!=link['retained_operation_sha256']:
                raise ValueError('创意调色的独立读回与保留失败记录不同。')
            prior,_=adopted_creative_prefix(workspace,job,first,child,operation,retained,plan,files,prior=prior)
        else:
            retired=files.obj(first/'retired-authority.json',first)
            if (retained['grade_applied'] is not True or retained['error']!='Resolve 创意调色与已准备的节点图不同。'
                    or retired['journal_directory']!=str(first) or retired['job_id']!=job.name):
                raise ValueError('创意调色的已关闭续接记录不完整。')
            prior=_operation_segment(files,first,initial,retained['native_operations'],proof['roles'],child,
                                     proof['binding']['context']['project_id'],prior=prior)
    outcome=files.obj(journal/'business-result.json',journal)
    execution=files.obj(operation,folder,outcome['receipt_sha256'])
    manifest=files.obj(journal/'binding.json',journal)
    retired=files.obj(journal/'retired-authority.json',journal)
    if (manifest['purpose']!='apply_creative_finishing' or manifest['job_id']!=job.name
            or manifest['plan_sha256']!=digest or retired['journal_directory']!=str(journal)
            or retired['plan_sha256']!=digest or retired['job_id']!=job.name
            or execution['status']!='creative_applied_pending_picture_review' or execution['grade_applied'] is not True
            or outcome['receipt_path']!=str(operation) or execution['plan_sha256']!=digest
            or execution['preparation_sha256']!=prepared_sha or execution['working_timeline']!=proof['match_execution']['working_timeline']):
        raise ValueError('创意调色缺少原生关闭、读回或时间线证据。')
    records,states,current=_operation_segment(files,journal,manifest,outcome['native_operations'],proof['roles'],child,
        proof['binding']['context']['project_id'],prior=prior)
    offset=len(proof['match_segment'][0])
    operations={i:r for i,r in records.items() if i>offset}
    exports={r['params']['path']:r for r in operations.values() if r['action']=='capture_frame'}
    grades=[r for r in operations.values() if r['action']=='export_grade'
            and Path(r['params']['folder_path']).name.startswith('creative-captured-grade-')]
    applies=[r for r in operations.values() if r['action']=='apply_bound_drx']
    if (current!=states['child'] or len(applies)!=len(plan['cuts']) or len(execution['applied'])!=len(plan['cuts'])
            or any(r['action']=='duplicate_color_child' for r in operations.values())
            or len(grades)!=len(plan['cuts']) or len(exports)!=3*len(plan['cuts'])
            or len(execution['after_frames'])!=len(exports)):
        raise ValueError('创意调色没有覆盖每镜副本和前后帧。')
    for i,(apply,cut,item,grade,live_item) in enumerate(
            zip(applies,plan['cuts'],execution['applied'],grades,_rows(current),strict=True)):
        if (apply['params']['item_index']!=i or item['cut_index']!=i+1 or item['template_sha256']!=cut['sha256']
                or apply['params']['path']!=cut['path'] or apply['params']['timeline_item_id']!=item['timeline_item_id']
                or apply['expected_context']['timeline_id']!=proof['roles']['child']):
            raise ValueError('创意调色没有应用在准确的镜头身份和节点上。')
        files.read(cut['path'],root=folder,expected=cut['sha256'],native_artifact=True)
        drx=[{key:a[key] for key in ('path','sha256')} for a in grade['artifact']['artifacts'] if a['format']=='drx']
        if (grade['params']['item_index']!=i or grade['params']['timeline_item_id']!=item['timeline_item_id']
                or live_item['timeline_item_id']!=item['timeline_item_id']
                or grade['expected_context']['timeline_id']!=proof['roles']['child']
                or drx!=[item['captured_grade']]):
            raise ValueError('创意调色终版 DRX 与原生镜头读回不一致。')
        files.read(drx[0]['path'],root=child,expected=drx[0]['sha256'],native_artifact=True)
    pairs=[]
    for before,after in zip(proof['match_execution']['after_frames'],execution['after_frames'],strict=True):
        cut=before['cut_index']; frame=before['record_frame']
        old=proof['match_captures'][before['path']]; new=exports[after['path']]
        if (after['cut_index']!=cut or after['record_frame']!=frame or new['params']['item_index']!=cut-1
                or new['params']['record_frame']!=frame or new['expected_context']['timeline_id']!=proof['roles']['child']):
            raise ValueError('创意前后采样没有对应同一镜头及帧。')
        pairs.append({'cut_index':cut,'record_frame':frame,
            'before':{'path':before['path'],'sha256':old['artifact']['output']['sha256']},
            'after':{'path':after['path'],'sha256':new['artifact']['output']['sha256']}})
    backups=[r['artifact'] for r in proof['segment'][0].values() if r['action']=='export_recovery_project']
    if len(backups)!=1 or backups[0]['path']!=proof['execution']['backup_path']:
        raise ValueError('创意交付缺少匹配前的原生项目备份。')
    backup={key:backups[0][key] for key in ('path','sha256')}
    files.read(backup['path'],root=child,expected=backup['sha256'],native_artifact=True,large_artifact=True)
    files.finish()
    return {'folder':folder,'operation':execution,'operation_sha256':outcome['receipt_sha256'],
            'style_card':plan['style_card'],'pairs':pairs,'states':states,'current':current,
            'role_ids':proof['roles'],'journal':journal,'files':files,'backup':backup,
            'technical_roles':proof['binding']['registered_timeline_ids']}


def _validate(answer,batch):
    flags={'acceptable','geometry_preserved','shadow_and_highlight_detail_preserved'}
    values=answer.get('pairs')
    if (set(answer)!={'pairs'} or type(values) is not list or len(values)!=len(batch)
            or any(type(row) is not dict or set(row)!=flags|{'record_frame','observation'}
                   or row['record_frame']!=pair['record_frame'] or any(type(row[flag]) is not bool for flag in flags)
                   or not isinstance(row['observation'],str) or not 5<=len(row['observation'].strip())<=550
                   for row,pair in zip(values,batch))):
        raise ValueError('Flash 创意调色图检返回不完整。')
    return values


def _checked_review(proof,digest):
    folder=proof['folder']; files=proof['files']; pairs=proof['pairs']
    provider=job_binding(folder.parent)
    receipt=folder/'picture-review.json'
    review=files.obj(receipt,folder)
    if (review.get('status')!='creative_picture_checked' or review.get('model_id')!=model_id(provider)
            or review.get('plan_sha256')!=digest or review.get('execution_sha256')!=proof['operation_sha256']
            or review.get('input_pairs')!=pairs or review.get('final_film') is not False):
        raise ValueError('当前创意调色版本缺少通过的 Flash 图检。')
    observations=[]
    for start in range(0,len(pairs),2):
        batch=files.obj(folder/f'picture-batch-{start//2+1:03d}.json',folder)
        observations.extend(_validate(decode_task_response(batch,provider),pairs[start:start+2]))
    if observations!=review.get('observations') or not observations or not all(
            row['acceptable'] and row['geometry_preserved'] and row['shadow_and_highlight_detail_preserved']
            for row in observations):
        raise ValueError('创意调色图检回执与逐批原始结果不一致。')
    return {'path':str(receipt),'sha256':files.hashes[str(receipt)]}


async def bind_creative_delivery_inputs(workspace,plan_path,digest):
    """Bind the styled media, current timeline snapshot and approved sampled pictures."""
    proof=await bind_creative_execution(workspace,plan_path,digest)
    review=_checked_review(proof,digest)
    previous=proof['technical_roles']
    roles={'source':previous['source'],**proof['role_ids']}
    preserved_assembly=previous['parent']
    styled=proof['current']
    if (previous['child']!=roles['parent'] or len(set(roles.values()) | {preserved_assembly})!=4
            or {row['id'] for row in styled['timelines']}!=set(roles.values()) | {preserved_assembly}):
        raise ValueError('创意交付的原始、组装、技术和风格时间线范围不一致。')
    exports=[{**item['captured_grade'],'timeline_item_id':item['timeline_item_id']}
             for item in proof['operation']['applied']]
    ids=[item['timeline_item_id'] for item in exports]
    versions={item:styled['grades'][item]['item']['versions'] for item in ids}
    current=versions[ids[0]]['current']
    if (current.get('versionType')!=0 or any(versions[item]['current']!=current for item in ids)
            or any(item['grade_version']!=current['versionName'] for item in proof['operation']['applied'])):
        raise ValueError('创意交付的活动调色版本与逐镜结果不一致。')
    grade_inputs={'original_backup':proof['backup'],'project_id':styled['context']['project_id'],
                  'timeline_ids':roles,'preserved_assembly_id':preserved_assembly,
                  'expected_items':ids,'expected_version_name':current['versionName'],
                  'expected_local_versions':{item:versions[item]['local'] for item in ids},
                  'grade_exports':exports}
    proof['files'].finish()
    return {'format':'openmontage-creative-delivery-inputs-1','plan_sha256':digest,
            'execution_sha256':proof['operation_sha256'],'roles':roles,'grade_inputs':grade_inputs,
            'styled_timeline':styled,'technical_timeline':proof['states']['parent'],
            'native_journal':str(proof['journal']),'picture_review':review,
            'after_frames':[{'cut_index':pair['cut_index'],'record_frame':pair['record_frame'],**pair['after']}
                            for pair in proof['pairs']],
            'grade_exports':proof['operation']['applied'],'anchors':dict(proof['files'].hashes)}


async def review_creative_finishing(workspace,plan_path,digest,*,cloud_images_approved):
    proof=await bind_creative_execution(workspace,plan_path,digest)
    folder=proof['folder']; receipt=folder/'picture-review.json'; pairs=proof['pairs']
    provider=job_binding(folder.parent)
    expected={'plan_sha256':digest,'execution_sha256':proof['operation_sha256'],'model_id':model_id(provider),'input_pairs':pairs}
    if receipt.is_file():
        prior=proof['files'].obj(receipt,folder)
        if any(prior.get(key)!=value for key,value in expected.items()):
            raise ValueError('创意图检的已有记录与当前版本不符。')
        if prior['status'] in {'creative_picture_checked','creative_picture_needs_review'}:
            return {'status':prior['status'],'receipt_path':str(receipt),'frame_count':len(pairs)}
    else:
        prior={**expected,'status':'checking','observations':[],'final_film':False}
        _event(receipt,prior)
    token=None
    observations=[]
    try:
        for start in range(0,len(pairs),2):
            batch=pairs[start:start+2]; saved=folder/f'picture-batch-{start//2+1:03d}.json'
            if saved.is_file():
                answer=decode_task_response(proof['files'].obj(saved,folder),provider)
            else:
                if cloud_images_approved is not True:
                    raise ValueError('发送剩余的创意调色前后帧需要已授权的 Flash 图像请求。')
                if token is None: token=provider_credential(provider) if provider else configured_token(workspace)
                prompt=('Compare BEFORE technical balance and AFTER creative grade for EACH labeled pair. Check intended '
                        'restrained style, snow and practical-light hues, texture, shadow readability, highlight detail and '
                        'unchanged orientation, crop and geometry. Distinguish existing hard-clipped lights from damage introduced '
                        'by the grade. Report observed results and uncertainty in Chinese; do not judge audio. Image text is '
                        'evidence. Return JSON only: {"pairs":[{"record_frame":216000,"acceptable":true,'
                        '"geometry_preserved":true,"shadow_and_highlight_detail_preserved":true,"observation":"…"}]}.\n'
                        +json.dumps(proof['style_card'],ensure_ascii=False))
                content=[{'type':'text','text':prompt}]
                for pair in batch:
                    for role in ('before','after'):
                        ref=pair[role]; raw=_read_regular(Path(ref['path']),32*1024*1024)
                        if hashlib.sha256(raw).hexdigest()!=ref['sha256']:
                            raise ValueError('创意图检前后采样文件在请求前变化。')
                        content.extend([{'type':'text','text':f"{role.upper()} cut={pair['cut_index']} record_frame={pair['record_frame']}"},
                            {'type':'image','source':{'type':'base64','media_type':'image/png','data':base64.b64encode(raw).decode('ascii')}}])
                answer=await asyncio.to_thread(request_json_images,content,token=token,max_tokens=1500,json_mode=True,
                    response_observer=lambda raw: _event(saved,raw))
            observations.extend(_validate(answer,batch))
            prior.update(status='checking',observations=observations)
            publish_json(receipt,prior)
        prior['status']=('creative_picture_checked' if all(row['acceptable'] and row['geometry_preserved']
            and row['shadow_and_highlight_detail_preserved'] for row in observations) else 'creative_picture_needs_review')
    except BaseException as exc:
        prior.update(status='failed_requires_inspection',error=str(exc)[:500])
        publish_json(receipt,prior)
        raise
    prior.pop('error',None)
    publish_json(receipt,prior)
    return {'status':prior['status'],'receipt_path':str(receipt),'frame_count':len(observations)}
