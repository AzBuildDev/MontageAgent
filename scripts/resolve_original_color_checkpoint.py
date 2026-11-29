"""Verify a retired original-grade export before any timeline duplication."""
from pathlib import Path
import re

from scripts.resolve_color_apply_backend import EMPTY_NATIVE_VERSION_REPLY, OfficialColorApplyBackend
from scripts.resolve_color_child_binding import _Files, _directory
from scripts.resolve_color_recovery_publication import _need, _rows
from scripts.resolve_gallery_backend import OfficialGalleryBackend
from scripts.resolve_production_backend import _event
from scripts.resolve_task_backend import OFFICIAL


# These are the only operations permitted before originals have been collected.
PRE_DUPLICATE_OPERATIONS = {
    ('timeline', 'export'), ('timeline', 'select_owned_color_source'),
    ('timeline', 'select_owned_timeline'), ('project_manager', 'export_recovery_project'),
    ('resolve_control', 'open_page'), ('timeline_markers', 'seek_bound_frame'),
    ('gallery_stills', 'export_grade'),
}


def verify_original_color_checkpoint(job, digest, archive, live_readbacks, *, retained_operation=None, files=None):
    """Return verified input artifacts for a fresh execution, granting no write authority."""
    job, archive = _directory(job), _directory(archive)
    _need(archive.parent == job and re.fullmatch(r'native-official-original-grade-ack-recovery-[a-f0-9]{32}', archive.name),
          'wrong original-grade retirement directory')
    files = _Files() if files is None else files
    retired = files.obj(archive / 'authority-retirement.json', archive)
    ready = files.obj(archive / 'ready.json', archive, retired['ready_sha256'])
    _need(retired['status'] == 'original_authority_archived' and retired['older_unknown_journal_retained'] is True
          and ready['status'] == 'original_grade_export_ack_reconciled_before_any_grade_write'
          and ready['job_id'] == job.name and ready['plan_sha256'] == digest
          and ready['old_attempt_retry_allowed'] is False, 'original-grade authority was not retired for this plan')
    old = _directory(ready['failed_journal'])
    _need(old.parent == job and re.fullmatch(r'native-official-color-execution-[a-f0-9]{32}', old.name),
          'original-grade journal left the parent task')
    anchors = ready['anchored_journal_sha256']

    def anchored(path):
        return files.obj(path, job.parent, anchors[str(path)])

    active = files.obj(archive / 'original-active-authority.json', archive, ready['original_authority_sha256']['active'])
    session = files.obj(archive / 'original-session-authority.json', archive, ready['original_authority_sha256']['session'])
    binding = anchored(old / 'binding.json')
    final = ready['operation']
    _need(re.fullmatch(r'operation-[0-9]{4}', final) and active['operation_id'] == final
          and binding['purpose'] == 'apply_source_color' and binding['backend'] == active['backend'] == OFFICIAL
          and all(r['plan_sha256'] == digest and r['job_id'] == job.name for r in (binding, active, session))
          and active['journal_directory'] == session['journal_directory'] == str(old), 'native journal identity differs')
    claim = anchored(job / 'source-color-execution-claim.json')
    child = _directory(job.parent / ready['failed_child'])
    _need(child.parent == job.parent and child.name == claim['child_job_id']
          and re.fullmatch(r'openmontage-app-[a-f0-9]{32}', child.name), 'failed color child differs from claim')
    failed = child / 'source-color-operation.json'
    failed_sha = anchors[str(failed)]
    operation = files.obj(retained_operation or failed, job.parent, failed_sha)
    if retained_operation is None:
        pointer = files.obj(job / 'source-color-execution-current.json', job)
        _need(pointer == {'receipt_path': str(failed), 'receipt_sha256': failed_sha}, 'failed operation pointer changed')
    _need(operation['status'] == 'failed_requires_inspection' and operation['grade_applied'] is False
          and operation['applied'] == [] and operation['plan_sha256'] == digest
          and operation['prepared_sha256'] == claim['prepared_sha256']
          and operation['receipt_path'] == str(failed)
          and operation.get('mutation_attempted') is not True and 'working_timeline' not in operation,
          'original-grade checkpoint already reached a timeline mutation')

    originals, backup = [], None
    operation_names = {p.name for p in old.glob('operation-*.dispatched.json')}
    final_index = int(final.rsplit('-', 1)[1])
    _need(1 <= final_index <= 256
          and operation_names == {f'operation-{n:04d}.dispatched.json' for n in range(1, final_index + 1)},
          'native journal contains an unexpected dispatched operation')
    for number in range(1, final_index + 1):
        stem = f'operation-{number:04d}'
        prepared = anchored(old / f'{stem}.prepared.json')
        dispatched = anchored(old / f'{stem}.dispatched.json')
        key = (prepared['tool'], prepared['action'])
        _need(key in PRE_DUPLICATE_OPERATIONS and prepared['operation_id'] == stem
              and all(prepared.get(k) == v for k, v in binding.items())
              and all(dispatched.get(k) == v for k, v in prepared.items()), 'native operation is outside original-grade scope')
        before, params = prepared['preflight'], prepared['params']
        if stem == final:
            unknown = anchored(old / f'{stem}.unknown.json')
            _need(key == ('gallery_stills', 'export_grade') and live_readbacks == [before, before]
                  and active['expected_context'] == before['context']
                  and unknown == {'status': 'unknown', 'automatic_retry_allowed': False, 'failure': EMPTY_NATIVE_VERSION_REPLY}
                  and not (old / f'{stem}.verified.json').exists(), 'empty original export is unresolved')
            value = {'export_succeeded': True, 'temporary_still_deleted': True, **params}
            expected_artifact = None
        else:
            verified = anchored(old / f'{stem}.verified.json')
            _need(verified['status'] == 'verified' and all(verified.get(k) == v for k, v in prepared.items()),
                  'prior operation lacks its exact native verification')
            value, expected_artifact = verified['value'], verified.get('artifact')
            if key == ('gallery_stills', 'export_grade'):
                _need(verified['readback'] == before, 'original export altered the native snapshot')
        if key == ('project_manager', 'export_recovery_project'):
            path = child / 'BeforeTechnicalColor.drp'
            _need(backup is None and str(path) == expected_artifact['path'] == operation['project_backup']
                  and expected_artifact['crc_verified'] is True and expected_artifact['with_stills_and_luts'] is True
                  and expected_artifact['project_id'] == active['expected_context']['project_id']
                  and expected_artifact['sha256'] == ready['backup_sha256'], 'project backup binding differs')
            backup = {'path': str(path), 'sha256': files.read(path, root=child, expected=ready['backup_sha256'], native_artifact=True)}
        if key != ('gallery_stills', 'export_grade'):
            continue
        index = len(originals)
        row = _rows(before)[index]
        folder = _directory(params['folder_path'])
        _need(before['context'] == active['expected_context'] and params['item_index'] == index
              and folder == child / f'original-grade-{index + 1}'
              and params['record_frame'] == row['start'] + row['duration'] // 2
              and all(params[k] == row[k] for k in ('timeline_item_id', 'media_pool_item_id')),
              'original export does not match its bound source cut')
        artifact = OfficialGalleryBackend.verify_grade_export(params, value, before, before)
        _need(expected_artifact is None or artifact == expected_artifact, 'previously verified gallery files changed')
        for item in artifact['artifacts']:
            files.read(Path(item['path']), root=folder, expected=item['sha256'], native_artifact=True)
        originals.append(artifact)
    retained = [item for export in originals for item in export['artifacts']]
    _need(backup is not None and len(originals) == len(_rows(live_readbacks[0]))
          and ready['retained_gallery_artifacts'] == retained, 'original-grade evidence changed or is incomplete')
    files.finish()
    return {'project_backup': backup, 'originals': originals, 'failed_child_job_id': child.name,
            'prepared_sha256': claim['prepared_sha256'], 'snapshot': live_readbacks[0]}


def resumable_original_color_archive(job, digest):
    """Cheap selection for the job view. Execution revalidates under the host lease."""
    import os
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION, DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_task_backend import _read

    job = Path(job)
    if any(os.path.lexists(job.parent / name) for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION, DELIVERY_RETIREMENT_BLOCKER)):
        return None
    if os.path.lexists(job / 'source-color-original-continuation.json'):
        return None
    found = list(job.glob('native-official-original-grade-ack-recovery-*/authority-retirement.json'))
    if len(found) != 1:
        return None
    try:
        archive = _directory(found[0].parent)
        ready = _read(archive / 'ready.json', 1024 * 1024)
        claim = _read(job / 'source-color-execution-claim.json')
        current = _read(job / 'source-color-execution-current.json')
        failed = job.parent / claim['child_job_id'] / 'source-color-operation.json'
        if (ready['plan_sha256'] == digest and ready['job_id'] == job.name
                and ready['failed_child'] == claim['child_job_id'] and current['receipt_path'] == str(failed)
                and re.fullmatch(r'openmontage-app-[a-f0-9]{32}', claim['child_job_id'])
                and current['receipt_sha256'] == ready['anchored_journal_sha256'][str(failed)]
                and _read(found[0])['status'] == 'original_authority_archived'):
            return archive
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


async def inspect_original_color_checkpoint(workspace, plan_path, digest, prepared_path, archive):
    """Check the archived checkpoint against two current official native reads."""
    from scripts.openmontage_source_color_execution import verify_native

    backend = OfficialColorApplyBackend(workspace, plan_path, digest, prepared_path)
    backend.directory = backend.job / backend.directory.name.replace('color-execution', 'color-original-checkpoint')
    backend.purpose = 'inspect_original_color_checkpoint'
    async with backend:
        context = {'project_id': backend.owned_project_id, 'timeline_id': backend.parent_id}
        reads = [await backend._snapshot(expected=context, full=True) for _ in range(2)]
        result = verify_original_color_checkpoint(backend.job, digest, archive, reads)
        _need(result['prepared_sha256'] == backend.prepared_sha and backend.sequence == 0,
              'checkpoint differs from the current official preparation')
        for cut, export in zip(_rows(reads[0]), result['originals'], strict=True):
            grade = next(item for item in export['artifacts'] if item['format'] == 'drx')
            _need(_Files().read(grade['path'], root=backend.job.parent, expected=grade['sha256'], native_artifact=True)
                  == grade['sha256'], 'checkpoint grade artifact changed')
            verify_native('neutral', grade['path'], str(cut['start'] + cut['duration'] // 2))
        backend._check_anchors()
        path = backend.directory / 'original-color-checkpoint-verified.json'
        _event(path, {**result, 'native_observations': len(reads), 'native_operations': backend.sequence,
                      'archive_path': str(archive), 'plan_sha256': digest})
    return path


async def continue_original_color_checkpoint(workspace, plan_path, digest, archive):
    """Reuse the original claim, dispatching only operations after the checkpoint."""
    import hashlib
    from scripts.openmontage_preview import load_job
    from scripts.openmontage_source_color_execution import execute_source_color
    from scripts.resolve_color_recovery_publication import _create
    from scripts.resolve_offline_drx import offline_drx
    from scripts.resolve_production_backend import _sha
    from scripts.resolve_task_backend import _read
    from scripts.source_color_registry import _read_regular

    workspace = Path(workspace)
    job, plan, receipt = load_job(workspace, plan_path, digest)
    prepared = _read(job / 'source-color-preparation-current.json')['receipt_path']
    async with OfficialColorApplyBackend(workspace, plan_path, digest, prepared) as backend:
        await backend('resolve_control', 'launch')
        reads = [await backend._snapshot() for _ in range(2)]
        checkpoint = verify_original_color_checkpoint(job, digest, archive, reads)
        child = _directory(job.parent / checkpoint['failed_child_job_id'])
        _need(not any((child / name).exists() or (child / name).is_symlink()
                      for name in ('assembly-plan.json', 'resolve-receipt.json', 'preview-current.json')),
              'continuation would replace existing child output')
        failed = child / 'source-color-operation.json'
        failed_bytes = _read_regular(failed, 1024 * 1024)
        ready = _read(archive / 'ready.json', 1024 * 1024)
        _need(hashlib.sha256(failed_bytes).hexdigest() == ready['anchored_journal_sha256'][str(failed)],
              'failed receipt changed before preservation')
        retained = backend.directory / 'retained-failed-color-operation.json'
        _create(retained, failed_bytes)
        adoption = backend.directory / 'original-color-continuation.json'
        _event(adoption, {'archive_path': str(archive), 'reads': reads,
                          'retained_operation_sha256': _sha(retained)})
        backend._bound_file(retained, _sha(retained))
        backend._bound_file(adoption, _sha(adoption))
        backend.adopt_original_checkpoint(checkpoint, child)
        result = await execute_source_color(backend, offline_drx, workspace, job, plan, receipt, digest, prepared,
            before_publish=backend.before_publish, dci_basis_guard=backend.dci_roundtrip_basis, resume_child=child)
        await backend.verify_publication(result)
        _event(backend.directory / 'business-result.json', {'status': 'source_color_applied_pending_picture_review',
            'result': result, 'plan_sha256': digest, 'native_operations': backend.sequence, 'child_job_id': child.name,
            'registered_timeline_ids': backend.role_ids, 'grade_applied': True, 'visual_verified': False, 'final_film': False,
            'input_anchors': {**backend.anchors, **backend.inputs}, 'execution_files': backend.publication_expected['file_sha256']})
    return result
