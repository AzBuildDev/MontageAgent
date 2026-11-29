"""Recover one bound exposure apply with independent project-export readback."""
import asyncio
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from scripts.openmontage_style import native_grade_content
from scripts.resolve_color_checkpoint import _Inputs, _archive, _compare_pairs, _one, _table, _text, _xml
from scripts.resolve_color_apply_backend import EMPTY_NATIVE_VERSION_REPLY, _video_rows
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION, DELIVERY_RETIREMENT_BLOCKER
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_task_backend import OFFICIAL, _read

RECOVERY = 'exposure-apply-recovery'
PREFIX = 'native-official-color-balance-revision-'
SNAPSHOT = dict.fromkeys(('full','inspection','view','source_color','grades','gallery'), True)


def _need(ok, message):
    if not ok:
        raise ValueError('曝光续做：' + message)


def pending_gain_recovery(workspace, plan_path, digest):
    """Project exact stopped-gain evidence for the workbench without native calls."""
    work = Path(workspace) / 'work'
    path = Path(plan_path)
    job = path.parent
    if (path.name != 'assembly-plan.json' or job.parent != work
            or not re.fullmatch(r'openmontage-app-[a-f0-9]{32}', job.name)
            or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)
            or os.path.lexists(work / DELIVERY_RETIREMENT_BLOCKER)
            or os.path.lexists(job / 'color-balance-gain-revision-continuation.json')):
        return None
    try:
        marker = _read(job / 'color-balance-gain-revision.json')
        journal = Path(marker['journal_directory'])
        operation = Path(marker['receipt_path'])
        if (job.resolve(strict=True) != job or journal.parent != job or journal.resolve(strict=True) != journal
                or not re.fullmatch(PREFIX + r'[a-f0-9]{32}', journal.name)
                or operation.parent.name != 'gain-revision' or operation.name != 'operation.json'
                or operation.parent.parent.parent != work or operation.resolve(strict=True) != operation):
            return None
        failure = _read(operation)
        if (failure.get('plan_sha256') != digest or failure.get('status') != 'failed_requires_inspection'
                or failure.get('grade_applied') is not False or failure.get('changed_cuts') != []):
            return None
        active_path = work / ACTIVE_NATIVE_WRITE
        session_path = work / OFFICIAL_NATIVE_SESSION
        if not os.path.lexists(active_path) and not os.path.lexists(session_path):
            retirement = _read(journal / RECOVERY / 'retirement.json')
            if (retirement.get('status') == 'exact_gain_readback_preserved'
                    and retirement.get('replayed') is False and retirement.get('failure') == failure):
                return 'retired'
            return None
        active = _read(active_path)
        session = _read(session_path)
        owner = session.get('owner_pid')
        prefix = active.get('operation_id', '')
        if (not re.fullmatch(r'operation-[0-9]{4}', prefix) or type(owner) is not int or owner <= 0
                or any(row.get('job_id') != job.name or row.get('plan_sha256') != digest
                       or row.get('journal_directory') != str(journal) for row in (active, session))):
            return None
        try:
            os.kill(owner, 0)
        except ProcessLookupError:
            pass
        else:
            return None
        binding = _read(journal / 'binding.json')
        prepared = _read(journal / (prefix + '.prepared.json'))
        closure = _read(journal / 'unknown-client-close.json')
        client = closure.get('client', {})
        if (binding.get('purpose') == 'revise_color_balance_exposure' and binding.get('backend') == OFFICIAL
                and (prepared.get('tool'), prepared.get('action')) == ('timeline_item_color', 'apply_bound_drx')
                and prepared.get('expected_context') == active.get('expected_context')
                and failure.get('native_operations') == int(prefix.split('-')[1])
                and _read(journal / (prefix + '.unknown.json')) == {
                    'status': 'unknown', 'automatic_retry_allowed': False, 'failure': EMPTY_NATIVE_VERSION_REPLY}
                and closure.get('active_authority_sha256') == _sha(active_path)
                and closure.get('session_authority_sha256') == _sha(session_path)
                and client.get('client_close_completed') is True and client.get('parent_exit_observed') is True
                and not any((journal / (prefix + suffix)).exists()
                            for suffix in ('.observed.json', '.verified.json', '.authority.json'))):
            return 'active'
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def _topology(parsed):
    nodes = parsed['nodes']
    ids = {node['id']: position for position, node in enumerate(nodes)}
    _need(len(ids) == len(nodes) == 2, '要求两节点增益模板')
    labels = [node['label'] for node in nodes]
    links = [(ids[row['from']], ids[row['to']], row['sourcePort'], row['targetPort'])
             for row in parsed['connections']]
    _need(links == [(0,1,64,64)] and labels[-1] == 'Montage Exposure Gain', '原生图连接或标签不一致')
    return labels


def validate_snapshot(before, after, params):
    item = params['timeline_item_id']
    row = _video_rows(before)[params['item_index']]
    _need(row['timeline_item_id'] == item and row['media_pool_item_id'] == params['media_pool_item_id'],
          '镜头定位已经变化')
    old, actual = (snapshot['grades'][item]['item'] for snapshot in (before, after))
    expected = copy.deepcopy(before)
    expected['grades'][item]['item']['node_graph'] = actual['node_graph']
    _need(expected == after and before != after and before['view']['page'] == 'color'
          and actual['versions'] == old['versions']
          and actual['versions']['current'] == params['expected_version']
          and params['expected_version']['versionType'] == 0
          and params['expected_version']['versionName'].startswith('Montage SDR Exposure Gain ')
          and actual['node_graph']['num_nodes'] == params['expected_nodes'] == 2
          and actual['node_graph']['nodes'][-1]['label'] == 'Montage Exposure Gain',
          '原生状态并非唯一指定镜头的增益变化')


async def validate_drp(workspace, checkpoint, checkpoint_sha, context, params, template_sha, prior_grades):
    files = _Inputs(workspace)
    archive = _archive(files, str(checkpoint), checkpoint_sha, context['project_id'])
    clips = archive[context['timeline_id']]['clips']
    _need([clip.attrib['DbId'] for clip in clips] == [row['timeline_item_id'] for row in prior_grades],
          '项目副本镜头身份或顺序变化')
    target = params['timeline_item_id']
    previous, bodies = [], None
    for clip, grade in zip(clips, prior_grades, strict=True):
        _, versions, active_index = _table(_one(clip,'pLmVerTable'))
        native = versions[active_index]
        if clip.attrib['DbId'] == target:
            _need(active_index == len(versions)-1 and active_index >= 2
                  and _text(native,'Name') == params['expected_version']['versionName'], '活动增益版本不符')
            template = _one(_xml(files.read(params['path'],template_sha,128*1024)),'pClipFullVer')[0]
            bodies = [_text(native,'Body'), _text(template,'Body')]
            native = versions[active_index-1]
        elif _text(native,'Name').startswith('Montage SDR Exposure Gain '):
            _need(active_index == len(versions)-1 and active_index >= 2,'已有增益版本不在原生版本尾部')
            native = versions[active_index-1]
        reference = _one(_xml(files.read(grade['path'],grade['sha256'],128*1024)),'pClipFullVer')[0]
        previous.append({'native':_text(native,'Body'),'gallery':_text(reference,'Body'),
             'binding':{'native_version_id':native.attrib['DbId'],'gallery_version_id':reference.attrib['DbId']}})
    _need(bodies is not None and all(row['matches'] for row in _compare_pairs('compare_bound_native_gallery',previous)),
          '已保留的匹配版本无法全部与原生备份对应')
    parser=Path(__file__).with_name('native_gain_body_read.mjs')
    parsed=await asyncio.to_thread(subprocess.run,['node',str(parser)],input=json.dumps(bodies).encode(),
                                   capture_output=True,check=True,timeout=30)
    _need(len(parsed.stdout)<=4*1024*1024,'分析结果过大')
    native, authored = json.loads(parsed.stdout)
    _need(_topology(native) == _topology(authored) and native_grade_content(native) == native_grade_content(authored),
          '增益节点、处理参数或已知原生默认值无法对应')
    files.finish()


def _grade_refs(execution, before):
    return [{'timeline_item_id':row['timeline_item_id'],**grade['captured_grade']}
            for row, grade in zip(_video_rows(before),execution['applied'],strict=True)]


async def capture_proof(workspace, client, before, params, folder, execution):
    context = before['context']
    _, snapshot, _ = compile_production_action('production','snapshot',SNAPSHOT,context)
    first = await client._fixed_script(snapshot)
    after = first['value']
    _need(first['context'] == context,'只读检查离开预期时间线')
    validate_snapshot(before,after,params)
    folder.mkdir(mode=0o700)
    drp = folder/'AfterGain.drp'
    export = {'name':after['project']['name'],'path':str(drp),'expected_project_id':context['project_id']}
    _, script, _ = compile_production_action('project_manager','export_recovery_project',export,context,preflight=after)
    response = await client._fixed_script(script)
    _need(response['context'] == context and response['value'] ==
          {'success':True,'project_id':context['project_id'],'with_stills_and_luts':True},
          '原生项目只读导出回执不完整')
    _need(await client._fixed_script(snapshot) == first,'原生读回在导出过程中发生变化')
    checkpoint = _sha(drp)
    template_sha = _sha(Path(params['path']))
    await validate_drp(workspace,drp,checkpoint,context,params,template_sha,_grade_refs(execution,before))
    result = {'after':after,'checkpoint_sha256':checkpoint,'template_sha256':template_sha}
    _event(folder/'observed.json',result)
    return result


async def retire_pending_gain(workspace, plan_path, digest):
    """Only a dead exact gain revision may be superseded. Keep the failed ledger intact."""
    from scripts.resolve_capture_recovery import preserve_and_retire_authority_pair
    job = Path(plan_path).parent
    work = workspace/'work'
    active_path, session_path = work/ACTIVE_NATIVE_WRITE, work/OFFICIAL_NATIVE_SESSION
    marker = _read(job/'color-balance-gain-revision.json')
    journal = Path(marker['journal_directory'])
    folder = journal/RECOVERY
    with os.fdopen(os.open(work/'.resolve-internal-host.lock',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as handle:
        st = os.fstat(handle.fileno())
        _need(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_nlink==1 and not st.st_mode&0o077,
              'Resolve 锁文件不安全')
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        _need(not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER),'另有原生权限待处理')
        active, session = _read(active_path), _read(session_path)
        hashes = {'active':_sha(active_path),'session':_sha(session_path)}
        _need(all(row['job_id']==job.name and row['plan_sha256']==digest and row['journal_directory']==str(journal)
                  for row in (active,session)) and journal.parent==job and journal.resolve(strict=True)==journal
              and re.fullmatch(PREFIX+r'[a-f0-9]{32}',journal.name),'待核对会话不属于当前匹配任务')
        _need(type(session['owner_pid']) is int and session['owner_pid']>0,'原生所属进程记录无效')
        try:
            os.kill(session['owner_pid'],0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError('原增益进程仍然在运行')
        prefix = active['operation_id']
        _need(re.fullmatch(r'operation-[0-9]{4}',prefix),'无效原生操作标识')
        record = _read(journal/(prefix+'.prepared.json'))
        dispatched = _read(journal/(prefix+'.dispatched.json'))
        unknown = _read(journal/(prefix+'.unknown.json'))
        close = _read(journal/'unknown-client-close.json')
        binding = _read(journal/'binding.json')
        context = active['expected_context']
        _need(unknown=={'status':'unknown','automatic_retry_allowed':False,'failure':EMPTY_NATIVE_VERSION_REPLY}
              and binding['purpose']=='revise_color_balance_exposure' and binding['backend']==OFFICIAL
              and binding['official_binary_sha256']==_sha(OFFICIAL_BINARY)
              and not any((journal/(prefix+s)).exists() for s in ('.observed.json','.verified.json','.authority.json'))
              and close['active_authority_sha256']==hashes['active'] and close['session_authority_sha256']==hashes['session']
              and close['client']['client_close_completed'] and close['client']['parent_exit_observed']
              and record['expected_context']==context
              and all(record.get(k)==v for k,v in binding.items())
              and all(dispatched.get(k)==v for k,v in record.items())
              and (record['tool'],record['action'])==('timeline_item_color','apply_bound_drx'),
              '未知写入超出精确的增益写入恢复范围')
        params, before = record['params'], record['preflight']
        _, _, template = compile_production_action(record['tool'],record['action'],params,context,preflight=before)
        _need(template==record['template_sha256'],'原生脚本绑定发生变化')
        operation = Path(marker['receipt_path'])
        child = operation.parent.parent
        prior = child/'color-balance-execution.json'
        pointer = _read(job/'color-balance-execution-current.json')
        template_path = operation.parent/f"cut-{params['item_index']+1:03d}.drx"
        _need(child.parent==work and child.resolve(strict=True)==child and operation==child/'gain-revision/operation.json'
              and Path(params['path'])==template_path and _sha(prior)==marker['initial_execution_sha256']
              and pointer=={'receipt_path':str(prior),'receipt_sha256':marker['initial_execution_sha256']},
              '增益文件不属于当前匹配副本')
        failure = _read(operation)
        count = int(prefix.split('-')[-1])
        _need(failure['status']=='failed_requires_inspection' and failure['native_operations']==count
              and failure['changed_cuts']==[] and failure['grade_applied'] is False,'只恢复首个已应用的增益')
        evidence_files = {p.name:_sha(p) for p in journal.glob('operation-*.json')}
        async with OfficialMCP() as client:
            proof = await capture_proof(workspace,client,before,params,folder,_read(prior))
        _need(all(_sha(journal / name)==sha for name,sha in evidence_files.items()),'恢复期间原生日志发生变化')
        _event(folder/'retirement.json',{'status':'exact_gain_readback_preserved','failure':failure,
               'operation_id':prefix,'original_authorities':hashes,'original_records':evidence_files,
               'observed_sha256':_sha(folder/'observed.json'),'replayed':False})
        preserve_and_retire_authority_pair(active_path,session_path,folder,hashes)


async def recovered_prefix(workspace, job, child, roles, project, journal, execution, files):
    """Recheck the preserved unknown journal and its separate readback evidence."""
    from scripts.resolve_color_child_binding import _operation_segment
    folder = journal/RECOVERY
    receipt = files.obj(folder/'retirement.json',journal)
    prefix = receipt['operation_id']
    count = int(prefix.split('-')[-1])
    binding = files.obj(journal/'binding.json',job)
    observed = files.obj(folder/'observed.json',journal,receipt['observed_sha256'])
    _need(journal.parent==job and re.fullmatch(PREFIX+r'[a-f0-9]{32}',journal.name)
          and binding['purpose']=='revise_color_balance_exposure' and binding['job_id']==job.name
          and binding['plan_sha256']==execution['plan_sha256']
          and receipt['status']=='exact_gain_readback_preserved' and receipt['replayed'] is False,
          '已保留写入身份改变')
    for name, kind in [('original-active-authority.json','active'),('original-session-authority.json','session')]:
        authority = files.obj(folder/name,journal,receipt['original_authorities'][kind])
        _need(authority['job_id']==job.name and authority['journal_directory']==str(journal)
              and authority['plan_sha256']==execution['plan_sha256'],'原生权限历史不匹配')
    _need(set(receipt['original_records'])=={p.name for p in journal.glob('operation-*.json')},
          '恢复前原生日志清单变化')
    for name, sha in receipt['original_records'].items():
        files.read(journal/name,root=journal,expected=sha)
    tail = tuple(prefix+f'.{kind}.json' for kind in ('prepared','dispatched','unknown'))
    records, states, before = _operation_segment(files,journal,binding,count-1,roles,child,project,pending_tail=tail)
    operation = files.obj(journal/tail[0],journal)
    after = observed['after']
    _need(operation['preflight']==before and operation['expected_context']==after['context']
          and (operation['tool'],operation['action'])==('timeline_item_color','apply_bound_drx')
          and operation['params']['expected_version']['versionName']=='Montage SDR Exposure Gain '+child.name[-12:],
          '未完成增益及原生前序不连续')
    params = operation['params']
    validate_snapshot(before,after,params)
    files.read(params['path'],root=child,expected=observed['template_sha256'])
    drp = folder/'AfterGain.drp'
    files.read(drp,root=journal,expected=observed['checkpoint_sha256'],native_artifact=True)
    await validate_drp(workspace,drp,observed['checkpoint_sha256'],after['context'],params,
                       observed['template_sha256'],_grade_refs(execution,before))
    records[count] = {**operation,'status':'independently_reconciled','readback':after}
    return (records,{**states,'child':after},after), params, observed['template_sha256']
