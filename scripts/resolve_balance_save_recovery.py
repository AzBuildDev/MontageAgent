"""Finish an owned balance copy whose terminal project save lost its reply."""
from __future__ import annotations

import fcntl
import asyncio
import os
from pathlib import Path
import re
import stat
import uuid

from scripts.resolve_color_apply_backend import EMPTY_NATIVE_VERSION_REPLY, _video_rows
from scripts.resolve_color_checkpoint import verify_color_checkpoint
from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, DELIVERY_RETIREMENT_BLOCKER, OFFICIAL_NATIVE_SESSION
from scripts.resolve_official_mcp import OfficialMCP, OfficialProtocolError, OFFICIAL_BINARY
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha, operation_failure_evidence
from scripts.resolve_task_backend import OFFICIAL, _read

RECOVERY = 'terminal-save-recovery'
CONTINUATION = 'color-balance-save-continuation.json'
SNAPSHOT = dict.fromkeys(('full', 'inspection', 'view', 'source_color', 'grades', 'gallery'), True)
JOB = re.compile(r'openmontage-app-[0-9a-f]{32}')
JOURNAL = re.compile(r'native-official-color-balance-[0-9a-f]{32}')
DIGEST = re.compile(r'[0-9a-f]{64}')
UNKNOWN = {'status': 'unknown', 'automatic_retry_allowed': False, 'failure': EMPTY_NATIVE_VERSION_REPLY}


def _need(ok, message):
    if not ok:
        raise ValueError('匹配保存续做：' + message)


def _owned_job(job):
    _need(JOB.fullmatch(job.name) and job.resolve(strict=True) == job, '任务路径不是原生成任务')
    return _directory(job)


def _saved_failure(job, digest):
    claim = _read(job / 'color-balance-execution-claim.json')
    journal = Path(claim['journal_directory'])
    child = job.parent / claim['child_job_id']
    operation = child / 'color-balance-execution.json'
    _need(journal.parent == job and JOURNAL.fullmatch(journal.name) and journal.resolve(strict=True) == journal
          and child.parent == job.parent and child != job and JOB.fullmatch(child.name)
          and operation.resolve(strict=True) == operation and not (job / 'color-balance-duplicate-continuation.json').exists(),
          '仅接受原匹配副本的终末保存')
    pointer = _read(job / 'color-balance-execution-current.json')
    _need(pointer == {'receipt_path': str(operation), 'receipt_sha256': _sha(operation)}, '保存失败指针已变化')
    failure = _read(operation)
    _need(failure['status'] == 'failed_requires_inspection' and failure['parent_job_id'] == job.name
          and failure['job_id'] == child.name and failure['plan_sha256'] == digest
          and failure['prepared_sha256'] == claim['prepared_sha256']
          and failure['visual_verified'] is False and type(failure['grade_applied']) is bool
          and failure['receipt_path'] == str(operation), '失败回执不属于当前任务')
    return journal, child, operation, failure, pointer['receipt_sha256']


def _pending(work, job, journal, digest, failure):
    active_path, session_path = work / ACTIVE_NATIVE_WRITE, work / OFFICIAL_NATIVE_SESSION
    active, session = _read(active_path), _read(session_path)
    count = failure['native_operations']
    _need(type(count) is int and 2 <= count <= 512, '保存前操作数不合法')
    prefix = f'operation-{count:04d}'
    context = active['expected_context']
    _need(active == {'format': 'montage-active-native-write-1', 'backend': OFFICIAL,
                      'job_id': job.name, 'plan_sha256': digest, 'operation_id': prefix,
                      'journal_directory': str(journal), 'expected_context': context}
          and session == {'format': 'montage-official-native-session-1', 'job_id': job.name,
                          'plan_sha256': digest, 'journal_directory': str(journal), 'owner_pid': session.get('owner_pid')}
          and type(session['owner_pid']) is int and session['owner_pid'] > 0
          and context['timeline_id'] == failure['working_timeline']['id'], '存在另一个待处理的 Resolve 会话')
    try:
        os.kill(session['owner_pid'], 0)
    except ProcessLookupError:
        pass
    else:
        raise ValueError('匹配保存续做：原进程仍在运行')
    hashes = {'active': _sha(active_path), 'session': _sha(session_path)}
    close = _read(journal / 'unknown-client-close.json')
    client = close['client']
    _need(close['job_id'] == job.name and close['plan_sha256'] == digest and close['journal_directory'] == str(journal)
          and close['operation_outcome'] == 'unknown' and close['automatic_retry_allowed'] is False
          and close['active_authority_sha256'] == hashes['active'] and close['session_authority_sha256'] == hashes['session']
          and client['client_close_completed'] is True and client['parent_exit_observed'] is True,
          '原 Resolve 客户端尚未关闭或权限记录变化')
    prepared = _read(journal / (prefix + '.prepared.json'))
    _need((prepared['tool'], prepared['action'], prepared['params'], prepared['expected_context']) ==
          ('project_manager', 'save', {}, context)
          and _read(journal / (prefix + '.unknown.json')) == UNKNOWN, '未决操作并非一次终末保存')
    return prefix, hashes


def pending_balance_save(workspace, plan_path, digest):
    """Bounded advisory check. Continuation validates the full native prefix."""
    work = Path(workspace) / 'work'
    plan = Path(plan_path)
    job = plan.parent
    if (plan.name != 'assembly-plan.json' or job.parent != work or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
            or os.path.lexists(work / DELIVERY_RETIREMENT_BLOCKER) or os.path.lexists(job / CONTINUATION)):
        return False
    try:
        _owned_job(job)
        journal, _, _, failure, sha = _saved_failure(job, digest)
        if (journal / RECOVERY / 'retirement.json').is_file():
            retirement = _read(journal / RECOVERY / 'retirement.json')
            return (not any(os.path.lexists(work / name) for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION))
                    and retirement['failure_sha256'] == sha and retirement['original_save_outcome'] == 'unknown')
        _pending(work, job, journal, digest, failure)
        return True
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return False


def _safety_roles(job, journal, child, failure, files):
    receipt = files.obj(job / 'resolve-receipt.json', job)
    binding = files.obj(journal / 'binding.json', journal)
    plan_path = job / 'assembly-plan.json'
    _need(binding['job_id'] == job.name and binding['plan_path'] == str(plan_path)
          and binding['plan_sha256'] == failure['plan_sha256'] and binding['purpose'] == 'apply_color_balance'
          and binding['backend'] == OFFICIAL and binding['official_binary_sha256'] == _sha(OFFICIAL_BINARY)
          and receipt['openmontage_plan_sha256'] == failure['plan_sha256']
          and receipt['source_color_variant']['technical_baseline'] is True, '原生匹配和技术基线无法对应')
    project = receipt['project']['id']
    roles = {'parent': receipt['working_timeline']['id'], 'child': failure['working_timeline']['id']}
    count = failure['native_operations']
    _need(type(count) is int and 2 <= count <= 512 and len(set(roles.values())) == 2, '保存流水或时间线身份不合法')
    prefix = f'operation-{count:04d}'
    tail = tuple(prefix + f'.{kind}.json' for kind in ('prepared', 'dispatched', 'unknown'))
    records, states, before = _operation_segment(files, journal, binding, count - 1, roles, child, project, pending_tail=tail)
    prepared, dispatched, unknown = (files.obj(journal / name, journal) for name in tail)
    context = {'project_id': project, 'timeline_id': roles['child']}
    _, _, template = compile_production_action('project_manager', 'save', {}, context, preflight=before)
    _need(unknown == UNKNOWN and prepared['operation_id'] == prefix and (prepared['tool'], prepared['action'], prepared['params']) ==
          ('project_manager', 'save', {}) and prepared['expected_context'] == context and prepared['preflight'] == before == states['child']
          and prepared['template_sha256'] == template and all(prepared.get(k) == v for k, v in binding.items())
          and {k:v for k,v in dispatched.items() if k != 'dispatched_at'} == prepared,
          '终末保存记录与已核验操作前序不一致')
    return (records, states, before), receipt


def _grade_inputs(job, child, failure, prefix, receipt, files):
    records, states, before = prefix
    candidate_ids = [r['timeline_item_id'] for r in _video_rows(before)]
    applied = failure['applied']
    _need([row['timeline_item_id'] for row in applied] == candidate_ids
          and [row['cut_index'] for row in applied] == list(range(1, len(candidate_ids) + 1))
          and failure['grade_applied'] == any(row['status'] == 'applied' for row in applied), '调色回执未覆盖所有镜头')
    exports, frame_rows, backups = {}, [], []
    for index, record in records.items():
        action = record['tool'], record['action']
        params = record['params']
        if action == ('gallery_stills', 'export_grade'):
            grade_artifacts = {row['format']:row for row in record['artifact']['artifacts']}
            role = 'child' if record['expected_context'] == before['context'] else 'parent'
            for stage in ('captured', 'final', 'parent'):
                clip_index = params['item_index']
                if Path(params['folder_path']) == child / f'{stage}-grade-{clip_index + 1}':
                    key = role, stage, clip_index
                    _need(key not in exports, '保存前存在重复调色证据')
                    exports[key] = {'operation':index, **{name:grade_artifacts[name]['path'] for name in ('drx','png')}}
        if action == ('project_manager', 'export_recovery_project'):
            backups.append(record['artifact'])
        if action == ('timeline', 'capture_frame'):
            frame_rows.append((params['item_index']+1, params['record_frame'], params['path']))
    _need(len(backups) == 1 and backups[0]['path'] == str(child / 'BeforeTechnicalColor.drp')
          and frame_rows == [(r['cut_index'],r['record_frame'],r['path']) for r in failure['after_frames']]
          and len(frame_rows) == 3 * len(applied), '原项目备份或预览采样不完整')
    _need(len(exports) == 3 * len(candidate_ids), '未完成全部保存前调色导出')
    backup = {k:backups[0][k] for k in ('path','sha256')}
    names, inventories, gallery = {}, {}, []
    for index, row in enumerate(applied):
        _need(('parent','parent',index) in exports, '原技术版的调色导出缺失')
        uid = row['timeline_item_id']
        for stage in ('final','captured'):
            drx = row[stage + '_grade']
            _need(exports['child',stage,index]['drx'] == drx['path'] and files.hashes[drx['path']] == drx['sha256'],
                  '最终调色路径或哈希发生变化')
        versions = before['grades'][uid]['item']['versions']
        names[uid] = versions['current']['versionName']
        inventories[uid] = versions['local']
        _need(versions['current']['versionType'] == 0 and inventories[uid][-1] == names[uid]
              and row['status'] in {'applied','technical_grade_retained'}
              and (row['status'] == 'applied') == (names[uid] == 'Montage SDR Balance ' + child.name[-12:]),
              '当前调色版本与已完成的匹配不同')
        gallery.append({**row['captured_grade'], 'timeline_item_id':uid})
    source = receipt['source_color_variant']['parent_job_id']
    _need(isinstance(source, str) and JOB.fullmatch(source) and source != job.name, '技术父任务身份不明')
    parent_receipt = files.obj(job.parent / source / 'resolve-receipt.json', job.parent / source)
    _need(parent_receipt['project'] == receipt['project']
          and parent_receipt['working_timeline'] == receipt['source_timeline'], '技术父时间线来源不明')
    return {'original_backup':backup, 'project_id':receipt['project']['id'],
            'timeline_ids':{'source':parent_receipt['source_timeline']['id'],
                            'parent':states['parent']['context']['timeline_id'], 'child':before['context']['timeline_id']},
            'preserved_assembly_id':receipt['source_timeline']['id'],
            'expected_items':candidate_ids, 'expected_version_name':names,
            'expected_local_versions':inventories, 'grade_exports':gallery}, exports


async def _assert_exact_snapshot(script, expected):
    for attempt in range(2):
        try:
            async with OfficialMCP() as client:
                actual = await client._fixed_script(script)
        except OfficialProtocolError as error:
            if attempt or operation_failure_evidence(error) != EMPTY_NATIVE_VERSION_REPLY:
                raise
            await asyncio.sleep(1)
            continue
        close = client.close_evidence()
        _need(close['client_close_completed'] and close['parent_exit_observed'] and actual == expected,
              '独立读回与保存前的 Resolve 副本不一致')
        return


async def retire_terminal_save(workspace, plan_path, digest):
    """Use two exact reads and one independent file export before retiring authority."""
    from scripts.resolve_capture_recovery import preserve_and_retire_authority_pair

    work = Path(workspace) / 'work'
    job = _owned_job(Path(plan_path).parent)
    _need(Path(plan_path) == work / job.name / 'assembly-plan.json', '任务范围无效')
    lock = work / '.resolve-internal-host.lock'
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
        info = os.fstat(handle.fileno())
        _need(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1 and not info.st_mode & 0o077,
              '原生会话锁的身份无效')
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _need(not os.path.lexists(work / DELIVERY_RETIREMENT_BLOCKER) and not os.path.lexists(job / CONTINUATION),
              '已有其他原生续做')
        journal, child, operation, failure, sha = _saved_failure(job, digest)
        prefix, hashes = _pending(work, job, journal, digest, failure)
        files = _Files()
        files.obj(operation, child, sha)
        segment, receipt = _safety_roles(job, journal, child, failure, files)
        grade_inputs, _ = _grade_inputs(job, child, failure, segment, receipt, files)
        snapshot = segment[2]
        context = snapshot['context']
        _, script, _ = compile_production_action('production', 'snapshot', SNAPSHOT, context)
        folder = journal / RECOVERY
        folder.mkdir(mode=0o700, exist_ok=True)
        _directory(folder)
        _need(not os.path.lexists(folder / 'retirement.json'), '之前的权限封存尚未结束')
        proof_directory = folder / ('readback-' + uuid.uuid4().hex)
        proof_directory.mkdir(mode=0o700)
        archive = proof_directory / 'BeforeFreshSave.drp'
        export = {'name':snapshot['project']['name'], 'path':str(archive), 'expected_project_id':context['project_id']}
        _, export_script, _ = compile_production_action('project_manager', 'export_recovery_project', export, context, preflight=snapshot)
        expected = {'context': context, 'value': snapshot}
        await _assert_exact_snapshot(script, expected)
        async with OfficialMCP() as client:
            exported = await client._fixed_script(export_script)
            _need(exported == {'context':context, 'value':{'success':True, 'project_id':context['project_id'], 'with_stills_and_luts':True}},
                  '独立项目文件没有得到确切导出回执')
        close = client.close_evidence()
        _need(close['client_close_completed'] and close['parent_exit_observed'], '独立导出客户端未关闭')
        await _assert_exact_snapshot(script, expected)
        artifact = {'path':str(archive), 'sha256':_sha(archive)}
        grade = verify_color_checkpoint(workspace, checkpoint=artifact, **grade_inputs)
        files.finish()
        grade_receipt = proof_directory / 'grade-proof.json'
        retained = proof_directory / 'retained-failure.json'
        _event(grade_receipt, grade)
        _event(retained, failure)
        _event(folder / 'retirement.json', {'format':'montage-balance-terminal-save-retirement-1',
            'original_save_outcome':'unknown', 'operation_id':prefix, 'original_authorities':hashes,
            'job_id':job.name, 'plan_sha256':digest, 'context':context, 'failure_sha256':sha,
            'failure_retained_sha256':_sha(retained), 'checkpoint':artifact,
            'grade_proof_sha256':_sha(grade_receipt), 'client_closed':close})
        preserve_and_retire_authority_pair(work / ACTIVE_NATIVE_WRITE, work / OFFICIAL_NATIVE_SESSION, folder, hashes)


def bind_retired_save(workspace, job, journal, child, digest, files):
    """Bind original unknown save, preserved grade proof and immutable prefix."""
    folder = journal / RECOVERY
    retirement = files.obj(folder / 'retirement.json', journal)
    checkpoint = retirement['checkpoint']
    archive = Path(checkpoint['path'])
    proof_directory = archive.parent
    _need(proof_directory.parent == folder and re.fullmatch(r'readback-[0-9a-f]{32}', proof_directory.name)
          and archive.name == 'BeforeFreshSave.drp', '独立项目文件离开封存目录')
    failure = files.obj(proof_directory / 'retained-failure.json', journal, retirement['failure_retained_sha256'])
    _need(retirement['format'] == 'montage-balance-terminal-save-retirement-1'
          and retirement['original_save_outcome'] == 'unknown' and retirement['job_id'] == job.name
          and retirement['plan_sha256'] == digest and failure['job_id'] == child.name and failure['plan_sha256'] == digest
          and retirement['operation_id'] == f"operation-{failure['native_operations']:04d}", '保留的保存失败回执不属于此任务')
    for label, name in (('active','original-active-authority.json'), ('session','original-session-authority.json')):
        authority = files.obj(folder / name, journal, retirement['original_authorities'][label])
        _need(authority['job_id'] == job.name and authority['plan_sha256'] == digest
              and authority['journal_directory'] == str(journal), '已封存的原生权限不符')
        if label == 'active':
            _need(authority['operation_id'] == retirement['operation_id'] and authority['expected_context'] == retirement['context'],
                  '已封存的未决操作不符')
    segment, receipt = _safety_roles(job, journal, child, failure, files)
    _need(segment[2]['context'] == retirement['context'], '封存的独立读回上下文不符')
    grade_inputs, exports = _grade_inputs(job, child, failure, segment, receipt, files)
    files.read(checkpoint['path'], root=journal, expected=checkpoint['sha256'], native_artifact=True)
    old_proof = files.obj(proof_directory / 'grade-proof.json', journal, retirement['grade_proof_sha256'])
    _need(old_proof == verify_color_checkpoint(workspace, checkpoint=checkpoint, **grade_inputs), '原生项目调色证据已变化')
    return segment, exports, retirement, failure
