"""Reconcile one already-appended soundtrack; never import, append or render."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import uuid
from fractions import Fraction

from scripts.candidate_geometry_plan import write_json

# Exact independently retained legacy failed/preparation receipts and PCM hash.
# No other unpinned historical preparation is eligible for content adoption.
LEGACY_CONTENT = {('4b0284ea0fd077ecc152a372b09503eb4733fdb937867203bcc1975ad6a74a37',
                   'bc9c0e47d7124798e4d537328bf296492dc879a8fc6725e9272da3bcff300ca4'):
                  '43c1edcc6fe23f6f9ca60d0c7615dc744500c6ce3a165ac6b075e3333b88ef26'}


def _sha(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def failed_attempt(job: Path, sha: str, path: str) -> tuple[dict, dict]:
    pointer = job / 'music-apply-attempt.json'
    source = Path(path)
    if (pointer.is_symlink() or source.is_symlink() or source.parent.is_symlink()
            or source.resolve() != source or source.parent.parent != job.resolve()):
        raise ValueError('soundtrack recovery requires the exact local failed attempt')
    value = json.loads(pointer.read_text(encoding='utf-8'))
    if (value != json.loads(source.read_text(encoding='utf-8')) or value.get('receipt_path') != str(source)
            or value.get('job_id') != job.name or value.get('plan_sha256') != sha
            or value.get('status') != 'failed_requires_inspection'):
        raise ValueError('soundtrack recovery attempt changed or belongs to another job')
    return value, {'attempt_pointer_sha256': _sha(pointer), 'failed_receipt_sha256': _sha(source),
                   'failed_receipt_path': str(source)}


def recovered_application(job: Path, sha: str, failed: dict) -> dict | None:
    pointer = job / 'music-apply-recovery-current.json'
    if not pointer.exists():
        return None
    value = json.loads(pointer.read_text(encoding='utf-8'))
    path = Path(value['receipt_path'])
    if (pointer.is_symlink() or path.is_symlink() or path.parent.is_symlink()
            or path.resolve() != path or path.parent.parent != job.resolve()
            or json.loads(path.read_text(encoding='utf-8')) != value or value.get('job_id') != job.name
            or value.get('plan_sha256') != sha
            or value.get('status') != 'soundtrack_applied_pending_listening_render'):
        raise ValueError('soundtrack recovery receipt changed or belongs to another job')
    original, binding = failed_attempt(job, sha, value['recovery']['failed_receipt_path'])
    if (original != failed or value['recovery'] != binding
            or value.get('music_receipt_path') != failed.get('music_receipt_path')):
        raise ValueError('soundtrack recovery no longer binds its original failed attempt')
    return value


async def reinspect_applied_music(call, job: Path, receipt: dict, sha: str, failed_receipt_path: str) -> dict:
    from scripts.openmontage_audio import audio_tracks, music_state, verify_audio_binding
    from scripts.openmontage_preview import checked_picture, inspect_live
    from scripts.openmontage_source_clock import pcm_sample_clock

    failed, binding = failed_attempt(job, sha, failed_receipt_path)
    if recovered_application(job, sha, failed) is not None:
        raise ValueError('this soundtrack already has a recovery receipt; inspect its current state')
    if (job / 'final-current.json').exists():
        raise ValueError('an export attempt exists; inspect delivery without changing soundtrack state')
    checked = checked_picture(job, receipt)
    if not checked:
        raise ValueError('soundtrack recovery requires the exact confirmed picture')
    state = music_state(job, sha)
    if state['music_receipt_path'] != failed.get('music_receipt_path'):
        raise ValueError('prepared soundtrack changed since the failed import')
    music = json.loads(Path(state['music_receipt_path']).read_text(encoding='utf-8'))
    append = failed.get('append_response', {})
    operation = append.get('verified_operation', {})
    before = operation.get('readback', {}).get('before', {})
    after = operation.get('readback', {}).get('after', {})
    expected_id = (append.get('items') or [{}])[0].get('timeline_item_id')
    if (append.get('count') != 1 or len(append.get('items', [])) != 1 or not expected_id
            or operation.get('verification_status') != 'readback_verified'
            or operation.get('verified') is not True
            or operation.get('readback', {}).get('item_count_delta') != 1
            or before.get('timeline', {}).get('id') != receipt['working_timeline']['id']
            or after.get('timeline', {}).get('id') != receipt['working_timeline']['id']
            or before.get('tracks', {}).get('video') != after.get('tracks', {}).get('video')):
        raise ValueError('failed import has no verified single-append evidence')
    original_audio = before.get('tracks', {}).get('audio', {}).get('tracks', [])
    appended_audio = after.get('tracks', {}).get('audio', {}).get('tracks', [])
    if (not original_audio or any(row.get('item_count') != 0 or row.get('item_ids') != [] for row in original_audio)
            or len(appended_audio) != len(original_audio)):
        raise ValueError('failed import original audio is not proven empty')
    populated = [row for row in appended_audio if row.get('item_count') != 0 or row.get('item_ids') != []]
    if len(populated) != 1 or populated[0].get('item_ids') != [expected_id] or populated[0].get('item_count') != 1:
        raise ValueError('failed import appended audio identity is ambiguous')
    track_index = populated[0]['track_index']
    current, candidates, geometry = await inspect_live(call, receipt)
    if current['id'] != failed.get('working_timeline_id'):
        raise ValueError('soundtrack recovery working timeline changed')
    expected_geometry = [{'transform': row['picture_repair']['transform_after'],
                          'crop': row['picture_repair']['crop_after']} for row in checked['candidates']]
    if geometry != expected_geometry:
        raise ValueError('picture changed since its confirmed capture')
    tracks = await audio_tracks(call)
    if (len(tracks) != len(appended_audio) or
            [[item['id'] for item in row['items']] for row in tracks] != [row['item_ids'] for row in appended_audio]):
        raise ValueError('native audio differs from the verified original append')
    item = tracks[track_index - 1]['items'][0]
    locator = {'track_type': 'audio', 'track_index': track_index, 'item_index': 0}
    identity = (await call('timeline_item', 'get_unique_id', locator))['id']
    start = (await call('timeline_item', 'get_source_start_frame', locator))['frame']
    end = (await call('timeline_item', 'get_source_end_frame', locator))['frame']
    start_time = (await call('timeline_item', 'get_source_start_time', locator))['time']
    end_time = (await call('timeline_item', 'get_source_end_time', locator))['time']
    structure = await call('timeline', 'probe_timeline_structure')
    bound = structure['tracks']['audio']['tracks'][track_index - 1]['items'][0]
    imported = failed.get('import_response', {}).get('clips', [])
    if len(imported) != 1 or imported[0].get('file_path') != state['soundtrack_path']:
        raise ValueError('failed media import identity is unverified')
    clip_id = imported[0]['id']
    properties = (await call('media_pool_item', 'get_clip_property', {'clip_id': clip_id}))['properties']
    params = {'track_type': 'audio', 'index': track_index}
    if (properties.get('File Path') != state['soundtrack_path']
            or (await call('timeline', 'get_track_enabled', params))['enabled'] is not True
            or (await call('timeline', 'get_track_sub_type', params))['sub_type'].casefold() != 'stereo'):
        raise ValueError('existing soundtrack is relinked, muted or not stereo')
    audio_binding = verify_audio_binding(item, bound, identity, start, end, clip_id, expected_id,
        current, music['timeline_rate']['frames'], source_start_time=start_time,
        source_end_time=end_time, technical_probe=music['technical_probe'])
    samples = pcm_sample_clock(Path(state['soundtrack_path']))
    expected_content = music.get('soundtrack_sha256') or LEGACY_CONTENT.get(
        (binding['failed_receipt_sha256'], _sha(Path(state['music_receipt_path']))))
    if not expected_content or samples['file_sha256'] != expected_content:
        raise ValueError('existing PCM content is not bound to the original preparation')
    duration = Fraction(samples['sample_frames'], samples['sample_rate'])
    if (Fraction(str(start_time)) != 0
            or abs(Fraction(str(end_time)) - duration) >= Fraction(1, 2 * samples['sample_rate'])):
        raise ValueError('existing native audio does not share the exact prepared PCM sample endpoint')
    if ((await inspect_live(call, receipt)) != (current, candidates, geometry)
            or await audio_tracks(call) != tracks or music_state(job, sha) != state
            or failed_attempt(job, sha, failed_receipt_path) != (failed, binding)
            or pcm_sample_clock(Path(state['soundtrack_path'])) != samples):
        raise ValueError('soundtrack or picture changed during recovery inspection')
    output = job / ('music-recovery-' + uuid.uuid4().hex)
    output.mkdir()
    result = {'job_id': job.name, 'plan_sha256': sha,
        'status': 'soundtrack_applied_pending_listening_render', 'receipt_path': str(output / 'operation.json'),
        'recovery': binding, 'recovery_method': 'existing_verified_append_native_readback_no_reimport',
        'music_receipt_path': state['music_receipt_path'], 'soundtrack_path': state['soundtrack_path'],
        'working_timeline_id': current['id'], 'timeline_item': item, 'track_index': track_index,
        'media_pool_item_id': clip_id, 'after_audio': tracks, **audio_binding,
        'native_audio_readback': {'id': identity, 'source_start': start, 'source_end_native': end,
            'source_start_seconds': start_time, 'source_end_seconds': end_time},
        'pcm_sample_clock': samples, 'picture_matches_confirmed_geometry_and_plan': True,
        'original_timeline_preimport_comparison': 'not_reconstructed_from_failed_receipt',
        'native_edits_performed': False, 'audio_review': 'audio_not_reviewed', 'final_film': False}
    write_json(output / 'operation.json', result)
    write_json(job / 'music-apply-recovery-current.json', result)
    return result


async def reinspect_music(workspace: Path, plan_path: str, sha: str, failed_receipt_path: str) -> dict:
    from scripts.resolve_internal_transport import maybe_execute_internal_business
    internal = await maybe_execute_internal_business(workspace, 'reinspect_music', {
        'plan_path': plan_path, 'plan_sha256': sha, 'failed_receipt_path': failed_receipt_path})
    if internal is None:
        raise ValueError('soundtrack recovery requires the verified software internal connection')
    return internal
