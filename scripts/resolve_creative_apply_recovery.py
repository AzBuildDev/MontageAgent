"""Reconcile an acknowledged-by-readback creative apply without replay."""
from __future__ import annotations

import copy
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid

from scripts.resolve_balance_save_recovery import DIGEST, JOB, SNAPSHOT, UNKNOWN, _assert_exact_snapshot
from scripts.resolve_capture_recovery import preserve_and_retire_authority_pair
from scripts.resolve_color_apply_backend import _video_rows
from scripts.resolve_color_checkpoint import _Inputs, _archive, _one, _table, _text, _xml
from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, DELIVERY_RETIREMENT_BLOCKER, OFFICIAL_NATIVE_SESSION
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_task_backend import OFFICIAL

RECOVERY = 'creative-apply-recovery'
JOURNAL = re.compile(r'native-official-creative-finishing-[0-9a-f]{32}')


def _need(ok, message):
    if not ok:
        raise ValueError('创意调色续做：' + message)


def _files_for_case(workspace, path, digest, files):
    job = path.parent
    _need(path == workspace/'work'/job.name/'assembly-plan.json' and JOB.fullmatch(job.name)
          and not os.path.lexists(job/'creative-finishing-continuation.json'), '原创意任务范围无效或已续做')
    claim = files.obj(job/'creative-finishing-claim.json', job)
    journal = _directory(claim['journal_directory'])
    operation = Path(claim['receipt_path'])
    child = operation.parents[1]
    _need(journal.parent == job and JOURNAL.fullmatch(journal.name) and child.parent == job.parent
          and JOB.fullmatch(child.name) and child != job and operation == child/'creative-finishing/operation.json',
          '原生会话或创意副本路径不符')
    failure = files.obj(operation, child)
    preparation = files.obj(operation.with_name('preparation.json'), child, claim['preparation_sha256'])
    _validate_failure(failure, operation, digest, claim['preparation_sha256'])
    _need(preparation['plan_sha256'] == digest and preparation['job_id'] == job.name
          and preparation['status'] == 'creative_prepared', '创意方案绑定不符')
    return journal, child, operation, failure, preparation


def pending_creative_apply(workspace, plan_path, digest):
    """Identify the exact recoverable write without contacting Resolve."""
    workspace, path = Path(workspace), Path(plan_path)
    if (not isinstance(digest,str) or not DIGEST.fullmatch(digest)
            or os.path.lexists(workspace/'work'/DELIVERY_RETIREMENT_BLOCKER)):
        return None
    try:
        files=_Files()
        journal,_,operation,failure,_=_files_for_case(workspace,path,digest,files)
        prefix=f"operation-{failure['native_operations']:04d}"
        if (journal/RECOVERY/'retirement.json').is_file():
            retired=files.obj(journal/RECOVERY/'retirement.json',journal)
            if (retired['original_failure_sha256']==files.hashes[str(operation)]
                    and not any(os.path.lexists(workspace/'work'/name) for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION))):
                return 'retired'
            return None
        prepared=files.obj(journal/(prefix+'.prepared.json'),journal)
        if ((prepared['tool'],prepared['action'])!=('timeline_item_color','apply_bound_drx')
                or files.obj(journal/(prefix+'.unknown.json'),journal)!=UNKNOWN):
            return None
        _authorities(files,workspace,journal,prepared)
        return 'active'
    except (OSError,KeyError,ValueError,TypeError,AttributeError):
        return None


def _validate_failure(failure, operation, digest, preparation_sha):
    _need(failure['status'] == 'failed_requires_inspection' and failure['plan_sha256'] == digest
          and failure['preparation_sha256'] == preparation_sha and failure['receipt_path'] == str(operation)
          and failure['visual_verified'] is False and failure['grade_applied'] is bool(failure['applied'])
          and type(failure['native_operations']) is int and 2 <= failure['native_operations'] <= 512
          and 'after_frames' not in failure, '现有创意回执没有停在可恢复的应用阶段')


def _pending_record(files, job, journal, child, operation, failure, preparation, *, prior=None):
    binding = files.obj(journal/'binding.json', journal)
    plan_path = job/'assembly-plan.json'
    receipt = files.obj(job/'resolve-receipt.json', job)
    _need(binding['purpose'] == 'apply_creative_finishing' and binding['job_id'] == job.name
          and binding['plan_path'] == str(plan_path) and binding['plan_sha256'] == failure['plan_sha256']
          and binding['backend'] == OFFICIAL and binding['official_binary_sha256'] == _sha(OFFICIAL_BINARY),
          '未完成写入不属于当前创意会话')
    count = failure['native_operations']
    prefix = f'operation-{count:04d}'
    tail = tuple(prefix + f'.{kind}.json' for kind in ('prepared', 'dispatched', 'unknown'))
    roles = {'parent':receipt['working_timeline']['id'], 'child':failure['working_timeline']['id']}
    context = {'project_id':receipt['project']['id'], 'timeline_id':roles['child']}
    records, states, before = _operation_segment(files,journal,binding,count-1,roles,child,context['project_id'],
                                                  prior=prior,pending_tail=tail)
    prepared, dispatched, unknown = (files.obj(journal/name,journal) for name in tail)
    params = prepared['params']
    index = len(failure['applied'])
    _need(index < len(preparation['cuts']) and params.get('item_index') == index,
          '未决写入不是下一镜创意应用')
    cut = preparation['cuts'][index]
    source = _video_rows(before)[index]
    expected_params = {'track_type':'video','track_index':1,'item_index':index,'timeline_item_id':source['timeline_item_id'],
        'media_pool_item_id':source['media_pool_item_id'],'path':cut['path'],'expected_nodes':cut['node_count'],
        'expected_version':{'versionType':0,'versionName':'Montage SDR Creative '+child.name[-12:]}}
    _, _, template = compile_production_action('timeline_item_color','apply_bound_drx',expected_params,context,preflight=before)
    _need(unknown == UNKNOWN and prepared['operation_id'] == prefix and
          (prepared['tool'],prepared['action']) == ('timeline_item_color','apply_bound_drx')
          and params == expected_params and prepared['expected_context'] == before['context'] == context
          and prepared['template_sha256'] == template and prepared['preflight'] == before == states['child']
          and all(prepared.get(k)==v for k,v in binding.items())
          and {k:v for k,v in dispatched.items() if k!='dispatched_at'} == prepared,
          '未决创意应用与已核验的位置、版本或模板不符')
    offset = len(prior[0]) if prior else 0
    creative = list(records.values())[offset:]
    applies = [row for row in creative if row['action']=='apply_bound_drx']
    duplicated = [row for row in creative if row['action']=='duplicate_color_child']
    _need(not duplicated and len(applies) == index and not any(row['action'] in {'capture_frame','save'} for row in creative),
          '原会话已经超出可续做的创意应用阶段')
    for cut_index,(apply,cut_info,observed) in enumerate(zip(applies,preparation['cuts'][:index],failure['applied'],strict=True)):
        pin = apply['params']
        _need(pin['item_index']==cut_index and pin['path']==cut_info['path'] and apply['expected_context']==context
              and observed=={'cut_index':cut_index+1,'timeline_item_id':pin['timeline_item_id'],
                              'grade_version':pin['expected_version']['versionName'],'template_sha256':cut_info['sha256']},
              '保留的应用流水没有按镜头绑定原模板')
    files.read(cut['path'],root=operation.parent,expected=cut['sha256'],native_artifact=True)
    return (records, states, before), prepared


def _readback_transition(before, after, params):
    item = params['timeline_item_id']
    graph = after['grades'][item]['item']['node_graph']
    expected = copy.deepcopy(before)
    expected['grades'][item]['item']['node_graph'] = graph
    _need(after == expected and before != after and before['rendering'] is False
          and graph['num_nodes'] == params['expected_nodes']
          and after['grades'][item]['item']['versions']['current'] == params['expected_version'],
          '现场没有读回唯一指定镜头的已应用创意节点')


def _verify_archive(workspace, archive, snapshot, preparation, last_index):
    from scripts.openmontage_creative_finishing import _creative_roundtrip, _graph
    from scripts.openmontage_style import NO_TEXTURE, SUBTLE_GRAIN, verify_texture_node

    files = _Inputs(workspace)
    context = snapshot['context']
    native = _archive(files,archive['path'],archive['sha256'],context['project_id'])
    clips = native[context['timeline_id']]['clips']
    _need([clip.attrib['DbId'] for clip in clips] == [row['timeline_item_id'] for row in _video_rows(snapshot)],
          '独立项目文件的镜头身份或顺序不一致')
    reader = Path(__file__).with_name('native_gain_body_read.mjs')
    for index,(clip,cut) in enumerate(zip(clips,preparation['cuts'],strict=True)):
        _, versions, selection = _table(_one(clip,'pLmVerTable'))
        current = versions[selection]
        item = snapshot['grades'][clip.attrib['DbId']]['item']
        chosen = cut if index <= last_index else cut['base']
        _need(_text(current,'Name') == item['versions']['current']['versionName']
              and [_text(version,'Name') for version in versions] == item['versions']['local'],
              '独立导出的本地调色版本与 Resolve 读回不符')
        template = _one(_xml(files.read(chosen['path'],chosen['sha256'],128*1024)),'pClipFullVer')[0]
        payload = json.dumps([_text(current,'Body'),_text(template,'Body')]).encode()
        parsed = subprocess.run(['node',str(reader)],input=payload,capture_output=True,check=True,timeout=30)
        _need(len(parsed.stdout) <= 4*1024*1024,'原生图读回超过预期大小')
        live, wanted = json.loads(parsed.stdout)
        _need(_creative_roundtrip(_graph(live),_graph(wanted),preparation['nodes'] if index<=last_index else []),
              '独立导出的节点、连接或参数与原创意预案不一致')
        texture = preparation.get('texture_policy', NO_TEXTURE)
        if index <= last_index and texture == SUBTLE_GRAIN:
            verify_texture_node(live['nodes'][-1],texture)
    files.finish()


def _authorities(files, workspace, journal, prepared):
    work = workspace/'work'
    active, session = (files.obj(work/name,work) for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION))
    _need(all(row['journal_directory']==str(journal) and row['job_id']==prepared['job_id']
              and row['plan_sha256']==prepared['plan_sha256'] for row in (active,session))
          and active['operation_id']==prepared['operation_id'] and active['expected_context']==prepared['expected_context']
          and type(session['owner_pid']) is int and session['owner_pid']>0, '存在另一个仍待确认的 Resolve 写入')
    try:
        os.kill(session['owner_pid'],0)
    except ProcessLookupError:
        pass
    else:
        raise ValueError('创意调色续做：原 Resolve 客户端仍在运行')
    hashes = {'active':files.hashes[str(work/ACTIVE_NATIVE_WRITE)],'session':files.hashes[str(work/OFFICIAL_NATIVE_SESSION)]}
    closed=files.obj(journal/'unknown-client-close.json',journal)
    _need(closed['active_authority_sha256']==hashes['active'] and closed['session_authority_sha256']==hashes['session']
          and closed['client']['client_close_completed'] is True and closed['client']['parent_exit_observed'] is True
          and closed['operation_outcome']=='unknown' and closed['automatic_retry_allowed'] is False,
          '原生客户端或未完成写入未正确关闭')
    return hashes


async def retire_creative_apply(workspace, plan_path, digest):
    """Preserve an unknown apply and retire only its exact closed authority pair."""
    path = Path(plan_path)
    work = workspace/'work'
    with os.fdopen(os.open(work/'.resolve-internal-host.lock',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as lock:
        info=os.fstat(lock.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and info.st_nlink==1 and not info.st_mode&0o077,
              'Resolve 会话锁无效')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        _need(not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER),'另有在途的原生权限封存')
        files=_Files()
        journal,child,operation,failure,preparation=_files_for_case(workspace,path,digest,files)
        segment,prepared=_pending_record(files,path.parent,journal,child,operation,failure,preparation)
        hashes=_authorities(files,workspace,journal,prepared)
        before=segment[2];context=before['context']
        _, get_snapshot, _=compile_production_action('production','snapshot',SNAPSHOT,context)
        async with OfficialMCP() as client:
            current=await client._fixed_script(get_snapshot)
        _need(current['context']==context,'当前 Resolve 时间线与原会话不符')
        after=current['value']
        _readback_transition(before,after,prepared['params'])
        folder=journal/RECOVERY
        folder.mkdir(mode=0o700,exist_ok=True)
        _directory(folder)
        _need(not os.path.lexists(folder/'retirement.json'),'原生权限已经封存或封存尚未结束')
        proof_directory=folder/('readback-'+uuid.uuid4().hex)
        proof_directory.mkdir(mode=0o700)
        backup=proof_directory/'CurrentCreative.drp'
        target={'name':after['project']['name'],'path':str(backup),'expected_project_id':context['project_id']}
        _, export, _=compile_production_action('project_manager','export_recovery_project',target,context,preflight=after)
        async with OfficialMCP() as client:
            response=await client._fixed_script(export)
        _need(response=={'context':context,'value':{'success':True,'project_id':context['project_id'],'with_stills_and_luts':True}},
              'Resolve 独立项目导出没有返回预期回执')
        await _assert_exact_snapshot(get_snapshot,current)
        artifact={'path':str(backup),'sha256':_sha(backup)}
        _verify_archive(workspace,artifact,after,preparation,prepared['params']['item_index'])
        files.finish()
        observed=proof_directory/'readback.json'
        _event(observed,{'snapshot':after,'checkpoint':artifact})
        _event(folder/'retirement.json',{'status':'exact_creative_readback_preserved','replayed':False,
            'operation_id':prepared['operation_id'],'job_id':path.parent.name,'plan_sha256':digest,
            'original_failure_sha256':files.hashes[str(operation)],'original_authorities':hashes,
            'readback_path':str(observed),'readback_sha256':_sha(observed)})
        preserve_and_retire_authority_pair(work/ACTIVE_NATIVE_WRITE,work/OFFICIAL_NATIVE_SESSION,folder,hashes)


def adopted_creative_prefix(workspace, job, journal, child, operation, failure, preparation, files, *, prior):
    """Re-verify the retired proof and add only the reconciled record in memory."""
    folder=journal/RECOVERY
    retirement=files.obj(folder/'retirement.json',journal)
    _need(retirement['status']=='exact_creative_readback_preserved' and retirement['replayed'] is False
          and retirement['job_id']==job.name and retirement['plan_sha256']==failure['plan_sha256'],
          '独立应用回执不属于本任务')
    for label,name in (('active','original-active-authority.json'),('session','original-session-authority.json')):
        marker=files.obj(folder/name,journal,retirement['original_authorities'][label])
        _need(marker['journal_directory']==str(journal) and marker['job_id']==job.name
              and marker['plan_sha256']==failure['plan_sha256'],'封存的原生会话不属于本任务')
        if label=='active':
            _need(marker['operation_id']==retirement['operation_id'],'封存的原生操作身份变化')
    segment,record=_pending_record(files,job,journal,child,operation,failure,preparation,prior=prior)
    _need(record['operation_id']==retirement['operation_id'],'封存的原生应用与当前未决操作不一致')
    readback=Path(retirement['readback_path'])
    _need(readback.name=='readback.json' and readback.parent.parent==folder
          and re.fullmatch(r'readback-[0-9a-f]{32}',readback.parent.name),'独立读回离开封存目录')
    observed=files.obj(readback,journal,retirement['readback_sha256'])
    records,states,before=segment
    after=observed['snapshot']; checkpoint=observed['checkpoint']
    _readback_transition(before,after,record['params'])
    _need(checkpoint['path']==str(readback.parent/'CurrentCreative.drp'),'独立项目文件离开封存目录')
    files.read(checkpoint['path'],root=journal,expected=checkpoint['sha256'],native_artifact=True)
    _verify_archive(workspace,checkpoint,after,preparation,record['params']['item_index'])
    records[len(records)+1]={**record,'status':'independently_reconciled','readback':after}
    return (records,{**states,'child':after},after), record['params']


EXPORT_RECOVERY = 'creative-export-recovery'
EXPORT_LINK = 'creative-finishing-export-continuation.json'


def _is_creative_export_script_failure(outcome):
    failure=outcome.get('failure',{})
    diagnostic=failure.get('diagnostic',{})
    error_hash=diagnostic.get('error_sha256')
    return (outcome.get('status')=='unknown' and outcome.get('automatic_retry_allowed') is False
            and failure.get('kind')=='official_protocol_error' and diagnostic.get('reason')=='official_script_error'
            and diagnostic.get('exception_type')=='ValueError' and isinstance(error_hash,str)
            and DIGEST.fullmatch(error_hash) is not None)


def _export_failure_basis(workspace, job, child, operation, failure, preparation, files, *, prior=None):
    """Bind a failed file export after the independently recovered apply."""
    claim=files.obj(job/'creative-finishing-claim.json',job)
    link=files.obj(job/'creative-finishing-continuation.json',job)
    first=_directory(claim['journal_directory'])
    journal=_directory(link['journal_directory'])
    _need(first.parent==journal.parent==job and JOURNAL.fullmatch(first.name) and JOURNAL.fullmatch(journal.name)
          and link['prior_journal']==str(first) and first!=journal and claim['receipt_path']==str(operation)
          and link['preparation_sha256']==claim['preparation_sha256'], '创意首次续做身份不符')
    retired=files.obj(first/RECOVERY/'retirement.json',first,link['recovery_sha256'])
    retained=files.obj(operation.with_name('retained-failed-operation.json'),child,link['retained_operation_sha256'])
    _need(retired['original_failure_sha256']==link['retained_operation_sha256'], '初次创意回执证据已变化')
    segment,_=adopted_creative_prefix(workspace,job,first,child,operation,retained,preparation,files,prior=prior)
    binding=files.obj(journal/'binding.json',journal)
    _validate_failure(failure,operation,retained['plan_sha256'],link['preparation_sha256'])
    resume_count=failure['native_operations']
    prefix=f'operation-{resume_count:04d}'
    tail=tuple(prefix+f'.{kind}.json' for kind in ('prepared','dispatched','unknown'))
    receipt=files.obj(job/'resolve-receipt.json',job)
    roles={'parent':receipt['working_timeline']['id'],'child':failure['working_timeline']['id']}
    records,states,before=_operation_segment(files,journal,binding,resume_count-1,roles,child,receipt['project']['id'],
                                            prior=segment,pending_tail=tail)
    prepared,dispatched,unknown=(files.obj(journal/name,journal) for name in tail)
    params=prepared['params']
    index=params['item_index']
    expected_folder=str(child/f'creative-final-grade-{index+1}')
    creative=list(records.values())[len(prior[0]) if prior else 0:]
    applied=[row for row in creative if row['action']=='apply_bound_drx']
    _need(binding['purpose']=='apply_creative_finishing' and binding['job_id']==job.name
          and binding['plan_sha256']==failure['plan_sha256'] and binding['official_binary_sha256']==_sha(OFFICIAL_BINARY)
          and _is_creative_export_script_failure(unknown) and prepared['operation_id']==prefix and index==0
          and (prepared['tool'],prepared['action'])==('gallery_stills','export_grade')
          and before==states['child'] and prepared['preflight']==before
          and prepared['expected_context']==before['context']
          and all(prepared.get(k)==v for k,v in binding.items())
          and {k:v for k,v in dispatched.items() if k!='dispatched_at'}==prepared
          and params['folder_path']==expected_folder and params['prefix']=='OriginalGrade'
          and params['timeline_item_id']==_video_rows(before)[index]['timeline_item_id']
          and not any(row['action'] in {'capture_frame','save'} or (row['action']=='export_grade'
                      and not Path(row['params']['folder_path']).name.startswith('creative-duplicate-grade-')) for row in creative)
          and len(applied)==len(failure['applied'])==len(preparation['cuts']), '未知导出不在所有创意镜头应用完成后')
    _,_,template=compile_production_action(prepared['tool'],prepared['action'],params,before['context'],preflight=before)
    _need(template==prepared['template_sha256'], '未完成的静帧导出脚本身份已变化')
    for cut_index,(row,evidence,cut) in enumerate(zip(applied,failure['applied'],preparation['cuts'],strict=True)):
        apply=row['params']
        _need(apply['item_index']==cut_index and apply['path']==cut['path']
              and evidence['timeline_item_id']==apply['timeline_item_id']
              and evidence['template_sha256']==cut['sha256'],'静帧导出前的创意流水或镜头发生变化')
    return (records,states,before), prepared, journal


def _export_case(workspace, plan_path, digest, files):
    path=Path(plan_path)
    job=path.parent
    _need(path==workspace/'work'/job.name/'assembly-plan.json' and JOB.fullmatch(job.name)
          and not os.path.lexists(job/EXPORT_LINK), '已有静帧续做或任务路径无效')
    claim=files.obj(job/'creative-finishing-claim.json',job)
    operation=Path(claim['receipt_path'])
    child=operation.parents[1]
    _need(child.parent==job.parent and JOB.fullmatch(child.name) and child!=job
          and operation==child/'creative-finishing/operation.json','静帧续做未绑定到独立创意副本')
    failure=files.obj(operation,child)
    _validate_failure(failure,operation,digest,claim['preparation_sha256'])
    preparation=files.obj(operation.with_name('preparation.json'),child,claim['preparation_sha256'])
    return job,child,operation,failure,preparation


def pending_creative_export(workspace, plan_path, digest):
    workspace=Path(workspace)
    if (not isinstance(digest,str) or not DIGEST.fullmatch(digest)
            or os.path.lexists(workspace/'work'/DELIVERY_RETIREMENT_BLOCKER)):
        return None
    try:
        files=_Files()
        job,child,operation,failure,preparation=_export_case(workspace,plan_path,digest,files)
        _,prepared,journal=_export_failure_basis(workspace,job,child,operation,failure,preparation,files)
        if list(_directory(prepared['params']['folder_path']).iterdir()):
            return None
        if (journal/EXPORT_RECOVERY/'retirement.json').is_file():
            retirement=files.obj(journal/EXPORT_RECOVERY/'retirement.json',journal)
            if (retirement['failure_sha256']==files.hashes[str(operation)]
                    and not any(os.path.lexists(workspace/'work'/name) for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION))):
                return 'retired'
            return None
        _authorities(files,workspace,journal,prepared)
        return 'active'
    except (OSError,KeyError,IndexError,ValueError,TypeError,AttributeError,subprocess.SubprocessError):
        return None


async def retire_creative_export(workspace, plan_path, digest):
    """Retire an empty temporary still export after exact unchanged readback."""
    work=workspace/'work'
    with os.fdopen(os.open(work/'.resolve-internal-host.lock',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as lock:
        info=os.fstat(lock.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and info.st_nlink==1 and not info.st_mode&0o077,
              'Resolve 会话锁无效')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        _need(not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER),'另有在途的原生权限封存')
        files=_Files()
        job,child,operation,failure,preparation=_export_case(workspace,plan_path,digest,files)
        segment,prepared,journal=_export_failure_basis(workspace,job,child,operation,failure,preparation,files)
        hashes=_authorities(files,workspace,journal,prepared)
        snapshot=segment[2]
        context=snapshot['context']
        _,getter,_=compile_production_action('production','snapshot',SNAPSHOT,context)
        expected={'context':context,'value':snapshot}
        first_folder=_directory(prepared['params']['folder_path'])
        _need(not list(first_folder.iterdir()),'原静帧导出目录保留了文件，不能作为空导出续做')
        await _assert_exact_snapshot(getter,expected)
        await _assert_exact_snapshot(getter,expected)
        folder=journal/EXPORT_RECOVERY
        folder.mkdir(mode=0o700,exist_ok=True)
        _directory(folder)
        _need(not os.path.lexists(folder/'retirement.json'),'原生静帧导出权限已经封存或封存尚未结束')
        backup=folder/f'CurrentCreative-{uuid.uuid4().hex}.drp'
        target={'name':snapshot['project']['name'],'path':str(backup),'expected_project_id':context['project_id']}
        _,export,_=compile_production_action('project_manager','export_recovery_project',target,context,preflight=snapshot)
        async with OfficialMCP() as client:
            response=await client._fixed_script(export)
        _need(response=={'context':context,'value':{'success':True,'project_id':context['project_id'],'with_stills_and_luts':True}},
              'Resolve 独立项目导出没有返回预期回执')
        await _assert_exact_snapshot(getter,expected)
        checkpoint={'path':str(backup),'sha256':_sha(backup)}
        _verify_archive(workspace,checkpoint,snapshot,preparation,len(preparation['cuts'])-1)
        files.finish()
        _need(not list(first_folder.iterdir()),'原静帧目录在原生读回期间改变')
        _event(folder/'snapshot.json',snapshot)
        _event(folder/'retirement.json',{'status':'closed_empty_creative_export','operation_id':prepared['operation_id'],
            'original_authorities':hashes,'job_id':job.name,'plan_sha256':digest,'retired_without_output':True,
            'failure_sha256':files.hashes[str(operation)],'snapshot_sha256':_sha(folder/'snapshot.json'),
            'checkpoint':checkpoint})
        preserve_and_retire_authority_pair(work/ACTIVE_NATIVE_WRITE,work/OFFICIAL_NATIVE_SESSION,folder,hashes)


def adopted_creative_export(workspace, job, child, operation, failure, preparation, files, *, prior, failure_path=None):
    segment,record,journal=_export_failure_basis(workspace,job,child,operation,failure,preparation,files,prior=prior)
    folder=journal/EXPORT_RECOVERY
    retired=files.obj(folder/'retirement.json',journal)
    snapshot=files.obj(folder/'snapshot.json',journal,retired['snapshot_sha256'])
    _need(retired['status']=='closed_empty_creative_export' and retired['operation_id']==record['operation_id']
          and retired['job_id']==job.name and retired['plan_sha256']==failure['plan_sha256']
          and retired['failure_sha256']==files.hashes[str(failure_path or operation)]
          and retired['retired_without_output'] is True and snapshot==segment[2]
          and not list(_directory(record['params']['folder_path']).iterdir()),'原静帧无输出证据或时间线读回变化')
    for label,name in (('active','original-active-authority.json'),('session','original-session-authority.json')):
        marker=files.obj(folder/name,journal,retired['original_authorities'][label])
        _need(marker['journal_directory']==str(journal) and marker['job_id']==job.name
              and marker['plan_sha256']==failure['plan_sha256'],'静帧的封存权限不属于当前任务')
        if label=='active':
            _need(marker['operation_id']==record['operation_id'] and marker['expected_context']==snapshot['context'],
                  '封存的静帧操作与核对记录不一致')
    checkpoint=retired['checkpoint']
    path=Path(checkpoint['path'])
    _need(path.parent==folder and re.fullmatch(r'CurrentCreative-[0-9a-f]{32}\.drp',path.name),
          '独立项目文件离开封存目录')
    files.read(path,root=journal,expected=checkpoint['sha256'],native_artifact=True,large_artifact=True)
    _verify_archive(workspace,checkpoint,snapshot,preparation,len(preparation['cuts'])-1)
    records,states,_=segment
    records[len(records)+1]={**record,'status':'closed_without_output','readback':snapshot}
    return (records,states,snapshot),journal,record['params']['folder_path']
