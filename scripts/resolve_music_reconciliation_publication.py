"""Publish an independently proved soundtrack without replaying its old append.

The original unknown journal remains immutable. An exclusive, resumable local
transaction preserves both original authority files before retiring them.
"""
from __future__ import annotations

import copy
import fcntl
import os
from pathlib import Path
import re
import stat
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_internal_transport import client_code_sha256
from scripts.resolve_music_reconciliation import AUDITED_BINARY, Evidence, _digest, _inventory, _journal_stamp, music_clock_inputs
from scripts.resolve_music_reconciliation_proof import (CLAIM, SNAPSHOT_PARAMS, _check_old_inventory,
    _check_prefix_sources, verify_music_reconciliation_proof, AUDITED_PROOF_CODESETS)
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
from scripts.resolve_pending_quarantine import _file_stamp, _preserve_bytes, _sync
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_production_backend import _event, _sha

INTENT = 'music-reconciliation-intent.json'
FORMAT = 'montage-reconciled-music-publication-1'
DIRECTORY = r'native-official-music-reconciliation-[0-9a-f]{32}'
PAIR = {'active': (ACTIVE_NATIVE_WRITE, 'original-active-authority.json'),
        'session': (OFFICIAL_NATIVE_SESSION, 'original-session-authority.json')}


def _same(a, b):
    return canonical(a) == canonical(b)


def _proof_inventories(checked):
    directory = Path(checked['result']['journal_directory'])
    paths = [directory]
    if (directory / 'SourceClock.fcpxml').is_dir(): paths.append(directory / 'SourceClock.fcpxml')
    return {p: _inventory(p) for p in paths}


def _check_inventories(inventories):
    if any(_inventory(p) != value for p, value in inventories.items()):
        raise ValueError('music recovery diagnostic directory inventory changed')


def _check_directory_stamps(inventories):
    if any(_journal_stamp(p) != value[1] for p, value in inventories.items()):
        raise ValueError('music recovery diagnostic directory identity changed')


def _ensure(path, value):
    if os.path.lexists(path):
        if not _same(Evidence().pin(path), value):
            raise ValueError('music recovery transaction record differs: ' + path.name)
    else:
        _event(path, value)


def _task(workspace, plan, digest):
    workspace, plan = Path(workspace), Path(plan)
    if (workspace.resolve(strict=True) != workspace or plan.resolve(strict=True) != plan
            or plan.parent.parent != workspace / 'work' or plan.name != 'assembly-plan.json'
            or not re.fullmatch('[0-9a-f]{64}', digest)):
        raise ValueError('music recovery requires its canonical task and digest')
    return workspace, plan, plan.parent


def _intent(workspace, plan, digest, evidence):
    value = evidence.pin(plan.parent / INTENT)
    directory = Path(value.get('journal_directory', ''))
    if (directory.parent != plan.parent or not re.fullmatch(DIRECTORY, directory.name)
            or set(value) != {'format', 'job_id', 'plan_path', 'plan_sha256', 'journal_directory',
                'proof_directory', 'proof_binding_sha256', 'original_claim_sha256', 'authority_sha256',
                'authority_stamps', 'client_code_sha256', 'official_binary_sha256', 'original_outcome',
                'original_retry_allowed', 'new_appends'}
            or value['format'] != 'montage-music-reconciliation-intent-1'
            or value['job_id'] != plan.parent.name or value['plan_path'] != str(plan)
            or value['plan_sha256'] != digest or value['original_outcome'] != 'unknown'
            or value['original_retry_allowed'] is not False or type(value['new_appends']) is not int
            or value['new_appends'] != 0 or value['official_binary_sha256'] != AUDITED_BINARY
            or not re.fullmatch('[0-9a-f]{64}', str(value['client_code_sha256']))
            or value['client_code_sha256'] not in AUDITED_PROOF_CODESETS | {client_code_sha256()}
            or set(value['authority_sha256']) != set(PAIR) or set(value['authority_stamps']) != set(PAIR)):
        raise ValueError('music recovery transaction identity differs')
    evidence.directory(directory)
    for key in PAIR:
        stamp = value['authority_stamps'][key]
        if (not re.fullmatch('[0-9a-f]{64}', str(value['authority_sha256'][key]))
                or type(stamp) is not list or len(stamp) != 8 or any(type(v) is not int for v in stamp)):
            raise ValueError('music recovery original authority identity is invalid')
    return value, directory


def _pair_state(workspace, intent):
    present = {}
    for key, (name, _) in PAIR.items():
        path = workspace / 'work' / name
        present[key] = os.path.lexists(path)
        if present[key] and (list(_file_stamp(path)) != intent['authority_stamps'][key]
                or _stable_read(path)[1] != intent['authority_sha256'][key]
                or list(_file_stamp(path)) != intent['authority_stamps'][key]):
            raise ValueError('music recovery refuses changed or foreign global authority')
    if present['session'] and not present['active']:
        raise ValueError('music recovery authority retirement order is invalid')
    return present


def _candidate(plan, digest, directory, checked):
    prefix = checked['prefix']; inputs = checked['input_binding']; snapshot = checked['final_snapshot']
    def tracks(value):
        return [{'index': t['track_index'], 'items': [{'name': r['name'], 'id': r['timeline_item_id'],
            'start': r['start'], 'end': r['end'], 'duration': r['duration']} for r in t['items']]}
            for t in value['structure']['tracks']['audio']['tracks']]
    index = prefix['track_index']; after = tracks(snapshot)
    item = snapshot['structure']['tracks']['audio']['tracks'][index - 1]['items'][0]
    times = checked['readback']['source_time']['response']['value']
    return {'job_id': plan.parent.name, 'plan_sha256': digest,
        'status': 'soundtrack_applied_pending_listening_render',
        'receipt_path': str(Path(prefix['claim']['output_directory']) / 'operation.json'),
        'music_receipt_path': inputs['music_receipt_path'], 'soundtrack_path': inputs['soundtrack_path'],
        'working_timeline_id': prefix['context']['timeline_id'], 'track_index': index,
        'timeline_item': after[index - 1]['items'][0], 'media_pool_item_id': prefix['media_pool_item_id'],
        'source_start_frame': 0, 'source_end_frame': inputs['timeline_rate']['frames'],
        'source_end_native': item['native_source_end'], 'source_start_seconds': times['source_start_seconds'],
        'source_end_seconds': times['source_end_seconds'], 'source_range_verification': 'native_audio_sample_time',
        'project_backup': str(Path(prefix['claim']['output_directory']) / 'BeforeSoundtrack.drp'),
        'native_audio_readback': {'id': item['timeline_item_id'], 'source_start': item['source_start'],
                                  'source_end_native': item['native_source_end']},
        'before_audio': tracks(prefix['initial_snapshot']), 'after_audio': after,
        'original_unchanged': True, 'picture_unchanged': True,
        'audio_review': 'audio_not_reviewed', 'final_film': False,
        'official_music': {'format': FORMAT, 'journal_directory': str(directory),
            'music_claim_sha256': prefix['claim_sha256'],
            'proof_directory': checked['result']['journal_directory'],
            'original_outcome': 'unknown', 'original_retry_allowed': False, 'new_appends': 0}}


def _requests(prefix):
    return [('snapshot_before', 'production', 'snapshot', SNAPSHOT_PARAMS),
        ('track', 'timeline', 'music_track_state', {'index': prefix['track_index']}),
        ('source_time', 'timeline_item', 'music_get_source_times', {'track_index': prefix['track_index'],
            'clip_id': prefix['media_pool_item_id'], 'timeline_item_id': prefix['structural_proof']['timeline_item_id']}),
        ('snapshot_after', 'production', 'snapshot', SNAPSHOT_PARAMS)]


def _validate_observation(value, checked):
    prefix = checked['prefix']; context = prefix['context']
    if (type(value) is not dict or set(value) != {'format', 'readbacks', 'client_close', 'native_mutations'}
            or value['format'] != 'montage-music-reconciliation-publication-readback-1'
            or type(value['native_mutations']) is not int or value['native_mutations'] != 0
            or type(value['readbacks']) is not dict
            or set(value['readbacks']) != {'snapshot_before', 'track', 'source_time', 'snapshot_after'}):
        raise ValueError('music recovery publication observation is invalid')
    rows = value['readbacks']
    for key, tool, action, params in _requests(prefix):
        _, _, template = compile_production_action(tool, action, params, context)
        row = rows[key]
        if (type(row) is not dict or set(row) != {'template_sha256', 'response'}
                or row['template_sha256'] != template or type(row['response']) is not dict
                or set(row['response']) != {'context', 'value'} or not _same(row['response']['context'], context)):
            raise ValueError('music recovery publication getter or context differs')
    snapshots = [rows[k]['response']['value'] for k in ('snapshot_before', 'snapshot_after')]
    if any(not _same(s, checked['final_snapshot']) for s in snapshots):
        raise ValueError('music recovery current timeline differs from its independent proof')
    for key in ('track', 'source_time'):
        if not _same(rows[key], {k: checked['readback'][key][k] for k in ('template_sha256', 'response')}):
            raise ValueError('music recovery current audio differs from its independent proof')
    music_clock_inputs(prefix, {'snapshots': snapshots, 'track': rows['track']['response']['value'],
        'source_times': rows['source_time']['response']['value']}, prefix['picture_media'])
    if not _same(value['client_close'], {'client_close_completed': True, 'parent_exit_observed': True,
            'process_group_cleanup_attempted': True, 'all_children_exit_verified': False,
            'resolve_side_quiescence_verified': False}):
        raise ValueError('music recovery publication client closure is incomplete')


def _ready(plan, digest, intent, candidate, checked, observation):
    return {'format': 'montage-music-reconciliation-ready-1', 'job_id': plan.parent.name,
        'plan_sha256': digest, 'intent_sha256': _digest(intent), 'candidate_sha256': _digest(candidate),
        'input_anchors_sha256': _digest(checked['anchors']), 'snapshot_sha256': _digest(checked['final_snapshot']),
        'readback_sha256': _digest(observation), 'original_outcome': 'unknown',
        'original_retry_allowed': False, 'new_appends': 0, 'audio_review': 'audio_not_reviewed', 'final_film': False}


def _seal(ready, candidate):
    return {'format': 'montage-music-reconciliation-seal-1', 'ready_sha256': _digest(ready),
        'candidate_sha256': _digest(candidate), 'original_authority_retired': True,
        'original_outcome': 'unknown', 'original_retry_allowed': False, 'audio_review': 'audio_not_reviewed',
        'final_film': False}


def validate_reconciled_music(workspace, job, digest, candidate, *, _pending=False, _lease=None):
    """File-only consumer; a pointer alone never grants delivery or retirement."""
    workspace, plan, job = _task(workspace, Path(job) / 'assembly-plan.json', digest)
    if _lease is not None:
        from scripts.resolve_music_backend import _check_soundtrack_lease
        _check_soundtrack_lease(_lease,workspace,job,digest)
    evidence = Evidence(); evidence.directory(workspace); evidence.directory(job)
    intent, directory = _intent(workspace, plan, digest, evidence)
    archive = evidence.directory(directory / 'authority'); inventory = _inventory(directory)
    expected = {'authority', 'current-audio-readback.json', 'publication-ready.json', 'publication-seal.json'}
    if _pending: expected.discard('publication-seal.json')
    if inventory[0] != expected or _inventory(archive)[0] != {v[1] for v in PAIR.values()}:
        raise ValueError('music recovery publication is incomplete or has extra records')
    archive_inventory = _inventory(archive)
    for key, (_, name) in PAIR.items():
        evidence.pin(archive / name)
        if evidence.anchors[str(archive / name)] != intent['authority_sha256'][key]:
            raise ValueError('music recovery preserved authority bytes differ')
    checked = verify_music_reconciliation_proof(workspace, plan, digest, Path(intent['proof_directory']),
        authority_directory=archive, candidate=candidate, **({} if _lease is None else {'_lease':_lease}))
    proof_inventories = _proof_inventories(checked)
    prefix = checked['prefix']
    if (intent['original_claim_sha256'] != prefix['claim_sha256']
            or intent['proof_binding_sha256'] != checked['anchors'].get(str(Path(intent['proof_directory']) / 'binding.json'))
            or not _same(candidate, _candidate(plan, digest, directory, checked))):
        raise ValueError('music recovery publication candidate or proof differs')
    for name, sha in checked['anchors'].items():
        evidence.pin(Path(name), json_file=False, limit=128 * 1024 * 1024)
        if evidence.anchors[name] != sha: raise ValueError('music recovery evidence changed during publication validation')
    for path in (job / 'music-apply-attempt.json', Path(candidate['receipt_path'])):
        if not _same(evidence.pin(path), candidate): raise ValueError('music recovery receipt or pointer differs')
    observation = evidence.pin(directory / 'current-audio-readback.json')
    _validate_observation(observation, checked)
    ready = evidence.pin(directory / 'publication-ready.json')
    if not _same(ready, _ready(plan, digest, intent, candidate, checked, observation)):
        raise ValueError('music recovery publication readiness differs')
    if not _pending and not _same(evidence.pin(directory / 'publication-seal.json'), _seal(ready, candidate)):
        raise ValueError('music recovery publication seal differs')
    evidence.check(); _check_prefix_sources(prefix); _check_old_inventory(prefix)
    if _inventory(directory) != inventory or _inventory(archive) != archive_inventory:
        raise ValueError('music recovery publication inventory changed during validation')
    _check_inventories(proof_inventories)
    evidence.check_identities(); _check_prefix_sources(prefix); _check_directory_stamps(proof_inventories)
    if (_journal_stamp(directory) != inventory[1] or _journal_stamp(archive) != archive_inventory[1]
            or _journal_stamp(Path(prefix['journal_directory'])) != tuple(prefix['journal_stamp'])):
        raise ValueError('music recovery publication changed after identity verification')
    if _lease is not None:_check_soundtrack_lease(_lease,workspace,job,digest)
    return {'candidate': copy.deepcopy(candidate), 'final_snapshot': checked['final_snapshot'],
        'input_binding': checked['input_binding'], 'readback_path': str(directory / 'current-audio-readback.json'),
        'readback_sha256': evidence.anchors[str(directory / 'current-audio-readback.json')],
        'track_value': observation['readbacks']['track']['response']['value'],
        'source_time_value': observation['readbacks']['source_time']['response']['value'],
        'anchors': dict(evidence.anchors), 'ledger': {'status': 'independent_music_reconciliation_verified',
            'original_outcome': 'unknown', 'new_appends': 0}, 'original_outcome': 'unknown'}


async def publish_reconciled_music(workspace, plan, digest):
    """Resume only this durable transaction; no import, add-track or append call."""
    workspace, plan, job = _task(workspace, plan, digest)
    lock = workspace / 'work/.resolve-internal-host.lock'
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_nlink)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError('unsafe music recovery publication host lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def lease():
            if (lock.resolve(strict=True) != lock or identity(lock.lstat()) != identity(info)
                    or identity(os.fstat(fd)) != identity(info)):
                raise ValueError('music recovery publication host lock changed')
        lease()
        if not os.path.lexists(job / INTENT):
            claim = Evidence().pin(job / CLAIM)
            checked = verify_music_reconciliation_proof(workspace, plan, digest, Path(claim['journal_directory']))
            prefix = checked['prefix']
            directory = job / ('native-official-music-reconciliation-' + uuid.uuid4().hex)
            directory.mkdir(mode=0o700); _sync(job)
            intent = {'format': 'montage-music-reconciliation-intent-1', 'job_id': job.name,
                'plan_path': str(plan), 'plan_sha256': digest, 'journal_directory': str(directory),
                'proof_directory': claim['journal_directory'],
                'proof_binding_sha256': checked['anchors'][str(Path(claim['journal_directory']) / 'binding.json')],
                'original_claim_sha256': prefix['claim_sha256'],
                'authority_sha256': {k: prefix[k + '_authority_sha256'] for k in PAIR},
                'authority_stamps': {k: list(_file_stamp(workspace / 'work' / v[0])) for k, v in PAIR.items()},
                'client_code_sha256': client_code_sha256(), 'official_binary_sha256': AUDITED_BINARY,
                'original_outcome': 'unknown', 'original_retry_allowed': False, 'new_appends': 0}
            _event(job / INTENT, intent)
        evidence = Evidence(); intent, directory = _intent(workspace, plan, digest, evidence)
        if os.path.lexists(directory / 'publication-seal.json'):
            candidate = Evidence().pin(job / 'music-apply-attempt.json')
            result = validate_reconciled_music(workspace, job, digest, candidate)
            lease(); return result['candidate']  # Never inspect/remove another task's new global pair.
        if intent['client_code_sha256'] != client_code_sha256() or _sha(OFFICIAL_BINARY) != AUDITED_BINARY:
            raise ValueError('music recovery publication runtime differs from its intent')
        state = _pair_state(workspace, intent); archive = directory / 'authority'
        if not os.path.lexists(archive): archive.mkdir(mode=0o700); _sync(directory)
        evidence.directory(archive)
        for key, (name, saved) in PAIR.items():
            target = archive / saved
            if os.path.lexists(target):
                evidence.pin(target)
                if evidence.anchors[str(target)] != intent['authority_sha256'][key]:
                    raise ValueError('music recovery archive bytes changed')
            else:
                if not all(state.values()): raise ValueError('music recovery partial retirement lacks its archive')
                _preserve_bytes(workspace / 'work' / name, target, intent['authority_sha256'][key])
        existing = Evidence().pin(job / 'music-apply-attempt.json') if os.path.lexists(job / 'music-apply-attempt.json') else None
        checked = verify_music_reconciliation_proof(workspace, plan, digest, Path(intent['proof_directory']),
            authority_directory=archive, candidate=existing)
        proof_inventories = _proof_inventories(checked)
        prefix = checked['prefix']; owner = prefix['original_session']['owner_pid']
        try: os.kill(owner, 0)
        except ProcessLookupError: pass
        else: raise ValueError('original music owner is still alive')
        for name, sha in checked['anchors'].items():
            evidence.pin(Path(name), json_file=False, limit=128 * 1024 * 1024)
            if evidence.anchors[name] != sha: raise ValueError('music recovery input changed')
        def check():
            lease(); evidence.check_identities(); _check_prefix_sources(prefix); _check_old_inventory(prefix)
            if client_code_sha256() != intent['client_code_sha256'] or _sha(OFFICIAL_BINARY) != AUDITED_BINARY:
                raise ValueError('music recovery runtime changed before retirement')
            _check_inventories(proof_inventories)
            evidence.check_identities(); _check_prefix_sources(prefix); _check_directory_stamps(proof_inventories)
            lease(); _pair_state(workspace, intent)
        # A partially retired pair is resumable only after a complete durable ready record.
        if not all(state.values()) and not os.path.lexists(directory / 'publication-ready.json'):
            raise ValueError('music recovery partial retirement has no durable readiness proof')
        rows = {}
        async with OfficialMCP() as client:
            for key, tool, action, params in _requests(prefix):
                check(); _, script, template = compile_production_action(tool, action, params, prefix['context'])
                response = await client._fixed_script(script); check()
                rows[key] = {'template_sha256': template, 'response': response}
        check()
        observation = {'format': 'montage-music-reconciliation-publication-readback-1', 'readbacks': rows,
            'client_close': client.close_evidence(), 'native_mutations': 0}
        _validate_observation(observation, checked)
        candidate = _candidate(plan, digest, directory, checked)
        _ensure(directory / 'current-audio-readback.json', observation)
        _ensure(Path(candidate['receipt_path']), candidate); _ensure(job / 'music-apply-attempt.json', candidate)
        ready = _ready(plan, digest, intent, candidate, checked, observation)
        _ensure(directory / 'publication-ready.json', ready)
        validated = validate_reconciled_music(workspace, job, digest, candidate, _pending=True)
        for name, sha in validated['anchors'].items():
            evidence.pin(Path(name), json_file=False, limit=128 * 1024 * 1024)
            if evidence.anchors[name] != sha: raise ValueError('music recovery ready inputs changed')
        check(); evidence.check()
        state = _pair_state(workspace, intent)
        if state['session']:
            check(); os.unlink(workspace / 'work' / OFFICIAL_NATIVE_SESSION); _sync(workspace / 'work')
        check()
        if state['active']:
            os.unlink(workspace / 'work' / ACTIVE_NATIVE_WRITE); _sync(workspace / 'work')
        check(); _ensure(directory / 'publication-seal.json', _seal(ready, candidate))
        result = validate_reconciled_music(workspace, job, digest, candidate)
        lease(); return result['candidate']
    finally:
        os.close(fd)


async def reconcile_music(workspace, plan, digest):
    """Closed application command: two diagnostic exports, then one publication."""
    from scripts.resolve_music_reconciliation_proof import prepare_music_reconciliation_proof
    workspace, plan, job = _task(workspace, plan, digest)
    if not os.path.lexists(job / INTENT):
        await prepare_music_reconciliation_proof(workspace, plan, digest)
    return await publish_reconciled_music(workspace, plan, digest)


def reconciliation_advice(job, digest):
    """Read-only eligibility; an incomplete proof is never advertised for retry."""
    from scripts.resolve_music_reconciliation import verify_unknown_music_prefix
    blocked = {'music_apply_status': 'official_music_requires_inspection', 'music_apply_receipt_path': None,
               'music_reconciliation_state': 'blocked'}
    try:
        workspace, plan, job = _task(Path(job).parent.parent, Path(job) / 'assembly-plan.json', digest)
        if os.path.lexists(job / INTENT):
            intent, directory = _intent(workspace, plan, digest, Evidence())
            if os.path.lexists(directory / 'publication-seal.json'):
                value = Evidence().pin(job / 'music-apply-attempt.json')
                validate_reconciled_music(workspace, job, digest, value)
                return {'music_apply_status': value['status'], 'music_apply_receipt_path': value['receipt_path'],
                        'music_reconciliation_state': 'completed'}
            _pair_state(workspace, intent)
            archive = directory / 'authority'
            complete_archive = all(os.path.lexists(archive / v[1]) for v in PAIR.values())
            candidate = Evidence().pin(job / 'music-apply-attempt.json') if os.path.lexists(job / 'music-apply-attempt.json') else None
            verify_music_reconciliation_proof(workspace, plan, digest, Path(intent['proof_directory']),
                authority_directory=archive if complete_archive else None, candidate=candidate)
            stage = 'publication_pending'
        elif os.path.lexists(job / CLAIM):
            claim = Evidence().pin(job / CLAIM)
            verify_music_reconciliation_proof(workspace, plan, digest, Path(claim['journal_directory']))
            stage = 'ready_to_publish'
        else:
            verify_unknown_music_prefix(workspace, plan, digest)
            stage = 'required'
        return {**blocked, 'music_reconciliation_state': stage}
    except (ValueError, OSError, KeyError, TypeError) as error:
        return {**blocked, 'music_reconciliation_message': str(error)[:240]}
