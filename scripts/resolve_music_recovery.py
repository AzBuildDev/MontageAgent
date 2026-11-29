"""Inspect-only connection for one stopped soundtrack append outcome."""
import hashlib
import json
from pathlib import Path
import re

MODE = 'failed_music_readback'
STATUS = 'music_failed_readback_verified'
AUDITED_LEGACY_CODESET = '346e3d493fea23a58fa8136c24743e278bcb99099dedacaae30468c72d2b7c4a'


def _code_set(pins, workspace):
    relative = {}
    if not isinstance(pins, dict) or not pins:
        raise ValueError('failed soundtrack code pins missing')
    for raw, digest in pins.items():
        path = Path(raw)
        if (not path.is_absolute() or '..' in path.parts or not re.fullmatch('[0-9a-f]{64}', str(digest))):
            raise ValueError('invalid failed soundtrack code provenance')
        relative[str(path.relative_to(workspace))] = digest
    return hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def failed_binding(workspace, plan_path, digest, origin, read):
    from scripts.resolve_internal_queue import FileQueue
    from scripts.openmontage_preview import load_job
    from scripts.openmontage_audio_recovery import failed_attempt
    from scripts.resolve_internal_host import startup_code_hashes
    workspace = Path(workspace).resolve(strict=True)
    job, _, receipt = load_job(workspace, plan_path, digest)
    if not isinstance(origin, dict) or set(origin) != {'session_directory', 'session_sha256'}:
        raise ValueError('exact failed soundtrack session origin required')
    directory = Path(origin['session_directory'])
    if (directory.resolve(strict=True) != directory or directory.name != 'session'
            or directory.parent.parent != workspace / 'work'
            or not re.fullmatch('resolve-connection-[0-9a-f]{32}', directory.parent.name)):
        raise ValueError('failed soundtrack origin is outside retained connection')
    manifest_path = directory.parent / 'launch_manifest.json'
    manifest = json.loads(read(manifest_path))
    startup = manifest.get('business_binding', {})
    if (manifest.get('session_directory') != str(directory)
            or manifest.get('expected_session_sha256') != origin['session_sha256']
            or startup.get('workspace') != str(workspace) or startup.get('plan_path') != plan_path
            or startup.get('plan_sha256') != digest or 'mode' in startup):
        raise ValueError('failed soundtrack manifest task binding mismatch')
    codeset = _code_set(manifest.get('expected_code_hashes'), workspace)
    if codeset not in {AUDITED_LEGACY_CODESET, _code_set(startup_code_hashes(), workspace)}:
        raise ValueError('failed soundtrack source code set has not been audited')
    artifacts = startup.get('artifact_sha256')
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError('failed soundtrack original artifact pins missing')
    for raw, expected in artifacts.items():
        path = Path(raw)
        if (path.parent != job or path.resolve() != path
                or hashlib.sha256(read(path)).hexdigest() != expected):
            raise ValueError('failed soundtrack startup artifact changed')
    pins = manifest['expected_code_hashes']
    startup_sha = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
    context = {'project_id': receipt['project']['id'], 'timeline_id': receipt['working_timeline']['id']}
    failed = []
    with FileQueue.open(directory) as queue:
        queue.verify_session(origin['session_sha256'])
        stopped = queue.get_host_record('stopped')
        started = queue.get_host_record('started')
        if (queue.context != context or not stopped or not started
                or stopped['details'].get('failed_business_action') != 'apply_music'
                or stopped['details'].get('business_plan_path') != plan_path
                or stopped['details'].get('business_plan_sha256') != digest
                or stopped['details'].get('business_error_type') != 'ValueError'
                or stopped['details'].get('last_response_status') != 'unknown'
                or stopped['details'].get('cleanup_errors') != []
                or started['details'].get('startup_manifest_sha256') != startup_sha):
            raise ValueError('failed soundtrack host is not stopped with exact task provenance')
        names = list(directory.iterdir())
        if len(names) > 4096:
            raise ValueError('failed soundtrack record limit exceeded')
        allowed_names = {'session.json', 'host-started.json', 'host-stopped.json'}
        for path in names:
            if not re.fullmatch('request-[0-9a-f]{32}\\.json', path.name):
                continue
            request = queue._request(queue._read(path.name))
            identity = request['request_id']
            response, begin = queue._response(request), queue._started(request)
            allowed_names.update({path.name, 'response-' + identity + '.json', 'started-' + identity + '.json'})
            if not response or not begin:
                raise ValueError('failed soundtrack session contains unbound pending work')
            payload = request['payload']
            if (payload.get('tool') != 'openmontage_business'
                    or payload.get('params', {}).get('plan_path') != plan_path
                    or payload.get('params', {}).get('plan_sha256') != digest):
                raise ValueError('failed soundtrack session contains foreign task work')
            if response['status'] == 'unknown':
                if payload.get('action') != 'apply_music':
                    raise ValueError('another native outcome remains unknown')
                failed.append(request)
            elif response['status'] != 'ok' or payload.get('action') not in {'inspect_live', 'commit_picture_review'}:
                raise ValueError('failed soundtrack session contains unsupported earlier work')
        if len(failed) != 1 or {p.name for p in names} - allowed_names:
            raise ValueError('failed soundtrack requires exactly one retained unknown append')
    request = failed[0]
    prepared_path = request['payload']['params'].get('music_receipt_path')
    attempt_pointer = job / 'music-apply-attempt.json'
    attempt_path = json.loads(read(attempt_pointer))['receipt_path']
    attempt, _ = failed_attempt(job, digest, attempt_path)
    if attempt.get('music_receipt_path') != prepared_path:
        raise ValueError('failed soundtrack request differs from native append receipt')
    files = {str(path): hashlib.sha256(read(path)).hexdigest() for path in names}
    for path in [manifest_path, attempt_pointer, Path(attempt_path), Path(prepared_path)]:
        files[str(path)] = hashlib.sha256(read(path)).hexdigest()
    return {'workspace': str(workspace), 'plan_path': plan_path, 'plan_sha256': digest, 'mode': MODE,
            'origin': origin, 'context': context, 'failed_request_id': request['request_id'],
            'failed_receipt_path': attempt_path, 'artifact_sha256': files}


async def inspect_failed(call, binding, read):
    from scripts.openmontage_audio_recovery import reinspect_applied_music, recovered_application, failed_attempt
    from scripts.openmontage_preview import load_job, inspect_live
    workspace = Path(binding['workspace'])
    if failed_binding(workspace, binding['plan_path'], binding['plan_sha256'], binding['origin'], read) != binding:
        raise ValueError('failed soundtrack recovery evidence changed')
    job, _, receipt = load_job(workspace, binding['plan_path'], binding['plan_sha256'])
    failed, _ = failed_attempt(job, binding['plan_sha256'], binding['failed_receipt_path'])
    result = recovered_application(job, binding['plan_sha256'], failed)
    if result is None:
        result = await reinspect_applied_music(call, job, receipt, binding['plan_sha256'], binding['failed_receipt_path'])
    else:
        # A lost recovery response is read back without creating another import.
        from scripts.openmontage_preview import final_audio_binding
        await final_audio_binding(call, job, receipt, binding['plan_sha256'], 'prepared_music',
                                  await call('timeline', 'get_current'))
    current, candidates, geometry = await inspect_live(call, receipt)
    return {'status': STATUS, 'context': binding['context'], 'current': current,
            'candidates': candidates, 'geometry': geometry, 'failed_request_id': binding['failed_request_id'],
            'music_recovery_receipt_path': result['receipt_path'], 'original_outcome': 'unknown',
            'original_import_replay_forbidden': True, 'native_edits_performed': False,
            'execution_authorized': False, 'final_film': False}


def validate_recovery(binding, result):
    from scripts.openmontage_audio_recovery import failed_attempt, recovered_application
    job = Path(binding['plan_path']).parent
    failed, _ = failed_attempt(job, binding['plan_sha256'], binding['failed_receipt_path'])
    recovery = recovered_application(job, binding['plan_sha256'], failed)
    if (not recovery or result.get('music_recovery_receipt_path') != recovery['receipt_path']
            or result.get('failed_request_id') != binding['failed_request_id']
            or result.get('context') != binding['context']):
        raise ValueError('failed soundtrack connection recovery is not receipt-bound')
