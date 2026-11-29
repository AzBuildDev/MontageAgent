"""Continue a closed color journal after the final per-cut apply readbacks."""
import hashlib
import os
from pathlib import Path
import re

from scripts.resolve_backend import canonical
from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment
from scripts.resolve_color_recovery_publication import _need, _rows
from scripts.resolve_task_backend import OFFICIAL, _read

DIRECT_FAILURE = 'color timeline selection violates its registered role transition'


def _direct_journal(job, failed):
    matches = []
    for path in job.glob('native-official-color-execution-*'):
        if not (path/'retired-authority.json').is_file() or list(path.glob('*.unknown.json')):
            continue
        if any((path/name).exists() for name in ('publication.prepared.json','business-result.json','applied-color-continuation.json')):
            continue
        for proof in path.glob('operation-*.verified.json'):
            value = _read(proof, 1024*1024)
            if value.get('action')=='duplicate_color_child' and value['value'].get('id')==failed['working_timeline']['id']:
                matches.append(path)
    _need(len(matches)==1,'need one closed direct color journal')
    return matches[0]


def applied_color_advice(job, digest):
    from scripts.resolve_color_recovery_publication import _idle

    try:
        job = Path(job)
        _idle(job.parent.parent)
        if os.path.lexists(job / 'source-color-after-navigation-continuation.json'):
            return False
        navigation = job / 'source-color-applied-continuation.json'
        if navigation.exists():
            nav_dir = Path(_read(navigation)['journal_directory'])
            if (nav_dir.parent != job or not (nav_dir/'retired-authority.json').is_file()
                    or not (nav_dir/'operation-0001.verified.json').is_file()
                    or any(nav_dir.glob('operation-*.unknown.json'))
                    or (nav_dir/'publication.prepared.json').exists()):
                return False
        pointer = _read(job / 'source-color-execution-current.json')
        claim = _read(job / 'source-color-execution-claim.json')
        path = job.parent / claim['child_job_id'] / 'source-color-operation.json'
        data = _read(path, 1024 * 1024)
        original_marker = job / 'source-color-original-continuation.json'
        direct = not original_marker.exists()
        if direct and (navigation.exists() or data.get('error') != DIRECT_FAILURE):
            return False
        directory = _direct_journal(job,data) if direct else Path(_read(original_marker)['journal_directory'])
        if directory.parent != job or not re.fullmatch(r'native-official-color-execution-[a-f0-9]{32}', directory.name):
            return False
        return (pointer['receipt_path'] == str(path) and data['plan_sha256'] == digest
                and data['status'] == 'failed_requires_inspection' and data['grade_applied'] is True
                and len(data['applied']) == len(data['final_grade_readback']) > 0
                and (directory / 'retired-authority.json').is_file()
                and not any(directory.glob('operation-*.unknown.json'))
                and not any((directory / f).exists() for f in ('publication.prepared.json', 'business-result.json')))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def bind_applied_color_prefix(base, *, files=None, continuation_directory=None, continuation_sha=None):
    """Verify the entire closed prefix and its exact applied output files."""
    from scripts.resolve_original_color_checkpoint import verify_original_color_checkpoint

    files = _Files() if files is None else files
    job = base.job
    marker = job / 'source-color-original-continuation.json'
    direct = not os.path.lexists(marker)
    if direct:
        claim=files.obj(job/'source-color-execution-claim.json',job)
        _need(re.fullmatch(r'openmontage-app-[a-f0-9]{32}',claim['child_job_id']) is not None
              and claim['prepared_sha256']==base.prepared_sha, 'direct color claim differs')
        child=_directory(job.parent/claim['child_job_id'])
        original=None
        directory=None
    else:
        first = files.obj(marker, job)
        directory = _directory(first['journal_directory'])
        adopted = files.obj(directory / 'original-color-continuation.json', directory, first['adoption_sha256'])
        original = verify_original_color_checkpoint(job, base.digest, adopted['archive_path'], adopted['reads'],
            retained_operation=directory / 'retained-failed-color-operation.json', files=files)
        child = _directory(job.parent / original['failed_child_job_id'])
    failed_path = child / 'source-color-operation.json'
    if continuation_directory is None:
        pointer = files.obj(job / 'source-color-execution-current.json', job)
        _need(pointer['receipt_path'] == str(failed_path), 'applied prefix lost its current operation')
        failed_sha = pointer['receipt_sha256']
        failure = files.obj(failed_path, child, failed_sha)
    else:
        seal = files.obj(continuation_directory / 'applied-color-continuation.json', job, continuation_sha)
        marker_name = ('source-color-after-navigation-continuation.json' if 'navigation_directory' in seal
                       else 'source-color-applied-continuation.json')
        marker = files.obj(job / marker_name, job)
        _need(marker == {'journal_directory':str(continuation_directory), 'checkpoint_sha256':continuation_sha},
              'applied continuation reservation changed')
        failed_sha = seal['failed_sha256']
        failure = files.obj(continuation_directory / 'retained-applied-color-operation.json', job, failed_sha)
    if direct:
        _need(failure.get('error')==DIRECT_FAILURE, 'direct color failure left the source-navigation boundary')
        directory=_directory(_direct_journal(job,failure))
    files.directory(directory)
    _need(directory.parent == job and re.fullmatch(r'native-official-color-execution-[a-f0-9]{32}', directory.name),
          'applied prefix journal is outside the parent task')
    if continuation_directory is not None:
        _need(seal['prefix_directory']==str(directory), 'continuation changed the applied prefix directory')
    _need(failure['status']=='failed_requires_inspection' and failure['grade_applied'] is True
          and failure['visual_verified'] is False and failure['receipt_path']==str(failed_path)
          and failure['parent_job_id']==job.name and failure['plan_sha256']==base.digest
          and failure['prepared_sha256']==base.prepared_sha
          and (direct or original['prepared_sha256']==base.prepared_sha), 'applied operation identity differs')
    roles = {'source':base.source_id,'parent':base.parent_id,'child':failure['working_timeline']['id']}
    binding = files.obj(directory / 'binding.json', directory)
    retired = files.obj(directory / 'retired-authority.json', directory)
    _need(binding['backend']==OFFICIAL and binding['purpose']=='apply_source_color'
          and binding['plan_path']==str(base.plan_path) and binding['plan_sha256']==base.digest
          and binding['assembly_evidence_sha256']==hashlib.sha256(canonical(base.anchors)).hexdigest()
          and binding['source_bindings_sha256']==hashlib.sha256(canonical(base.sources)).hexdigest()
          and retired.get('format')=='montage-official-native-session-1'
          and all(retired[k]==v for k,v in {'job_id':job.name,'plan_sha256':base.digest,'journal_directory':str(directory)}.items()),
          'applied prefix lacks closed official provenance')
    count = len(list(directory.glob('operation-*.dispatched.json')))
    segment = _operation_segment(files,directory,binding,count,roles,child,base.owned_project_id)
    records, states, previous = segment
    boundary_role='source' if direct else 'child'
    _need(set(states)==set(roles) and previous==states[boundary_role] and previous['rendering'] is False,
          'applied prefix did not end on the owned duplicate')
    if direct:
        from scripts.resolve_capture_backend import frame_timecode
        _need(records[count]['action']=='select_owned_color_source'
              and previous['structure']==base.source_baseline, 'direct prefix did not end on the sealed source')
        end=previous['structure']['end_frame']
        fps=previous['inspection']['timeline_frame_rate']
        _need(previous['view']['timecode']==frame_timecode(end,fps,drop=False), 'source was not at the exclusive end')
        previous={**previous,'view':{**previous['view'],'timecode':frame_timecode(end-1,fps,drop=False)}}
        states={**states,'source':previous}
        segment=records,states,previous
    if continuation_directory is not None and 'navigation_directory' not in seal:
        _need(seal['prefix_count']==len(records) and seal['live_reads']==[previous,previous],
              'the suffix did not resume from the exact final native state')
    grade_context=states['child']['context']
    rows = _rows(states['child'])
    exports, applies, versions, duplicates, backups = {}, {}, {}, [], []
    for index, value in records.items():
        action = value['action']
        params = value['params']
        if action == 'export_grade':
            cut = params['item_index']
            stage = Path(params['folder_path']).name.removesuffix(f'-{cut + 1}').removesuffix('-grade')
            role = 'parent' if direct and stage=='original' else 'child'
            key = (role, stage, cut)
            target_state=states[role]
            if role=='parent':
                _need(cut < len(_rows(target_state)) and params['timeline_item_id']==_rows(target_state)[cut]['timeline_item_id'],
                      'original grade export differs from parent cut')
                _need(value['expected_context']==target_state['context'] and Path(params['folder_path'])==child/f'original-grade-{cut+1}'
                      and key not in exports, 'unbound original grade export')
                exports[key]={'operation':index,**{a['format']:a['path'] for a in value['artifact']['artifacts']}}
                continue
            _need(stage in {'duplicate','applied','final'} and key not in exports
                  and value['expected_context']==grade_context and 0<=cut<len(rows)
                  and Path(params['folder_path'])==child/f'{stage}-grade-{cut + 1}'
                  and params['timeline_item_id']==rows[cut]['timeline_item_id'], 'foreign or repeated grade stage')
            exports[key] = {'operation':index, **{a['format']:a['path'] for a in value['artifact']['artifacts']}}
        elif action in {'apply_bound_drx','add_bound_local_version'}:
            cut = params['item_index']
            target = applies if action=='apply_bound_drx' else versions
            _need(cut not in target and 0<=cut<len(rows) and value['value']['success'] is True
                  and value['expected_context']==grade_context
                  and params['timeline_item_id']==rows[cut]['timeline_item_id'], 'foreign or repeated grade write')
            target[cut] = (index,value)
        elif action=='duplicate_color_child':
            duplicates.append(index)
        elif direct and action=='export_recovery_project':
            backups.append((index,value))
        else:
            _need(action in {'export','select_owned_color_source','select_owned_timeline','open_page','seek_bound_frame'},
                  'prefix passed the before-review boundary')
    _need(len(duplicates)==1 and len(rows)==len(base.prepared['cuts'])==len(applies)==len(versions)
          ==len(failure['applied'])==len(failure['final_grade_readback']) and len(exports)==(4 if direct else 3)*len(rows),
          'not all cuts have duplicate, version, apply and final readbacks')
    if direct:
        _need(len(backups)==1 and backups[0][0]<duplicates[0]
              and backups[0][1]['params']['path']==str(child/'BeforeTechnicalColor.drp')
              and backups[0][1]['value'].get('with_stills_and_luts') is True
              and all(backups[0][0]<exports['parent','original',i]['operation']<duplicates[0] for i in range(len(rows))),
              'direct prefix lost its exact backup and original grades')
        direct_backup=backups[0][1]['artifact']
    for index, cut in enumerate(base.prepared['cuts']):
        applied, final = failure['applied'][index], failure['final_grade_readback'][index]
        duplicate, first_apply, last_apply = (exports['child',stage,index] for stage in ('duplicate','applied','final'))
        template = applies[index][1]['params']['path']
        _need(duplicates[0]<duplicate['operation']<versions[index][0]<applies[index][0]<first_apply['operation']
              <last_apply['operation'] and last_apply['operation']>max(entry[0] for entry in applies.values())
              and applied['status']=='native_readback_verified' and applied['recipe']==cut['recipe']
              and applied['native_export']==first_apply['drx'] and final['native_export']==last_apply['drx']
              and all(item['cut_index']==index+1 and item['timeline_item_id']==rows[index]['timeline_item_id']
                      and item['proof']['native_readback_verified'] is True for item in (applied,final)),
              'applied cut identity/order differs from its native proof')
        for item in applied, final:
            files.read(item['native_export'],root=child,expected=item['proof']['native_export_sha256'],native_artifact=True)
            files.read(template,root=child,expected=item['proof']['template_sha256'],native_artifact=True)
    result = {'directory':directory, 'child':child, 'roles':roles, 'segment':segment,
              'original':original, 'failure':failure, 'failed_sha256':failed_sha, 'exports':exports,
              'direct_backup':direct_backup if direct else None}
    if continuation_directory is not None and 'navigation_directory' in seal:
        nav, current = bind_applied_navigation(base,result,files)
        _need(seal['navigation_directory']==str(nav) and seal['prefix_count']==len(result['segment'][0])
              and seal['live_reads']==[current,current], 'navigation continuation did not match the settled source')
        result['navigation_directory'] = nav
    return result


def bind_applied_navigation(base,prefix,files):
    """Adopt a closed read-only navigation tail and its one-frame Source clamp."""
    from scripts.resolve_capture_backend import frame_timecode

    job, roles, child = base.job,prefix['roles'],prefix['child']
    marker = files.obj(job/'source-color-applied-continuation.json',job)
    directory = _directory(marker['journal_directory'])
    _need(directory.parent==job and re.fullmatch(r'native-official-color-execution-[a-f0-9]{32}',directory.name),
          'navigation journal left parent task')
    seal = files.obj(directory/'applied-color-continuation.json',directory,marker['checkpoint_sha256'])
    old_records, _, initial = prefix['segment']
    _need(seal == {'prefix_count':len(old_records),'prefix_directory':str(prefix['directory']),
                  'live_reads':[initial,initial], 'failed_sha256':prefix['failed_sha256']},
          'navigation journal is not bound to the original closed grade checkpoint')
    files.obj(directory/'retained-applied-color-operation.json',directory,seal['failed_sha256'])
    binding = files.obj(directory/'binding.json',directory)
    retired = files.obj(directory/'retired-authority.json',directory)
    _need(binding['purpose']=='apply_source_color' and binding['backend']==OFFICIAL and binding['plan_sha256']==base.digest
          and binding['job_id']==job.name and retired['journal_directory']==str(directory)
          and retired['job_id']==job.name and retired['plan_sha256']==base.digest,
          'navigation journal belongs to another native session')
    count = len(list(directory.glob('operation-*.dispatched.json')))
    records, states, last = _operation_segment(files,directory,binding,count,roles,child,base.owned_project_id,
                                                prior=prefix['segment'])
    _need(last['context']['timeline_id']==roles['source'] and set(r['action'] for i,r in records.items() if i>len(old_records))
          <= {'export','select_owned_timeline','select_owned_color_source'}, 'navigation already reached another phase')
    fps = last['inspection']['timeline_frame_rate']
    boundary = last['structure']['end_frame']
    _need(last['view']['timecode']==frame_timecode(boundary,fps,drop=False), 'source playhead was not at the exclusive end')
    settled = {**last, 'view':{**last['view'], 'timecode':frame_timecode(boundary-1,fps,drop=False)}}
    prefix['segment'] = (records,{**states,'source':settled},settled)
    return directory, settled


async def continue_applied_color(workspace, plan_path, digest):
    from scripts.openmontage_preview import load_job
    from scripts.openmontage_source_color_execution import execute_source_color
    from scripts.resolve_color_apply_backend import OfficialColorApplyBackend
    from scripts.resolve_color_recovery_publication import _create
    from scripts.resolve_offline_drx import offline_drx
    from scripts.resolve_production_backend import _event, _sha
    from scripts.source_color_registry import _read_regular

    workspace = Path(workspace)
    job, plan, receipt = load_job(workspace, plan_path, digest)
    prepared = _read(job / 'source-color-preparation-current.json')['receipt_path']
    async with OfficialColorApplyBackend(workspace, plan_path, digest, prepared) as backend:
        files = _Files()
        prefix = bind_applied_color_prefix(backend, files=files)
        child, original = prefix['child'], prefix['original']
        original_view = prefix['segment'][0][1]['preflight']['view'] if original is None else prefix['segment'][2]['view']
        if original is None:
            from scripts.resolve_capture_backend import frame_timecode
            parent_state=prefix['segment'][1]['parent']
            end=parent_state['structure']['end_frame']
            fps=parent_state['inspection']['timeline_frame_rate']
            if original_view['timecode']==frame_timecode(end,fps,drop=False):
                original_view={**original_view,'timecode':frame_timecode(end-1,fps,drop=False)}
        navigation = None
        if os.path.lexists(job/'source-color-applied-continuation.json'):
            navigation, _ = bind_applied_navigation(backend,prefix,files)
        records, states, previous = prefix['segment']
        reads = [await backend._snapshot(expected=previous['context']) for _ in range(2)]
        files.finish()
        _need(reads == [previous,previous] and not any(os.path.lexists(child / name)
              for name in ('assembly-plan.json','resolve-receipt.json','preview-current.json')),
              'current native grade differs from the exact published-to-disk checkpoint')
        failed_path = child / 'source-color-operation.json'
        raw = _read_regular(failed_path, 1024 * 1024)
        failed_sha = files.hashes[str(failed_path)]
        _need(hashlib.sha256(raw).hexdigest()==failed_sha, 'applied failure receipt changed before preservation')
        retained = backend.directory / 'retained-applied-color-operation.json'
        _create(retained, raw)
        seal = backend.directory / 'applied-color-continuation.json'
        proof = {'prefix_directory':str(prefix['directory']), 'prefix_count':len(records),
                 'live_reads':reads, 'failed_sha256':failed_sha}
        if navigation is not None:
            proof['navigation_directory'] = str(navigation)
        _event(seal, proof)
        marker = job / ('source-color-after-navigation-continuation.json' if navigation is not None
                        else 'source-color-applied-continuation.json')
        for name, sha in files.hashes.items():
            path=Path(name)
            if path.is_relative_to(job) and path != job / 'source-color-execution-current.json':
                backend._bound_file(path,sha)
        backend._bound_file(retained,failed_sha)
        backend._bound_file(seal)
        if original is None:
            backend.claimed_child=child
            backup=prefix['direct_backup']
            _need(backend._pin_file(backup['path'])==backup['sha256'], 'direct recovery backup changed')
            backend.backup_verified=True
        else:
            backend.metadata = original['snapshot']
            backend.adopt_original_checkpoint(original,child)
        backend.metadata = previous
        backend.context = backend.expected_context = previous['context']
        backend.original_view = original_view
        backend.timeline_rows = previous['timelines']
        backend.role_ids, backend.role_states = prefix['roles'], states
        backend.work_id = backend.role_ids['child']
        backend.applied_prefix = prefix
        backend.operation_offset = len(records)
        backend.versions = set(range(len(backend.prepared['cuts'])))
        backend.applied = set(backend.versions)
        for key, entry in prefix['exports'].items():
            for kind in ('drx','png'):
                path = entry[kind]
                _need(backend._pin_file(path,image=kind=='png')==files.hashes[path], 'applied export changed after checkpoint verification')
            backend.exports[key] = entry
        _event(marker, {'journal_directory':str(backend.directory), 'checkpoint_sha256':_sha(seal)})
        backend._bound(marker)
        parent = next(row for row in previous['timelines'] if row['id']==backend.parent_id)
        await backend('timeline','set_current',{'index':parent['index']})
        result = await execute_source_color(backend,offline_drx,workspace,job,plan,receipt,digest,prepared,
            before_publish=backend.before_publish,dci_basis_guard=backend.dci_roundtrip_basis,resume_child=child)
        await backend.verify_publication(result)
        _event(backend.directory/'business-result.json',{'status':'source_color_applied_pending_picture_review',
            'result':result,'plan_sha256':digest,'native_operations':backend.sequence,'child_job_id':child.name,
            'registered_timeline_ids':backend.role_ids,'grade_applied':True,'visual_verified':False,'final_film':False,
            'input_anchors':{**backend.anchors,**backend.inputs},'execution_files':backend.publication_expected['file_sha256']})
    return result
