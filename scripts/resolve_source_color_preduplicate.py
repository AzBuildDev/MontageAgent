"""Narrow read-only retirement of an audited claimed color attempt.

No assertion of complete historic grade equality, no execution or claim replay.
"""
from pathlib import Path
import hashlib
import json
import os
import re
import uuid

from scripts.resolve_source_color_postclaim import _binary_sha, _path
from scripts.source_color_receipts import read_object_with_sha

MODE = 'failed_source_color_preduplicate_readback'
STATUS = 'source_color_preduplicate_limited_retired'
AUDITED_PIN_COUNT = 221
AUDITED_CODESET = 'de968a1c8b489d89ff7b5776aacd5afdbef372e2a980050345dda6ccdef5bb15'
DCI_PIN_COUNT = 224
DCI_CODESET = 'c7081daff011c7efc42f094e52f74dfae9be6c99462b19f4aa8083cd17795479'
LEGACY_ACTIONS = ('inspect_live', 'commit_picture_review', 'inspect_live', 'inspect_source_color',
                  'inspect_live', 'prepare_source_color', 'inspect_live', 'apply_source_color')
DCI_ACTIONS = ('inspect_live', 'inspect_live', 'inspect_source_color', 'inspect_live',
               'prepare_source_color', 'inspect_live', 'capture_picture', 'commit_picture_review',
               'inspect_live', 'prepare_source_color', 'inspect_live', 'apply_source_color')


def _audited_profile(code_set, pin_count):
    # Closed, independently inspected host implementations. Never infer that an
    # arbitrary failed attempt was preduplicate from its error text alone.
    if code_set == AUDITED_CODESET and pin_count == AUDITED_PIN_COUNT:
        return 9, LEGACY_ACTIONS
    if code_set == DCI_CODESET and pin_count == DCI_PIN_COUNT:
        return 8, DCI_ACTIONS
    raise ValueError('preduplicate host code set has not been audited')


def failed_binding(workspace, plan_path, digest, origin, read):
    from scripts.openmontage_preview import load_job
    from scripts.resolve_internal_queue import FileQueue
    from scripts.resolve_internal_connection import _valid_inspection
    from scripts.openmontage_source_color_preparation import load_inspection, READY
    workspace = Path(workspace).resolve(strict=True)
    job, plan, receipt = load_job(workspace, plan_path, digest)
    if any(receipt.get(k) for k in ('style_variant', 'source_color_variant', 'effects_variant', 'retime_variant')):
        raise ValueError('preduplicate recovery requires original plain parent')
    if not isinstance(origin, dict) or set(origin) != {'session_directory', 'session_sha256'}:
        raise ValueError('exact preduplicate origin required')
    directory = Path(origin['session_directory'])
    if (directory.resolve(strict=True) != directory or directory.name != 'session'
            or directory.parent.parent != workspace / 'work'
            or not re.fullmatch(r'resolve-connection-[0-9a-f]{32}', directory.parent.name)):
        raise ValueError('preduplicate origin outside retained connections')
    manifest_path = directory.parent / 'launch_manifest.json'
    manifest, manifest_sha = read_object_with_sha(manifest_path)
    if hashlib.sha256(read(manifest_path)).hexdigest() != manifest_sha:
        raise ValueError('preduplicate manifest changed during reading')
    original = manifest.get('business_binding', {})
    if not isinstance(original, dict):
        raise ValueError('preduplicate business binding must be an object')
    if (manifest.get('session_directory') != str(directory)
            or manifest.get('expected_session_sha256') != origin['session_sha256']
            or original.get('workspace') != str(workspace) or original.get('plan_path') != plan_path
            or original.get('plan_sha256') != digest or 'mode' in original):
        raise ValueError('preduplicate manifest differs from original task')
    pins = manifest.get('expected_code_hashes')
    if not isinstance(pins, dict) or not pins:
        raise ValueError('preduplicate code pins missing')
    relative = {}
    for raw, sha in pins.items():
        path = Path(raw)
        if str(path) != raw or not path.is_absolute() or '..' in path.parts or not re.fullmatch(r'[0-9a-f]{64}', str(sha)):
            raise ValueError('invalid preduplicate source pin')
        relative[str(path.relative_to(workspace))] = sha
    code_set = hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if len(relative) != len(pins):
        raise ValueError('preduplicate host code set has not been audited')
    audited_cut_count, audited_actions = _audited_profile(code_set, len(pins))
    startup_sha = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
    context = {'project_id': receipt['project']['id'], 'timeline_id': receipt['working_timeline']['id']}
    names = list(directory.iterdir())
    if len(names) > 4096:
        raise ValueError('preduplicate origin record limit')
    hashes = {str(p): _binary_sha(p) for p in names}
    expected = {'session.json', 'host-started.json', 'host-stopped.json'}
    failed, checks, timings, requests, outputs, output_times = [], [], [], [], {}, {}
    with FileQueue.open(directory) as queue:
        queue.verify_session(origin['session_sha256'])
        start, stop = queue.get_host_record('started'), queue.get_host_record('stopped')
        if (queue.context != context or manifest.get('session_id') != queue.session_id
                or start is None or stop is None or queue.get_host_record('cancelled') is not None):
            raise ValueError('preduplicate host must be stopped in original context')
        for record in (start, stop):
            detail = record['details']
            if (detail.get('startup_manifest_sha256') != startup_sha
                    or detail.get('business_plan_path') != plan_path
                    or detail.get('business_plan_sha256') != digest
                    or detail.get('session_id') != queue.session_id
                    or detail.get('session_sha256') != queue.session_sha256):
                raise ValueError('preduplicate host provenance mismatch')
        detail = stop['details']
        if (detail.get('failed_business_action') != 'apply_source_color'
                or detail.get('business_error_type') != 'ExceptionGroup'
                or detail.get('last_response_status') != 'unknown' or detail.get('cleanup_errors') != []
                or detail.get('status') != 'new_working_copy_reconnect_required'):
            raise ValueError('unsupported claimed preduplicate failure')
        for path in sorted(p for p in names if p.name.startswith('request-')):
            if not re.fullmatch(r'request-[0-9a-f]{32}\.json', path.name):
                raise ValueError('invalid preduplicate request filename')
            request = queue._request(queue._read(path.name))
            rid = request['request_id']
            expected.update({path.name, 'started-' + rid + '.json', 'response-' + rid + '.json'})
            response, begun = queue._response(request), queue._started(request)
            payload, params = request['payload'], request['payload']['params']
            if (path.name != 'request-' + rid + '.json' or response is None or begun is None
                    or payload['tool'] != 'openmontage_business'
                    or params.get('plan_path') != plan_path or params.get('plan_sha256') != digest
                    or not request['created_at'] <= begun['started_at'] <= response['completed_at']):
                raise ValueError('pending or foreign preduplicate request')
            timings.append((rid, begun['started_at'], response['completed_at']))
            requests.append(request)
            action = payload['action']
            if request['created_at'] > output_times.get(action, float('-inf')):
                outputs[action] = response['result']
                output_times[action] = request['created_at']
            if action == 'apply_source_color' and response['status'] == 'unknown':
                if set(params) != {'plan_path', 'plan_sha256', 'prepared_receipt_path'}:
                    raise ValueError('invalid preduplicate failed request')
                failed.append((rid, params['prepared_receipt_path']))
            elif action in {'inspect_live', 'inspect_source_color', 'prepare_source_color', 'commit_picture_review',
                            *({'capture_picture'} if audited_actions == DCI_ACTIONS else set())} and response['status'] == 'ok':
                if not isinstance(response['result'], dict):
                    raise ValueError('successful preduplicate response must be an object')
                from scripts.resolve_internal_transport import validate_business_params
                validate_business_params(action, params)
                if action == 'inspect_live':
                    if not _valid_inspection(response['result'], context):
                        raise ValueError('invalid original live inspection')
                    checks.append(response['result'])
            else:
                raise ValueError('other write or unknown operation prevents preduplicate recovery')
        if len(failed) != 1 or not checks or {p.name for p in names} != expected:
            raise ValueError('one final failed request with complete envelopes required')
        ordered_times = sorted(timings, key=lambda row: row[1])
        if any(left[2] > right[1] for left, right in zip(ordered_times, ordered_times[1:])):
            raise ValueError('preduplicate host operations overlap')
        final_start = next(s for rid, s, _ in timings if rid == failed[0][0])
        if any(e > final_start for rid, _, e in timings if rid != failed[0][0]):
            raise ValueError('preduplicate unknown was not final')
    if len(requests) != len(audited_actions):
        raise ValueError('audited preduplicate origin requires its exact envelope count')
    ordered_actions = [r['payload']['action'] for r in sorted(requests, key=lambda r: r['created_at'])]
    if tuple(ordered_actions) != audited_actions:
        raise ValueError('preduplicate origin action sequence differs from audited failure')
    for raw, sha in original.get('artifact_sha256', {}).items():
        path = _path(raw, job)
        if _binary_sha(path) != sha:
            raise ValueError('original preduplicate artifact changed')
        hashes[raw] = sha
    if not {str(job / n) for n in ('assembly-plan.json', 'resolve-receipt.json')} <= hashes.keys():
        raise ValueError('original preduplicate artifact pins missing')
    def obj(path):
        value, sha = read_object_with_sha(path)
        if _binary_sha(path) != sha:
            raise ValueError('preduplicate artifact changed during reading')
        hashes[str(path)] = sha
        return value
    hashes[str(manifest_path)] = _binary_sha(manifest_path)
    claim = obj(_path(str(job / 'source-color-execution-claim.json'), job))
    if (set(claim) != {'child_job_id', 'prepared_sha256'}
            or not re.fullmatch(r'openmontage-app-[0-9a-f]{32}', str(claim['child_job_id']))):
        raise ValueError('invalid claimed child identity')
    child = workspace / 'work' / claim['child_job_id']
    if child == job or child.resolve(strict=True) != child or not child.is_dir():
        raise ValueError('invalid preduplicate child directory')
    if any(os.path.lexists(child / n) for n in ('assembly-plan.json', 'resolve-receipt.json')):
        raise ValueError('published child cannot use preduplicate recovery')
    prepared_path = _path(failed[0][1], job)
    if not re.fullmatch(r'source-color-preparation-[0-9a-f]{32}\.json', prepared_path.name):
        raise ValueError('invalid preparation name')
    prepared = obj(prepared_path)
    prepared_sha = hashes[str(prepared_path)]
    if (prepared.get('status') != READY or prepared.get('plan_sha256') != digest
            or prepared.get('job_id') != job.name or prepared.get('look') != 'natural_sdr'
            or prepared.get('blockers') != [] or claim['prepared_sha256'] != prepared_sha):
        raise ValueError('claim/preparation mismatch')
    inspection_path = _path(prepared['inspection_receipt_path'], job)
    inspection, inspection_sha = load_inspection(job, digest, str(inspection_path))
    if obj(inspection_path) != inspection or inspection_sha != prepared['inspection_sha256']:
        raise ValueError('original inspection changed')
    obj(_path(str(job / 'source-color-current.json'), job))
    ordered_requests = sorted(requests, key=lambda r: r['created_at'])
    preparation_request = [r['payload']['params'] for r in ordered_requests if r['payload']['action'] == 'prepare_source_color'][-1]
    if (preparation_request.get('inspection_receipt_path') != str(inspection_path)
            or preparation_request.get('look') != 'natural_sdr'
            or outputs['prepare_source_color'].get('source_color_preparation_path') != str(prepared_path)
            or outputs['prepare_source_color'].get('source_color_preparation_status') != READY
            or outputs['inspect_source_color'].get('source_color_receipt_path') != str(inspection_path)):
        raise ValueError('successful prior preparation does not bind claimed inputs')
    pointer = obj(_path(str(job / 'source-color-execution-current.json'), job))
    if set(pointer) != {'receipt_path', 'receipt_sha256'}:
        raise ValueError('invalid preduplicate operation pointer')
    operation_path = _path(pointer['receipt_path'], child, name='source-color-operation.json')
    operation = obj(operation_path)
    if (pointer['receipt_sha256'] != hashes[str(operation_path)]
            or operation.get('format') != 'openmontage-source-color-execution-1'
            or operation.get('parent_job_id') != job.name or operation.get('plan_sha256') != digest
            or operation.get('receipt_path') != str(operation_path)
            or operation.get('prepared_receipt_path') != str(prepared_path)
            or operation.get('prepared_sha256') != prepared_sha
            or operation.get('status') != 'failed_requires_inspection'
            or operation.get('error') != 'native source color grade verification failed; retained exports require inspection'
            or operation.get('applied') != [] or operation.get('grade_applied') is not False
            or any(k in operation for k in ('mutation_attempted', 'working_timeline', 'original_grade_paths'))
            or operation.get('visual_verified') is not False or operation.get('final_film') is not False):
        raise ValueError('operation is not the audited incomplete original-neutral failure')
    count = len(plan['shots'])
    if count != audited_cut_count or [r.get('cut_index') for r in prepared['cuts']] != list(range(1, count + 1)):
        raise ValueError('audited parent needs its exact complete prepared cuts')
    for key in ('review_candidates', 'review_geometry', 'before_grades'):
        if not isinstance(prepared.get(key), list) or len(prepared[key]) != count:
            raise ValueError('incomplete preduplicate parent baseline')
    if prepared['review_timeline'].get('id') != context['timeline_id']:
        raise ValueError('prepared timeline context mismatch')
    child_names = set(p.name for p in child.iterdir())
    # A retirement marker is independently validated and not part of the
    # immutable original attempt. All other unexpected child output blocks.
    if child_names - {'source-color-operation.json', 'BeforeTechnicalColor.drp', 'original-grade-1', 'source-color-quarantine.json'}:
        raise ValueError('unexpected child artifacts prevent preduplicate recovery')
    backup = _path(operation['project_backup'], child, name='BeforeTechnicalColor.drp')
    hashes[str(backup)] = _binary_sha(backup)
    export_dir = child / 'original-grade-1'
    if export_dir.resolve(strict=True) != export_dir or not export_dir.is_dir():
        raise ValueError('invalid retained first grade export')
    exports = list(export_dir.iterdir())
    if len(exports) != 2 or sorted(p.suffix for p in exports) != ['.drx', '.png']:
        raise ValueError('audited first grade export is incomplete')
    for path in exports:
        hashes[str(path)] = _binary_sha(path)
    # Pin explicit review evidence as well as source inspection/recipes.
    from scripts.openmontage_preview import checked_picture
    checked_picture(job, receipt)
    for path in [job / 'picture-check-current.json']:
        check_pointer = obj(_path(str(path), job))
        obj(_path(check_pointer['receipt_path'], job))
        if (outputs['commit_picture_review'].get('status') != 'picture_checked'
                or outputs['commit_picture_review'].get('receipt_path') != check_pointer['receipt_path']):
            raise ValueError('prior picture check does not bind current review receipt')
    if audited_actions == DCI_ACTIONS:
        # This audited host captured the samples before the actual human check.
        # Pin both preparation receipts and the complete capture, including its
        # local frames; retirement cannot silently adopt later evidence.
        preparation_index = 0
        for request in ordered_requests:
            if request['payload']['action'] == 'prepare_source_color':
                response = json.loads(read(directory / ('response-' + request['request_id'] + '.json')))
                prior_path = _path(response['result']['source_color_preparation_path'], job)
                prior = obj(prior_path)
                if (prior.get('inspection_receipt_path') != str(inspection_path)
                        or prior.get('inspection_sha256') != inspection_sha
                        or prior.get('job_id') != job.name or prior.get('plan_sha256') != digest
                        or prior.get('look') != 'natural_sdr'
                        or (preparation_index == 0 and (prior.get('status') != 'source_color_preparation_blocked'
                            or prior.get('blockers') != [{'code': 'picture_review_required', 'cut_indices': []}]))
                        or (preparation_index == 1 and (prior.get('status') != READY or prior.get('blockers') != []))):
                    raise ValueError('earlier audited preparation differs')
                preparation_index += 1
        capture = outputs['capture_picture']
        capture_path = Path(capture.get('receipt_path', ''))
        if (capture_path.name != 'operation.json' or capture_path.parent.parent != job
                or not re.fullmatch(r'preview-[0-9a-f]{32}', capture_path.parent.name)
                or capture.get('frame_capture_receipt') != str(capture_path)
                or capture.get('status') != 'frames_ready_for_review'
                or capture.get('job_id') != job.name or capture.get('plan_sha256') != digest
                or obj(_path(str(capture_path), capture_path.parent)) != capture):
            raise ValueError('audited picture capture differs')
        from scripts.openmontage_preview import _picture_candidate_basis
        if (capture.get('review_timeline') != prepared['review_timeline']
                or capture.get('review_geometry') != prepared['review_geometry']
                or [_picture_candidate_basis(c) for c in capture.get('review_candidates', [])]
                   != [_picture_candidate_basis(c) for c in prepared['review_candidates']]
                or len(capture.get('frames', [])) != count * 3):
            raise ValueError('audited capture baseline differs')
        for frame in capture['frames']:
            path = _path(frame['path'], capture_path.parent / 'frames')
            hashes[str(path)] = _binary_sha(path)
    for cut in prepared['cuts']:
        for recipe in (cut.get('recipe'), cut.get('recipe', {}).get('source_conversion')):
            if recipe and recipe.get('path'):
                path = Path(recipe['path'])
                sha = _binary_sha(path)
                if sha != recipe['sha256']:
                    raise ValueError('approved source recipe changed')
                hashes[str(path)] = sha
    if {str(p) for p in directory.iterdir()} != {str(p) for p in names}:
        raise ValueError('preduplicate origin record set changed')
    for raw, sha in hashes.items():
        if _binary_sha(Path(raw)) != sha:
            raise ValueError('preduplicate evidence changed while binding')
    return {'workspace': str(workspace), 'plan_path': plan_path, 'plan_sha256': digest,
            'mode': MODE, 'context': context, 'origin': dict(origin), 'failed_request_id': failed[0][0],
            'child_job_id': child.name, 'prepared_receipt_path': str(prepared_path), 'prepared_sha256': prepared_sha,
            'target_timeline_name': 'OpenMontage Natural SDR ' + child.name[-12:],
            'audited_codeset': code_set, 'artifact_sha256': hashes}


def _binding_sha(binding):
    return hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _retirement_path(binding):
    return Path(binding['plan_path']).parent / ('source-color-preduplicate-retirement-' + binding['failed_request_id'] + '.json')


def _validate_value(binding, value):
    if (not isinstance(value, dict) or value.get('status') != STATUS
            or value.get('binding_sha256') != _binding_sha(binding)
            or value.get('context') != binding['context'] or value.get('origin') != binding['origin']
            or value.get('failed_request_id') != binding['failed_request_id']
            or value.get('limited_baseline_verified') is not True or value.get('target_duplicate_absent') is not True
            or value.get('full_grade_parameters_verified') is not False
            or value.get('source_timeline_full_state_verified') is not False
            or value.get('original_outcome') != 'unknown' or value.get('execution_authorized') is not False
            or value.get('original_preparation_replay_forbidden') is not True or value.get('final_film') is not False
            or value.get('recovery_scope') != 'independent_fresh_task'):
        raise ValueError('invalid limited preduplicate retirement')
    from scripts.openmontage_preview import _picture_candidate_basis
    from scripts.openmontage_preview import load_job
    job, _, receipt = load_job(
        Path(binding['workspace']), binding['plan_path'], binding['plan_sha256'])
    prepared = read_object_with_sha(Path(binding['prepared_receipt_path']))[0]
    inspection = read_object_with_sha(Path(prepared['inspection_receipt_path']))[0]
    expected = {'timeline': prepared['review_timeline'], 'geometry': prepared['review_geometry'],
                'grades': prepared['before_grades'], 'pipeline': prepared['pipeline'],
                'native_sources': inspection['native_source_bindings'],
                'candidate_basis': [_picture_candidate_basis(c) for c in prepared['review_candidates']]}
    if value.get('limited_baseline') != expected or value.get('target_timeline_name') != binding['target_timeline_name']:
        raise ValueError('retired limited baseline differs from preparation')
    _validate_rows(value.get('timelines'), value.get('timeline_count'), receipt, binding)


def validate_retirement(binding, value, read):
    _validate_value(binding, value)
    if read_object_with_sha(_retirement_path(binding))[0] != value:
        raise ValueError('preduplicate retirement changed')
    for directory in (Path(binding['plan_path']).parent,
                      Path(binding['workspace']) / 'work' / binding['child_job_id']):
        if read_object_with_sha(directory / 'source-color-quarantine.json')[0] != {
                'retirement_path': str(_retirement_path(binding)),
                'retirement_sha256': _binary_sha(_retirement_path(binding))}:
            raise ValueError('preduplicate quarantine marker changed')
    if failed_binding(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin'], read) != binding:
        raise ValueError('retired preduplicate origin changed')


def _publish_once(path, value):
    from scripts.resolve_internal_connection import _new
    try:
        _new(path, value)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except FileExistsError:
        if read_object_with_sha(path)[0] != value:
            raise ValueError('immutable preduplicate retirement differs')


def reject_retired_job(job):
    if os.path.lexists(Path(job) / 'source-color-quarantine.json') or any(Path(job).glob('source-color-preduplicate-retirement-*.json')):
        raise ValueError('preduplicate failure retired; only independent fresh tasks are allowed')


def _validate_rows(rows, count, receipt, binding):
    if (type(count) is not int or not 2 <= count <= 10000 or not isinstance(rows, list)
            or len(rows) != count or any(not isinstance(r, dict) for r in rows)
            or [r.get('index') for r in rows] != list(range(1, count + 1))
            or any(not isinstance(r.get('id'), str) or not r['id'] or not isinstance(r.get('name'), str) for r in rows)
            or len({r.get('id') for r in rows}) != count
            or any(r['name'] == binding['target_timeline_name'] for r in rows)):
        raise ValueError('complete timeline list or absent duplicate could not be proved')
    if receipt['source_timeline']['id'] == receipt['working_timeline']['id']:
        raise ValueError('parent source and working identities overlap')
    for identity in (receipt['source_timeline'], receipt['working_timeline']):
        if len([r for r in rows if r['id'] == identity['id'] and r['name'] == identity['name']]) != 1:
            raise ValueError('original source/working timeline identity is ambiguous')


async def inspect_failed(call, binding, read):
    from scripts.openmontage_preview import load_job, inspect_live, same_picture_candidates, _picture_candidate_basis
    from scripts.openmontage_source_color_job import _raw_pipeline, _native_sources
    from scripts.openmontage_style import read_grades
    from scripts.openmontage_audio import audio_tracks
    def rebind():
        if failed_binding(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin'], read) != binding:
            raise ValueError('preduplicate origin changed during readback')
    rebind()
    target = _retirement_path(binding)
    if os.path.lexists(target):
        value = read_object_with_sha(target)[0]
        _validate_value(binding, value)
        for directory in (Path(binding['plan_path']).parent,
                          Path(binding['workspace']) / 'work' / binding['child_job_id']):
            _publish_once(directory / 'source-color-quarantine.json',
                {'retirement_path': str(target), 'retirement_sha256': _binary_sha(target)})
        validate_retirement(binding, value, read)
        return value
    job, plan, receipt = load_job(Path(binding['workspace']), binding['plan_path'], binding['plan_sha256'])
    prepared = read_object_with_sha(Path(binding['prepared_receipt_path']))[0]
    inspection = read_object_with_sha(Path(prepared['inspection_receipt_path']))[0]
    async def lists():
        project = await call('project_manager', 'get_current')
        current = await call('timeline', 'get_current')
        summary = await call('project_manager', 'project_settings_snapshot')
        rows = (await call('timeline', 'list'))['timelines']
        count = summary.get('timeline_count')
        if project.get('id') != binding['context']['project_id'] or current.get('id') != binding['context']['timeline_id']:
            raise ValueError('project context differs from original parent')
        _validate_rows(rows, count, receipt, binding)
        return rows
    before = await lists()
    observations = []
    for phase in ('before', 'after'):
        actual = await inspect_live(call, receipt, evidence_root=job / ('preduplicate-readback-' + uuid.uuid4().hex))
        timeline, candidates, geometry = actual
        grades, pipeline = await read_grades(call, candidates), await _raw_pipeline(call)
        native = await _native_sources(call, candidates, plan['shots'])
        if (timeline != prepared['review_timeline'] or not same_picture_candidates(candidates, prepared['review_candidates'])
                or geometry != prepared['review_geometry'] or grades != prepared['before_grades']
                or pipeline != prepared['pipeline'] or pipeline != inspection['pipeline']
                or native != inspection['native_source_bindings'] or any(r['items'] for r in await audio_tracks(call))):
            raise ValueError('available parent baseline changed')
        observations.append({'timeline': timeline, 'geometry': geometry, 'grades': grades, 'pipeline': pipeline,
                             'native_sources': native, 'candidate_basis': [_picture_candidate_basis(c) for c in candidates]})
        rebind()
    after = await lists()
    if before != after or observations[0] != observations[1]:
        raise ValueError('timeline list or limited parent baseline changed during readback')
    rebind()
    value = {'status': STATUS, 'context': binding['context'], 'origin': binding['origin'],
             'binding_sha256': _binding_sha(binding), 'failed_request_id': binding['failed_request_id'],
             'limited_baseline_verified': True, 'target_duplicate_absent': True,
             'full_grade_parameters_verified': False, 'source_timeline_full_state_verified': False,
             'target_timeline_name': binding['target_timeline_name'], 'timelines': before, 'timeline_count': len(before),
             'limited_baseline': observations[0], 'original_outcome': 'unknown', 'execution_authorized': False,
             'original_preparation_replay_forbidden': True, 'recovery_scope': 'independent_fresh_task', 'final_film': False}
    _validate_value(binding, value)
    _publish_once(target, value)
    for directory in (job, Path(binding['workspace']) / 'work' / binding['child_job_id']):
        _publish_once(directory / 'source-color-quarantine.json',
            {'retirement_path': str(target), 'retirement_sha256': _binary_sha(target)})
    validate_retirement(binding, value, read)
    return value
