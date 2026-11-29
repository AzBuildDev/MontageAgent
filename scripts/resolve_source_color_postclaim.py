"""Evidence binding for post-claim color recovery; never grants execution.

This stage is purely local. A valid bundle still requires native parent/child
isolation readback before any recovery receipt or replacement session is allowed.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat

from scripts.source_color_receipts import read_object_with_sha


def _path(value, parent, *, name=None):
    if not isinstance(value, str):
        raise ValueError('recovery artifact path must be a string')
    path = Path(value)
    if (not path.is_absolute() or '..' in path.parts or path.resolve(strict=True) != path
            or path.parent != parent or (name is not None and path.name != name)):
        raise ValueError('recovery artifact outside its exact bound directory')
    return path


def _binary_sha(path, limit=64 * 1024 * 1024):
    if path.resolve(strict=True) != path:
        raise ValueError('aliased recovery artifact')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit:
            raise ValueError('recovery artifact must be a bounded singly-linked regular file')
        digest = hashlib.sha256()
        remaining = limit + 1
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    def identity(s):
        return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink)
    if remaining == 0 or identity(before) != identity(after) or identity(after) != identity(path.lstat()):
        raise ValueError('recovery artifact changed during read')
    return digest.hexdigest()


def bind_artifacts(workspace, plan_path, plan_sha256, prepared_path):
    """Bind an incomplete, isolated child attempt without calling Resolve.

    The caller must separately verify session provenance and native isolation.
    No receipt, claim, session configuration, or source media is written here.
    """
    from scripts.openmontage_preview import load_job
    from scripts.openmontage_source_color_preparation import READY, FORMAT as PREPARATION_FORMAT
    from scripts.openmontage_source_color_execution import FORMAT as OPERATION_FORMAT

    workspace = Path(workspace).resolve(strict=True)
    raw_job = Path(plan_path).parent
    if raw_job.parent != workspace / 'work':
        raise ValueError('parent plan must be in workspace work directory')
    for name in ('assembly-plan.json', 'resolve-receipt.json'):
        _binary_sha(_path(str(raw_job / name), raw_job, name=name), 4 * 1024 * 1024)
    job, plan, receipt = load_job(workspace, plan_path, plan_sha256)
    if any(receipt.get(k) for k in ('source_color_variant', 'retime_variant', 'effects_variant', 'style_variant')):
        raise ValueError('post-claim recovery requires original assembled parent')
    hashes = {}

    def obj(path):
        checksum = _binary_sha(path, 4 * 1024 * 1024)
        value, checked = read_object_with_sha(path)
        if checked != checksum:
            raise ValueError('recovery JSON changed between reads')
        hashes[str(path)] = checksum
        return value

    for name, loaded in [('assembly-plan.json', plan), ('resolve-receipt.json', receipt)]:
        if obj(_path(str(job / name), job, name=name)) != loaded:
            raise ValueError('loaded parent changed before evidence binding')
    claim = obj(_path(str(job / 'source-color-execution-claim.json'), job))
    if (set(claim) != {'child_job_id', 'prepared_sha256'}
            or not isinstance(claim['child_job_id'], str)
            or not re.fullmatch(r'openmontage-app-[0-9a-f]{32}', claim['child_job_id'])):
        raise ValueError('invalid post-claim child binding')
    child = workspace / 'work' / claim['child_job_id']
    if child == job or child.resolve(strict=True) != child or not child.is_dir():
        raise ValueError('failed child must be a distinct canonical job directory')
    # Published children need a different recovery protocol; do not downgrade one.
    if any(os.path.lexists(child / name) for name in ('assembly-plan.json', 'resolve-receipt.json')):
        raise ValueError('published child is not an incomplete color attempt')
    preparation = _path(prepared_path, job)
    if not re.fullmatch(r'source-color-preparation-[0-9a-f]{32}\.json', preparation.name):
        raise ValueError('invalid failed preparation name')
    prepared = obj(preparation)
    prepared_sha = hashes[str(preparation)]
    if (prepared.get('format') != PREPARATION_FORMAT or prepared.get('status') != READY or prepared.get('job_id') != job.name
            or prepared.get('plan_sha256') != plan_sha256 or prepared.get('blockers') != []
            or claim['prepared_sha256'] != prepared_sha):
        raise ValueError('claim/preparation binding mismatch')
    inspection = _path(prepared.get('inspection_receipt_path'), job)
    obj(inspection)
    if hashes[str(inspection)] != prepared.get('inspection_sha256'):
        raise ValueError('inspection receipt changed')
    pointer = obj(_path(str(job / 'source-color-execution-current.json'), job))
    if set(pointer) != {'receipt_path', 'receipt_sha256'}:
        raise ValueError('invalid failed operation pointer')
    operation_path = _path(pointer['receipt_path'], child, name='source-color-operation.json')
    operation = obj(operation_path)
    if (operation.get('format') != OPERATION_FORMAT
            or pointer['receipt_sha256'] != hashes[str(operation_path)]
            or operation.get('receipt_path') != str(operation_path)
            or operation.get('parent_job_id') != job.name
            or operation.get('plan_sha256') != plan_sha256
            or operation.get('prepared_receipt_path') != str(preparation)
            or operation.get('prepared_sha256') != prepared_sha
            or operation.get('status') != 'failed_requires_inspection'
            or operation.get('mutation_attempted') is not True
            or operation.get('grade_applied') is not True
            or operation.get('final_film') is not False
            or operation.get('visual_verified') is not False):
        raise ValueError('failed operation binding mismatch')
    timeline = operation.get('working_timeline', {})
    forbidden = {receipt['working_timeline']['id'], receipt['source_timeline']['id']}
    if not isinstance(timeline, dict) or not isinstance(timeline.get('id'), str) or not timeline['id'] or timeline['id'] in forbidden:
        raise ValueError('failed child timeline is not isolated by identity')
    count = len(plan['shots'])
    cuts = prepared.get('cuts', [])
    if (not count or not isinstance(cuts, list)
            or any(not isinstance(c, dict) or type(c.get('cut_index')) is not int for c in cuts)
            or [c.get('cut_index') for c in cuts] != list(range(1, count + 1))):
        raise ValueError('incomplete prepared cuts')
    if not isinstance(prepared.get('review_timeline'), dict) or prepared['review_timeline'].get('id') != receipt['working_timeline']['id']:
        raise ValueError('prepared parent timeline mismatch')
    for key in ('review_candidates', 'review_geometry', 'before_grades'):
        rows = prepared.get(key)
        if not isinstance(rows, list) or len(rows) != count or any(not isinstance(row, dict) or not row for row in rows):
            raise ValueError('incomplete prepared native snapshots')
    candidates = prepared['review_candidates']
    candidate_ids = [row.get('timeline_item_id') for row in candidates]
    if any(not isinstance(value, str) or not value for value in candidate_ids) or len(set(candidate_ids)) != count:
        raise ValueError('prepared parent item identities incomplete')
    originals = operation.get('original_grade_paths')
    if not isinstance(originals, list) or len(originals) != count or len(set(originals)) != count:
        raise ValueError('every parent grade needs a distinct retained original')
    for index, raw in enumerate(originals, 1):
        grade = _path(raw, child / f'original-grade-{index}')
        if grade.suffix != '.drx':
            raise ValueError('original grade must be DRX')
        hashes[str(grade)] = _binary_sha(grade)
    backup = _path(operation.get('project_backup'), child, name='BeforeTechnicalColor.drp')
    hashes[str(backup)] = _binary_sha(backup)
    applied = operation.get('applied')
    if not isinstance(applied, list) or not applied or len(applied) > count:
        raise ValueError('failed attempt needs explicit applied-item evidence')
    ids = []
    for index, row in enumerate(applied, 1):
        if not isinstance(row, dict):
            raise ValueError('invalid applied-item evidence')
        item = row.get('timeline_item_id')
        if (type(row.get('cut_index')) is not int or row.get('cut_index') != index or row.get('recipe') != cuts[index - 1].get('recipe')
                or row.get('status') not in {'started', 'applied'}
                or not isinstance(item, str) or not item):
            raise ValueError('invalid applied-item evidence')
        ids.append(item)
    if len(set(ids)) != len(ids):
        raise ValueError('duplicate applied child item')
    for raw, expected in hashes.items():
        if _binary_sha(Path(raw)) != expected:
            raise ValueError('recovery evidence changed before binding completed')
    if any(os.path.lexists(child / name) for name in ('assembly-plan.json', 'resolve-receipt.json')):
        raise ValueError('child was published during evidence binding')
    return {'mode': 'postclaim_artifacts_only', 'native_isolation_verified': False,
            'parent_job_id': job.name, 'child_job_id': child.name,
            'plan_path': str(plan_path), 'plan_sha256': plan_sha256,
            'prepared_receipt_path': str(preparation), 'prepared_sha256': prepared_sha,
            'parent_context': {'project_id': receipt['project']['id'],
                               'timeline_id': receipt['working_timeline']['id']},
            'child_timeline_id': timeline['id'], 'original_grade_paths': originals,
            'applied_item_ids': ids, 'artifact_sha256': hashes}


# Retained implementation whose mutation boundary was reviewed for this recovery.
# Additional host implementations need their own review; an arbitrary manifest
# claiming the same high-level operation is not sufficient provenance.
MODE = 'failed_source_color_postclaim_readback'
STATUS = 'source_color_failed_isolated'

AUDITED_CODESET = '6f67f6c6a88fd7690e20502f0070cc717e2d61f7bd01de9ef1c80e3729044734'
DCI_CODESET = '5ea9cc6d2e3812ed63dfce7aff59450f9524877d5b3406aac622f3d2e67c0806'
DCI_PIN_COUNT = 224
DCI_ACTIONS = ('inspect_live', 'inspect_live', 'capture_picture', 'commit_picture_review',
               'inspect_live', 'inspect_source_color', 'inspect_live', 'prepare_source_color',
               'inspect_live', 'apply_source_color')


def bind_failed_origin(workspace, plan_path, plan_sha256, origin):
    """Bind one stopped, unresolved color request to its local failed artifacts.

    Does not replace its unknown response or authorize restarting any operation.
    """
    import json
    from scripts.resolve_internal_queue import FileQueue

    workspace = Path(workspace).resolve(strict=True)
    if not isinstance(origin, dict) or set(origin) != {'session_directory', 'session_sha256'}:
        raise ValueError('exact failed-session origin required')
    directory = Path(origin['session_directory'])
    if (not directory.is_absolute() or directory.resolve(strict=True) != directory
            or directory.name != 'session' or directory.parent.parent != workspace / 'work'
            or not re.fullmatch(r'resolve-connection-[0-9a-f]{32}', directory.parent.name)):
        raise ValueError('invalid retained failure session directory')
    manifest_path = directory.parent / 'launch_manifest.json'
    manifest, manifest_sha = read_object_with_sha(manifest_path)
    if _binary_sha(manifest_path, 4 * 1024 * 1024) != manifest_sha:
        raise ValueError('failed manifest changed')
    if (manifest.get('session_directory') != str(directory)
            or manifest.get('expected_session_sha256') != origin['session_sha256']
            or manifest.get('business_binding', {}).get('plan_path') != plan_path
            or manifest.get('business_binding', {}).get('plan_sha256') != plan_sha256):
        raise ValueError('failed manifest task binding mismatch')
    pins = manifest.get('expected_code_hashes')
    if not isinstance(pins, dict) or not pins:
        raise ValueError('failed host code pins missing')
    relative = {}
    for raw, checksum in pins.items():
        path = Path(raw)
        if not path.is_absolute() or '..' in path.parts or not re.fullmatch(r'[0-9a-f]{64}', str(checksum)):
            raise ValueError('invalid failed host code pin')
        relative[str(path.relative_to(workspace))] = checksum
    code_set = hashlib.sha256(json.dumps(relative, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    dci_profile = code_set == DCI_CODESET and len(pins) == DCI_PIN_COUNT and len(relative) == len(pins)
    if code_set != AUDITED_CODESET and not dci_profile:
        raise ValueError('failed host implementation has not been audited')
    startup_sha = hashlib.sha256('\n'.join(k + ':' + pins[k] for k in sorted(pins)).encode()).hexdigest()
    hashes = {str(manifest_path): manifest_sha}
    failed = []
    requests = []
    names = list(directory.iterdir())
    if len(names) > 4096:
        raise ValueError('retained failure session exceeds record limit')
    queue_hashes = {str(path): _binary_sha(path, 4 * 1024 * 1024) for path in names}
    with FileQueue.open(directory) as queue:
        queue.verify_session(origin['session_sha256'])
        started, stopped = queue.get_host_record('started'), queue.get_host_record('stopped')
        if started is None or stopped is None or queue.get_host_record('cancelled') is not None:
            raise ValueError('failed host must have started and stopped cleanly')
        details = stopped['details']
        if (started['details'].get('startup_manifest_sha256') != startup_sha
                or details.get('startup_manifest_sha256') != startup_sha
                or details.get('cleanup_errors') != []
                or details.get('failed_business_action') != 'apply_source_color'
                or details.get('business_plan_path') != plan_path
                or details.get('business_plan_sha256') != plan_sha256
                or details.get('last_response_status') != 'unknown'):
            raise ValueError('failed host stop provenance mismatch')
        files = [directory / n for n in ('session.json', 'host-started.json', 'host-stopped.json')]
        timing = []
        for path in sorted(p for p in names if p.name.startswith('request-')):
            if not re.fullmatch(r'request-[0-9a-f]{32}\.json', path.name):
                raise ValueError('invalid retained request name')
            request = queue._request(queue._read(path.name))
            if path.name != 'request-' + request['request_id'] + '.json':
                raise ValueError('retained request name mismatch')
            response = queue._response(request)
            begun = queue._started(request)
            payload = request['payload']
            params = payload['params']
            if dci_profile:
                from scripts.resolve_internal_transport import validate_business_params
                validate_business_params(payload['action'], params)
            if (payload.get('tool') != 'openmontage_business' or response is None or begun is None
                    or params.get('plan_path') != plan_path or params.get('plan_sha256') != plan_sha256):
                raise ValueError('pending, unstarted or foreign request prevents recovery')
            if not request['created_at'] <= begun['started_at'] <= response['completed_at']:
                raise ValueError('invalid retained request causal order')
            timing.append((request['request_id'], begun['started_at'], response['completed_at']))
            if payload['action'] == 'apply_source_color' and response['status'] == 'unknown':
                if set(params) != {'plan_path', 'plan_sha256', 'prepared_receipt_path'}:
                    raise ValueError('invalid failed color request parameters')
                failed.append((request['request_id'], params['prepared_receipt_path'], request['created_at']))
            elif (payload['action'] not in ({'inspect_live', 'inspect_source_color', 'prepare_source_color', 'commit_picture_review'}
                                           | ({'capture_picture'} if dci_profile else set()))
                  or response['status'] != 'ok'):
                raise ValueError('other mutation or unresolved request prevents recovery')
            requests.append(request)
            files.extend([path, directory / ('response-' + request['request_id'] + '.json'),
                          directory / ('started-' + request['request_id'] + '.json')])
        if len(failed) != 1 or any(r['created_at'] > failed[0][2] for r in requests):
            raise ValueError('one final unresolved color request required')
        if dci_profile and tuple(r['payload']['action'] for r in sorted(requests, key=lambda r: r['created_at'])) != DCI_ACTIONS:
            raise ValueError('audited DCI postclaim action sequence changed')
        failed_start = next(start for rid, start, _ in timing if rid == failed[0][0])
        if any(start >= failed_start or completed > failed_start
               for rid, start, completed in timing if rid != failed[0][0]):
            raise ValueError('unknown color request was not the final processed operation')
        bundle = bind_artifacts(workspace, plan_path, plan_sha256, failed[0][1])
        if queue.context != bundle['parent_context']:
            raise ValueError('failed session context differs from parent')
        if {str(path) for path in files} != set(queue_hashes):
            raise ValueError('orphan or unexpected retained session record')
        hashes.update(queue_hashes)
    if {str(path) for path in directory.iterdir()} != set(queue_hashes):
        raise ValueError('retained session record set changed')
    hashes.update(bundle['artifact_sha256'])
    for raw, expected in hashes.items():
        if _binary_sha(Path(raw)) != expected:
            raise ValueError('failed origin evidence changed during binding')
    return {**bundle, 'mode': MODE, 'workspace': str(workspace),
            'context': bundle['parent_context'], 'origin': dict(origin),
            'failed_request_id': failed[0][0], 'audited_codeset': code_set,
            'artifact_sha256': hashes, 'original_outcome': 'unknown'}


def reject_quarantined_job(job):
    """A quarantined native task is never silently reused for ordinary work."""
    job = Path(job)
    if os.path.lexists(job / 'source-color-quarantine.json') or any(job.glob('source-color-postclaim-retirement-*.json')):
        raise ValueError('retained failed color task is quarantined; use an independent new task')


def select_recovery_parent(resolve, binding):
    """Navigate only from the pinned failed child to its parent, before queue admission."""
    from scripts.resolve_internal_bootstrap import native_context
    expected = binding['parent_context']
    before = native_context(resolve)
    if before['project_id'] != expected['project_id']:
        raise ValueError('recovery cannot switch projects')
    if before['timeline_id'] == expected['timeline_id']:
        return
    if before['timeline_id'] != binding['child_timeline_id']:
        raise ValueError('recovery cannot navigate from an unrelated timeline')
    if bind_failed_origin(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin']) != binding:
        raise ValueError('recovery origin changed before parent navigation')
    project = resolve.GetProjectManager().GetCurrentProject()
    count = project.GetTimelineCount()
    if type(count) is not int or not 1 <= count <= 10000:
        raise ValueError('invalid recovery timeline count')
    timelines = [project.GetTimelineByIndex(i) for i in range(1, count + 1)]
    ids = [t.GetUniqueId() if t else None for t in timelines]
    if (ids.count(expected['timeline_id']) != 1 or ids.count(binding['child_timeline_id']) != 1
            or native_context(resolve) != before):
        raise ValueError('recovery timeline identity changed or is ambiguous')
    if project.SetCurrentTimeline(timelines[ids.index(expected['timeline_id'])]) is not True:
        raise ValueError('recovery parent selection failed')
    after = native_context(resolve)
    if after != {**before, 'timeline_id': expected['timeline_id']}:
        raise ValueError('recovery parent selection did not match pinned context')


def _retirement_path(binding):
    return Path(binding['plan_path']).parent / ('source-color-postclaim-retirement-' + binding['failed_request_id'] + '.json')


def _validate_observation(binding, value):
    import json
    expected_sha = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if (not isinstance(value, dict) or value.get('status') != STATUS
            or value.get('native_isolation_verified') is not True or value.get('parent_unchanged') is not True
            or value.get('original_outcome') != 'unknown' or value.get('execution_authorized') is not False
            or value.get('original_preparation_replay_forbidden') is not True
            or value.get('final_film') is not False or value.get('context') != binding['context']
            or value.get('origin') != binding['origin'] or value.get('binding_sha256') != expected_sha
            or value.get('failed_request_id') != binding['failed_request_id']
            or value.get('child_timeline_id') != binding['child_timeline_id']
            or value.get('plan_sha256') != binding['plan_sha256']
            or value.get('prepared_receipt_path') != binding['prepared_receipt_path']
            or value.get('prepared_sha256') != binding['prepared_sha256']):
        raise ValueError('native isolation retirement binding mismatch')
    count = len(binding['original_grade_paths'])
    ids = value.get('child_item_ids')
    if (not isinstance(ids, list) or len(ids) != count or any(not isinstance(x, str) or not x for x in ids)
            or len(set(ids)) != count or ids[:len(binding['applied_item_ids'])] != binding['applied_item_ids']):
        raise ValueError('native isolation child identities incomplete')
    exports = value.get('exports')
    expected = [(scope, index) for scope in ('parent-before', 'failed-child', 'parent-after') for index in range(1, count + 1)]
    if (not isinstance(exports, list) or len(exports) != len(expected)
            or any(not isinstance(row, dict) or type(row.get('cut_index')) is not int for row in exports)
            or [(row.get('scope'), row['cut_index']) for row in exports] != expected):
        raise ValueError('native isolation exports incomplete')
    roots, paths = set(), set()
    for row in exports:
        path = Path(row['path'])
        root = path.parent.parent
        if (not path.is_absolute() or root.parent != Path(binding['workspace']) / 'work'
                or not root.name.startswith('source-color-isolation-') or path.suffix != '.drx'
                or path.parent.name != row['scope'] + '-' + str(row['cut_index'])
                or _binary_sha(path) != row.get('sha256')):
            raise ValueError('native isolation export binding mismatch')
        roots.add(root); paths.add(path)
    if len(roots) != 1 or len(paths) != len(expected):
        raise ValueError('native isolation exports must share one unique output')


def resume_retirement(binding):
    """Finish publication of retained evidence, never repeat a native operation."""
    from scripts.source_color_receipts import publish_json
    target = _retirement_path(binding)
    if not os.path.lexists(target):
        return None
    value, _ = read_object_with_sha(target)
    _validate_observation(binding, value)
    if bind_failed_origin(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin']) != binding:
        raise ValueError('retired origin evidence changed')
    marker = Path(binding['workspace']) / 'work' / binding['child_job_id'] / 'source-color-quarantine.json'
    expected = {'retirement_path': str(target), 'retirement_sha256': _binary_sha(target)}
    if os.path.lexists(marker):
        if read_object_with_sha(marker)[0] != expected:
            raise ValueError('failed child quarantine marker changed')
    else:
        publish_json(marker, expected)
    validate_retirement(binding, value)
    return value


def publish_retirement(binding, observation):
    """Called only after the pinned native inspector; no transport unlock here."""
    import json
    from scripts.source_color_receipts import publish_json
    current = bind_failed_origin(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin'])
    if current != binding:
        raise ValueError('failure evidence changed before retirement')
    value = {**observation, 'status': STATUS, 'context': binding['context'],
             'origin': binding['origin'], 'plan_sha256': binding['plan_sha256'],
             'prepared_receipt_path': binding['prepared_receipt_path'], 'prepared_sha256': binding['prepared_sha256'],
             'original_preparation_replay_forbidden': True,
             'binding_sha256': hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}
    _validate_observation(binding, value)
    target = _retirement_path(binding)
    def publish_once(path, data):
        if os.path.lexists(path):
            if read_object_with_sha(path)[0] != data:
                raise ValueError('immutable isolation retirement already differs')
        else:
            publish_json(path, data)
    # Either marker alone blocks ordinary reuse. Both must exist before success.
    publish_once(target, value)
    marker = Path(binding['workspace']) / 'work' / binding['child_job_id'] / 'source-color-quarantine.json'
    publish_once(marker, {'retirement_path': str(target), 'retirement_sha256': _binary_sha(target)})
    validate_retirement(binding, value)
    return value


def validate_retirement(binding, value):
    """Durable proof required in addition to the stopped readback host."""
    _validate_observation(binding, value)
    target = _retirement_path(binding)
    if read_object_with_sha(target)[0] != value:
        raise ValueError('isolation retirement response differs from durable evidence')
    marker = Path(binding['workspace']) / 'work' / binding['child_job_id'] / 'source-color-quarantine.json'
    if read_object_with_sha(marker)[0] != {'retirement_path': str(target), 'retirement_sha256': _binary_sha(target)}:
        raise ValueError('failed child quarantine marker changed')
    if bind_failed_origin(binding['workspace'], binding['plan_path'], binding['plan_sha256'], binding['origin']) != binding:
        raise ValueError('retired origin evidence changed')
