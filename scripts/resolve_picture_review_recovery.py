"""Inspect one stopped picture-review failure; never replay or approve it."""
from pathlib import Path
import hashlib
import json
import os
import stat
import re
import uuid

MODE = 'failed_picture_review_readback'
STATUS = 'picture_review_failed_readback'
# Audited native commit path used INSPECT_NATIVE_ALLOWLIST only. This digest
# covers every relative source pin, not a self-reported operation name.
AUDITED_CODESET = '3f5ea8cfd294b2b7177f1c348cf37c710a7d17075cc91cc16a88e55fb715e4d4'


def _artifact_sha(path, read):
    # Resolve exports PNGs with mode 0666. Hash pixels without changing them;
    # ordinary JSON envelopes still use the caller's stricter metadata reader.
    if path.suffix.lower() != '.png':
        return hashlib.sha256(read(path)).hexdigest()
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError('noncanonical review pixel path')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_size > 128 * 1024 * 1024:
            raise ValueError('unsafe review pixel file')
        digest = hashlib.sha256()
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(chunk)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('review pixels changed during hashing')
        return digest.hexdigest()
    finally:
        os.close(fd)


def failed_binding(workspace, plan_path, digest, origin, read):
    from scripts.resolve_internal_queue import FileQueue
    from scripts.openmontage_preview import load_job, load_picture_review
    from scripts.resolve_internal_connection import _valid_inspection
    workspace = Path(workspace).resolve(strict=True)
    job, _, receipt = load_job(workspace, plan_path, digest)
    if any(receipt.get(k) for k in ('style_variant', 'source_color_variant', 'effects_variant', 'retime_variant')):
        raise ValueError('picture recovery only supports the audited plain assembled job')
    if not isinstance(origin, dict) or set(origin) != {'session_directory', 'session_sha256'}:
        raise ValueError('exact failed picture origin required')
    directory = Path(origin['session_directory'])
    if (not directory.is_absolute() or directory.resolve(strict=True) != directory
            or directory.name != 'session' or directory.parent.parent != workspace / 'work'
            or not re.fullmatch(r'resolve-connection-[0-9a-f]{32}', directory.parent.name)):
        raise ValueError('picture origin outside retained connection')
    manifest_path = directory.parent / 'launch_manifest.json'
    manifest = json.loads(read(manifest_path))
    startup = manifest.get('business_binding', {})
    if (manifest.get('session_directory') != str(directory)
            or manifest.get('expected_session_sha256') != origin['session_sha256']
            or startup.get('workspace') != str(workspace) or startup.get('plan_path') != plan_path
            or startup.get('plan_sha256') != digest or 'mode' in startup):
        raise ValueError('failed picture manifest task binding mismatch')
    pins = manifest.get('expected_code_hashes')
    if not isinstance(pins, dict) or not pins:
        raise ValueError('failed picture code pins missing')
    relative = {}
    for raw, sha in pins.items():
        path = Path(raw)
        if (not path.is_absolute() or '..' in path.parts
                or re.fullmatch(r'[0-9a-f]{64}', str(sha)) is None):
            raise ValueError('invalid picture code provenance')
        relative[str(path.relative_to(workspace))] = sha
    code_set = hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if code_set != AUDITED_CODESET:
        raise ValueError('failed picture code set has not been audited')
    startup_sha = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
    context = {'project_id': receipt['project']['id'], 'timeline_id': receipt['working_timeline']['id']}
    names = list(directory.iterdir())
    if len(names) > 4096:
        raise ValueError('failed picture record limit exceeded')
    files = {str(p): hashlib.sha256(read(p)).hexdigest() for p in names}
    expected_names = {'session.json', 'host-started.json', 'host-stopped.json'}
    failed, inspections, times = [], [], []
    with FileQueue.open(directory) as queue:
        queue.verify_session(origin['session_sha256'])
        started, stopped = queue.get_host_record('started'), queue.get_host_record('stopped')
        if (queue.context != context or started is None or stopped is None
                or queue.get_host_record('cancelled') is not None
                or manifest.get('session_id') != queue.session_id):
            raise ValueError('failed picture host must be stopped in original context')
        for record in (started, stopped):
            detail = record['details']
            if (detail.get('startup_manifest_sha256') != startup_sha
                    or detail.get('business_plan_path') != plan_path
                    or detail.get('business_plan_sha256') != digest
                    or detail.get('session_id') != queue.session_id
                    or detail.get('session_sha256') != queue.session_sha256):
                raise ValueError('failed picture host provenance mismatch')
        detail = stopped['details']
        if (detail.get('cleanup_errors') != [] or detail.get('failed_business_action') != 'commit_picture_review'
                or detail.get('business_error_type') != 'ValueError'
                or detail.get('last_response_status') != 'unknown' or detail.get('status') != 'request_unknown'):
            raise ValueError('unsupported picture failure provenance')
        for path in sorted(p for p in names if p.name.startswith('request-')):
            if not re.fullmatch(r'request-[0-9a-f]{32}\.json', path.name):
                raise ValueError('invalid retained picture request name')
            request = queue._request(queue._read(path.name))
            rid = request['request_id']
            expected_names.update({path.name, 'started-' + rid + '.json', 'response-' + rid + '.json'})
            response, begun = queue._response(request), queue._started(request)
            payload, params = request['payload'], request['payload']['params']
            if (path.name != 'request-' + rid + '.json' or response is None or begun is None
                    or payload['tool'] != 'openmontage_business'
                    or params.get('plan_path') != plan_path or params.get('plan_sha256') != digest
                    or not request['created_at'] <= begun['started_at'] <= response['completed_at']):
                raise ValueError('pending, foreign or malformed picture request')
            times.append((rid, begun['started_at'], response['completed_at']))
            if payload['action'] == 'commit_picture_review' and response['status'] == 'unknown':
                if set(params) != {'plan_path', 'plan_sha256', 'reviews', 'ai_report_path'}:
                    raise ValueError('invalid failed picture parameters')
                failed.append((rid, params))
            elif (payload['action'] != 'inspect_live' or response['status'] != 'ok'
                    or set(params) != {'plan_path', 'plan_sha256'}
                    or not _valid_inspection(response['result'], context)):
                raise ValueError('other write or unresolved work prevents picture recovery')
            else:
                inspections.append(response['result'])
        if len(failed) != 1 or not inspections or {p.name for p in names} != expected_names:
            raise ValueError('one final failed review and complete inspection envelopes required')
        failed_start = next(start for rid, start, _ in times if rid == failed[0][0])
        if any(end > failed_start for rid, _, end in times if rid != failed[0][0]):
            raise ValueError('picture failure was not the final operation')
    rid, params = failed[0]
    capture, current = load_picture_review(job, digest, params['reviews'])
    # Bind all capture and source-independent review evidence, including pixels.
    extra = [Path(plan_path), job / 'resolve-receipt.json', manifest_path,
             job / 'preview-current.json', Path(current['frame_capture_receipt'])]
    extra.extend(Path(f['path']) for f in capture['frames'])
    if params['ai_report_path'] is not None:
        report = Path(params['ai_report_path'])
        if report.resolve(strict=True) != report or not report.is_relative_to(job):
            raise ValueError('picture AI report outside task')
        from scripts.openmontage_picture_ai import accepted_ai_reviews
        if accepted_ai_reviews(workspace, plan_path, digest, str(report)) != params['reviews']:
            raise ValueError('failed review differs from original AI report')
        extra.append(report)
    artifacts = startup.get('artifact_sha256')
    if not isinstance(artifacts, dict) or str(plan_path) not in artifacts or str(job / 'resolve-receipt.json') not in artifacts:
        raise ValueError('original picture artifact pins missing')
    for raw, sha in artifacts.items():
        path = Path(raw)
        if path.resolve(strict=True) != path or not path.is_relative_to(job) or hashlib.sha256(read(path)).hexdigest() != sha:
            raise ValueError('original picture artifact changed')
        extra.append(path)
    # A partial disk commit is never treated as absent or complete.
    checks = sorted(job.glob('picture-check-*.json'))
    extra.extend(checks)
    files.update({str(p): _artifact_sha(p, read) for p in extra})
    if {str(p) for p in directory.iterdir()} != {str(p) for p in names}:
        raise ValueError('picture origin record set changed')
    for raw, sha in files.items():
        if _artifact_sha(Path(raw), read) != sha:
            raise ValueError('picture recovery evidence changed during binding')
    return {'workspace': str(workspace), 'plan_path': plan_path, 'plan_sha256': digest,
            'mode': MODE, 'context': context, 'origin': dict(origin), 'failed_request_id': rid,
            'audited_codeset': code_set, 'artifact_sha256': files}


async def inspect_failed(call, binding, read):
    from scripts.openmontage_preview import (load_job, inspect_live, load_picture_review, checked_picture,
        same_picture_candidates, require_exact_capture_clock, _picture_candidate_basis)
    from scripts.resolve_internal_connection import _new
    if failed_binding(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin'], read) != binding:
        raise ValueError('failed picture binding changed')
    job, _, receipt = load_job(Path(binding['workspace']), binding['plan_path'], binding['plan_sha256'])
    directory = Path(binding['origin']['session_directory'])
    request = json.loads(read(directory / ('request-' + binding['failed_request_id'] + '.json')))
    params = request['payload']['params']
    capture, _ = load_picture_review(job, binding['plan_sha256'], params['reviews'])
    timeline, candidates, geometry = await inspect_live(call, receipt,
        evidence_root=job / ("picture-review-readback-" + uuid.uuid4().hex))
    checked = checked_picture(job, receipt)
    existing = list(job.glob('picture-check-*.json'))
    state = 'human_review_required'
    if checked is None:
        if existing:
            raise ValueError('partial picture review receipt requires manual inspection')
    else:
        if (timeline != capture['review_timeline'] or not same_picture_candidates(candidates, capture['review_candidates'])
                or geometry != capture['review_geometry']):
            raise ValueError('checked picture no longer matches original capture')
        if candidates != capture['review_candidates']:
            require_exact_capture_clock(capture)
        method = 'explicitly_adopted_ai_observations' if params['ai_report_path'] else 'explicit_frame_observations'
        expected = {'success': True, 'status': 'repaired_frames_verified', 'review_method': method,
                    'plan_sha256': binding['plan_sha256'], 'timeline_id': timeline['id'],
                    'candidate_count': len(candidates), 'candidates': []}
        if params['ai_report_path']:
            from scripts.production_model import job_binding, model_id
            expected.update(ai_report_path=params['ai_report_path'], model_id=model_id(job_binding(job)), human_frames_viewed=False)
        for index, (candidate, live) in enumerate(zip(candidates, geometry), 1):
            frames = [f for f in capture['frames'] if f['cut_index'] == index]
            if len(frames) != 3:
                raise ValueError('plain capture must have exactly three frames per cut')
            expected['candidates'].append({'timeline_item_id': candidate['timeline_item_id'],
                'frames': [{'absolute_path': f['path'], 'record_frame': f['record_frame']} for f in frames],
                'frame_observations': [r for r in params['reviews'] if r['path'] in {f['path'] for f in frames}],
                'picture_repair': {'verification_status': 'verified', 'status': 'checked_no_change',
                    'timeline_item_id': candidate['timeline_item_id'], 'duplicate_timeline_id': timeline['id'],
                    'transform_after': live['transform'], 'crop_after': live['crop']}})
        if checked != expected:
            raise ValueError('picture receipt does not exactly match original capture and reviews')
        state = 'original_review_receipt_verified'
    if failed_binding(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin'], read) != binding:
        raise ValueError('picture evidence changed during live readback')
    result = {'status': STATUS, 'context': binding['context'], 'failed_request_id': binding['failed_request_id'],
              'plan_sha256': binding['plan_sha256'], 'origin': binding['origin'], 'picture_review_state': state,
              'current': timeline, 'candidates': [_picture_candidate_basis(c) for c in candidates], 'geometry': geometry,
              'original_artifact_sha256': binding['artifact_sha256'],
              'original_outcome': 'unknown', 'original_review_replay_forbidden': True,
              'execution_authorized': False, 'final_film': False}
    target = job / ('picture-review-retired-' + binding['failed_request_id'] + '.json')
    try:
        _new(target, result)
        directory_fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except FileExistsError:
        if json.loads(read(target)) != result:
            raise ValueError('picture retirement changed')
    return result


def validate_retirement(binding, result, read):
    if (not isinstance(result, dict) or result.get('status') != STATUS
            or result.get('context') != binding['context'] or result.get('origin') != binding['origin']
            or result.get('failed_request_id') != binding['failed_request_id']
            or result.get('plan_sha256') != binding['plan_sha256']
            or result.get('original_artifact_sha256') != binding['artifact_sha256']
            or result.get('picture_review_state') not in {'human_review_required', 'original_review_receipt_verified'}
            or result.get('original_outcome') != 'unknown' or result.get('execution_authorized') is not False
            or result.get('original_review_replay_forbidden') is not True or result.get('final_film') is not False):
        raise ValueError('invalid picture retirement')
    target = Path(binding['plan_path']).parent / ('picture-review-retired-' + binding['failed_request_id'] + '.json')
    if json.loads(read(target)) != result:
        raise ValueError('picture retirement not durable')
