"""Independent native-speed jobs; preparation is not execution or approval."""
from __future__ import annotations

import asyncio
import copy
from fractions import Fraction
import json
import math
from pathlib import Path
import tempfile
import uuid

from mcp import ClientSession
from mcp.client.stdio import stdio_client
from scripts.candidate_geometry_plan import write_json
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import checked_picture, inspect_live, load_job, open_working_copy, capture_frames
from scripts.openmontage_effects import (
    indexed_limits, select_exported_sequence, bind_exported_timeline, _archive,
    _parse_sequence, read_audio_bindings,
    restore_imported_inheritance,
)
from scripts.openmontage_retime import compile_retimes, mapped_source_position, speed_review_frames, _rate
from scripts.openmontage_retime_native import (
    author_native_retimes, verify_prepared_retimes, verify_retimed_sequence, capture_retime_frames,
)
from scripts.openmontage_audio import audio_tracks, source_snapshot
from scripts.openmontage_style import read_grades, read_pipeline


def preparation_path(job, raw):
    path = Path(raw)
    if (path.name != 'operation.json' or path.is_symlink() or path.parent.is_symlink()
            or path.parent.parent.resolve() != job.resolve() or not path.parent.name.startswith('retime-')):
        raise ValueError('speed preparation must remain in this parent job')
    return path


def retime_state(job, sha):
    pointer = job / 'retime-preparation-current.json'
    if not pointer.exists():
        return {}
    if pointer.is_symlink():
        raise ValueError('speed preparation pointer must remain in this job')
    path = preparation_path(job, json.loads(pointer.read_text())['receipt_path'])
    prepared = json.loads(path.read_text())
    if (prepared['job_id'] != job.name or prepared['plan_sha256'] != sha or prepared['receipt_path'] != str(path)):
        raise ValueError('speed preparation belongs to another job or plan')
    result = {'retime_preparation_status': prepared['status'], 'retime_receipt_path': str(path),
        'retime_prepared_count': len(prepared['curves'])}
    for name in ('import-attempt.json', 'retime-job-attempt.json'):
        attempt = path.parent / name
        if not attempt.exists():
            continue
        if attempt.is_symlink():
            raise ValueError('speed execution receipt must remain in this job')
        value = json.loads(attempt.read_text())
        if (value['job_id'] != job.name or value['plan_sha256'] != sha or value['receipt_path'] != str(attempt)):
            raise ValueError('speed execution belongs to another job or plan')
        result.update(retime_execution_status=value['status'])
        result['retime_execution_receipt_path'] = str(attempt)
        if value.get('canonical_job_created') and value['status'] != 'failed_requires_inspection':
            result['retime_execution_status'] = 'retime_variant_pending_review'
            result['retime_job_id'] = value['retime_job_id']
    return result


def speed_choices(receipt, current, candidates, media, limits):
    """Offer only curves accepted by the same compiler used before import."""
    compile_retimes(receipt, current, candidates, media, limits, [{'cut': 1, 'speed': 0.5}])
    sources = {row['id']: row for row in media}
    rows = []
    for cut, candidate in enumerate(candidates, 1):
        options = []
        requests = [(f'constant-{speed}', f'{speed:g}x', {'cut': cut, 'speed': speed})
            for speed in (0.5, 0.75, 1.25, 1.5, 2.0)]
        duration = candidate['record_end_frame'] - candidate['record_start_frame']
        middle = duration // 2
        ratio = _rate(sources[candidate['media_pool_item_id']]['fps']) / _rate(receipt['timeline_fps'])
        for label, speeds in (('slow-fast', (0.5, 2)), ('fast-slow', (2, 0.5))):
            first = math.floor(middle * ratio * Fraction(str(speeds[0])))
            last = first + math.floor((duration - middle) * ratio * Fraction(str(speeds[1])))
            requests.append((label, label, {'cut': cut, 'points': [
                {'record_frame': 0, 'source_offset_frame': 0},
                {'record_frame': middle, 'source_offset_frame': first},
                {'record_frame': duration, 'source_offset_frame': last}]}))
        for identity, label, request in requests:
            try:
                curve, = compile_retimes(receipt, current, candidates, media, limits, [request])
            except ValueError:
                continue
            options.append({'id': identity, 'label': label, 'request': request,
                'segment_speeds': curve['segment_speeds'], 'source_end_frame': curve['source_end_frame'],
                'sample_count': len(speed_review_frames(curve))})
        rows.append({'cut': cut, 'timeline_item_id': candidate['timeline_item_id'],
            'source_path': receipt['shots'][cut - 1]['source_path'],
            'record_duration_frames': duration, 'options': options})
    return rows


async def inspect_retimes(call, workspace, job, plan, receipt, sha):
    if receipt.get('effects_variant') or receipt.get('retime_variant') or receipt.get('style_variant', {}).get('layout_readback'):
        raise ValueError('speed choices require a single-layer parent without existing effects or speed curves')
    if checked_picture(job, receipt) is None:
        raise ValueError('complete parent picture checks before inspecting speed choices')
    before = await inspect_live(call, receipt)
    media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
    limits = await asyncio.to_thread(indexed_limits, plan)
    choices = speed_choices(receipt, before[0], before[1], media, limits)
    if await inspect_live(call, receipt) != before:
        raise ValueError('speed parent changed during choice inspection')
    return {'format': 'openmontage-retime-choices-1', 'job_id': job.name, 'plan_sha256': sha,
        'working_timeline': before[0], 'cuts': choices, 'record_cuts_unchanged': True,
        'live_timeline_modified': False, 'native_import_verified': False, 'final_film': False}


async def prepare_retimes(call, workspace, job, plan, receipt, sha, requests):
    state = retime_state(job, sha)
    if state.get('retime_preparation_status') == 'preparing' or state.get('retime_execution_status') == 'started':
        raise ValueError('inspect the unresolved speed attempt before new preparation')
    if receipt.get('style_variant', {}).get('layout_readback'):
        raise ValueError('reference inset layers need a separately supported speed variant')
    picture = checked_picture(job, receipt)
    if picture is None:
        raise ValueError('complete parent picture checks before preparing speed')
    before = await inspect_live(call, receipt)
    media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
    limits = await asyncio.to_thread(indexed_limits, plan)
    curves = compile_retimes(receipt, before[0], before[1], media, limits, requests)
    if before[2] != [{'transform': row['picture_repair']['transform_after'],
            'crop': row['picture_repair']['crop_after']} for row in picture['candidates']]:
        raise ValueError('parent repaired geometry changed')
    output = job / ('retime-' + uuid.uuid4().hex)
    output.mkdir()
    path = output / 'operation.json'
    result = {'format': 'openmontage-retime-preparation-1', 'job_id': job.name, 'plan_sha256': sha,
        'receipt_path': str(path), 'status': 'preparing', 'requests': copy.deepcopy(requests), 'curves': curves,
        'basis': {'current': before[0], 'candidates': before[1], 'geometry': before[2]},
        'live_timeline_modified': False, 'native_import_verified': False, 'visual_speed_verified': False,
        'audio_review': 'audio_not_reviewed', 'final_film': False}
    def save():
        write_json(path, result)
        write_json(job / 'retime-preparation-current.json', {'receipt_path': str(path)})
    save()
    try:
        # Resolve materializes remote-version links on a frame read after
        # its version getters. Initialize them before the immutable exports,
        # not for the first time during the later native import.
        grades = await read_grades(call, before[1])
        baseline_frames = output / 'baseline'
        baseline_frames.mkdir()
        result['baseline_frames'] = await capture_frames(call, before[1], before[0]['id'], baseline_frames)
        if await inspect_live(call, receipt) != before or await read_grades(call, before[1]) != grades:
            raise ValueError('parent changed during speed baseline initialization')
        backup = output / 'BeforeRetime.drp'
        if not (await call('project_manager', 'export_project', {'name': receipt['project']['name'],
                'path': str(backup), 'with_stills_and_luts': True}))['success']:
            raise ValueError('Resolve did not export the speed project backup')
        result.update(project_backup=str(backup), project_backup_sequence=select_exported_sequence(backup, receipt, before[1]))
        original = output / 'BeforeRetime.drt'
        if not (await call('timeline', 'export_timeline_checked', {'path': str(original),
                'format': 'drt', 'require_temp_path': False}))['success']:
            raise ValueError('Resolve did not export the speed timeline')
        sequence = bind_exported_timeline(original, receipt, before[1])
        target = output / 'Retime.drt'
        authored = await asyncio.to_thread(author_native_retimes, workspace, original, target, sequence, curves, media)
        result.update(native_timeline_export=str(original), exported_sequence=sequence,
            prepared_timeline=str(target), authored=authored, artifact_type='resolve_native_drt')
        if (await inspect_live(call, receipt) != before or checked_picture(job, receipt) != picture
                or await asyncio.to_thread(indexed_limits, plan) != limits
                or await read_grades(call, before[1]) != grades):
            raise ValueError('parent picture or indexed source range changed during speed preparation')
        result['status'] = 'retime_prepared_pending_native_import'
        return result
    except BaseException as error:
        result.update(status='cancelled' if isinstance(error, asyncio.CancelledError) else 'failed',
            error=f'{type(error).__name__}: {error}')
        raise
    finally:
        save()


async def read_video_probes(call, *, allow_transitions=False):
    items = (await call('timeline', 'get_items', {'track_type': 'video', 'index': 1}))['items']
    probes, geometry = [], []
    for index, item in enumerate(items):
        locator = {'track_type': 'video', 'track_index': 1, 'item_index': index}
        if (await call('timeline_item', 'get_unique_id', locator))['id'] != item['id']:
            raise ValueError('native speed item locator changed')
        media = await call('timeline_item', 'get_media_pool_item', locator)
        if allow_transitions and not media.get('id'):
            # The archive gate must subsequently prove each non-media item is
            # an exact requested transition, never a missing source clip.
            probes.append({'item': item, 'media': media})
            continue
        probes.append({'item': item, 'media': media,
            'source_start': (await call('timeline_item', 'get_source_start_frame', locator))['frame'],
            'source_end': (await call('timeline_item', 'get_source_end_frame', locator))['frame']})
        geometry.append({'transform': await call('timeline_item', 'get_transform', locator),
            'crop': await call('timeline_item', 'get_crop', locator)})
    return probes, geometry


def retime_picture_parameter_root(root, variant):
    """A music copy preserves picture parameters, not its removed audio FX.

    Only the published native music-duplicate binding has this scope. Its audio
    ownership/removal/import has separate exact readbacks. Ordinary speed
    imports continue to compare the complete native parameter inventory.
    """
    if variant.get('binding_method') != 'native_timeline_duplicate_preserved_retime':
        return root
    picture = copy.deepcopy(root)
    for track in picture.findall('./AudioTrackVec'):
        picture.remove(track)
    return picture


def prepared_music_parameter_root(root, applied):
    """Remove only this verified append's new, effect-free audio track.

    Existing tracks remain in the native comparison. A soundtrack append adds
    an empty EffectFiltersBA record in Resolve 21; that is not a video effect
    change. Never hide modified audio effects or an unowned/extra track.
    """
    from scripts.openmontage_effects import _content
    from xml.etree.ElementTree import Element
    result = copy.deepcopy(root)
    wrappers = result.findall('./AudioTrackVec')
    index = applied['track_index']
    if len(wrappers) != 1 or index != len(applied['before_audio']) + 1:
        raise ValueError('prepared soundtrack native track does not match its append')
    tracks = wrappers[0].findall('Element')
    if len(tracks) != index:
        raise ValueError('prepared soundtrack native track count changed')
    track = tracks[index - 1]
    clips = list(track.iter('Sm2TiAudioClip'))
    if len(clips) != 1 or clips[0].attrib.get('DbId') != applied['timeline_item']['id']:
        raise ValueError('prepared soundtrack native clip identity changed')
    for parameter in track.iter():
        if (parameter.tag in {'pLmVerTable', 'EffectFiltersBA', 'Radiometry'}
                and (parameter.tag != 'EffectFiltersBA'
                     or _content(parameter) != _content(Element('EffectFiltersBA')))):
            raise ValueError('prepared soundtrack has unverified native audio effects')
    wrappers[0].remove(track)
    return result


async def verify_variant_live(call, workspace, receipt, current, probes, media, output):
    variant = receipt['retime_variant']
    if not (await call('project_manager', 'export_project', {'name': receipt['project']['name'],
            'path': str(output), 'with_stills_and_luts': True}))['success']:
        raise ValueError('Resolve did not export the native speed readback')
    verified = await asyncio.to_thread(verify_retimed_sequence, workspace, output, current, probes,
        variant['basis_receipt'], variant['basis_candidates'], variant['exported_sequence'], variant['curves'], media,
        **({'effects': receipt['effects_variant']['effects']} if receipt.get('effects_variant') else {}))
    from scripts.openmontage_native_history import compare_recovered_parameters
    native = Path(variant['native_readback_path'])
    if native.is_symlink() or not native.is_file():
        raise ValueError('native speed preservation readback is missing')
    before_root = _parse_sequence(_archive(native)[variant['native_readback_entry']])
    root = _parse_sequence(_archive(output)[verified['entry']])
    before_picture = retime_picture_parameter_root(before_root, variant)
    after_picture = retime_picture_parameter_root(root, variant)
    if not await asyncio.to_thread(compare_recovered_parameters, workspace, before_picture, after_picture):
        # Verify the live soundtrack independently before recognizing its one
        # new track. This does not change or replace the immutable speed basis.
        from scripts.openmontage_audio import applied_music_state
        from scripts.openmontage_preview import final_audio_binding
        # The published variant binds its own job operation, not the temporary
        # directory used for this inspection export.
        operation_path = variant.get('operation_receipt_path')
        if not operation_path:
            raise ValueError('native speed grade/effect parameters changed')
        operation_path = Path(operation_path)
        job = operation_path.parent
        if operation_path.name == 'retime-job-attempt.json':
            operation = json.loads(operation_path.read_text())
            job = workspace / 'work' / operation['retime_job_id']
        state = applied_music_state(job, receipt['openmontage_plan_sha256'])
        if state['music_apply_status'] != 'soundtrack_applied_pending_listening_render':
            raise ValueError('native speed grade/effect parameters changed')
        await final_audio_binding(call, job, receipt, receipt['openmontage_plan_sha256'], 'prepared_music', current)
        applied = json.loads(Path(state['music_apply_receipt_path']).read_text())
        after_picture = prepared_music_parameter_root(root, applied)
        if not await asyncio.to_thread(compare_recovered_parameters, workspace, before_picture, after_picture):
            raise ValueError('native speed grade/effect parameters changed')
    return verified


def review_candidates(verified, parent_candidates, curves):
    by_cut = {row['cut']: row for row in curves}
    result = []
    for index, (row, parent) in enumerate(zip(verified['clips'], parent_candidates, strict=True)):
        item = row['item']
        candidate = {**copy.deepcopy(parent), 'timeline_item_id': item['id'],
            'item_index': row['item_index'] if 'raw_timeline_items' in verified else index,
            'source_start_frame': row['source_start_frame'], 'source_end_frame': row['source_end_frame']}
        curve = by_cut.get(index + 1)
        if curve:
            candidate['frames'] = []
            for frame_index, offset in enumerate((0, item['duration'] // 2, item['duration'] - 1), 1):
                record = item['start'] + offset
                position = mapped_source_position(curve, record)
                candidate['frames'].append({'index': frame_index, 'record_frame': record,
                    'expected_source_frame': position.numerator // position.denominator,
                    'source_time_seconds': float(position / Fraction(**curve['source_rate']))})
        result.append(candidate)
    return result


async def inspect_retime_variant(call, receipt, current, native, media):
    variant = receipt['retime_variant']
    if receipt.get('effects_variant'):
        probes, geometry = await read_video_probes(call, allow_transitions=True)
        clips = [row for row in probes if row['media'].get('id')]
        if (geometry != variant['geometry'] or [row['item'] for row in clips] != receipt['timeline_items']
                or [(row['source_start'], row['source_end']) for row in clips]
                != [(row['source_start'], row['source_end']) for row in native]):
            raise ValueError('joint speed/effect source or geometry changed')
    else:
        probes = [{'item': item, 'media': {'id': candidate['media_pool_item_id']},
            'source_start': source['source_start'], 'source_end': source['source_end']}
            for item, candidate, source in zip(receipt['timeline_items'], variant['review_candidates'], native, strict=True)]
        # Read the actual pool identity as well, not only the stored candidate ID.
        for index, probe in enumerate(probes):
            probe['media'] = await call('timeline_item', 'get_media_pool_item',
                {'track_type': 'video', 'track_index': 1, 'item_index': index})
    with tempfile.TemporaryDirectory(prefix='openmontage-retime-readback-') as folder:
        verified = await verify_variant_live(call, Path(variant['workspace_root']), receipt, current,
            probes, media, Path(folder) / 'Readback.drp')
    if receipt.get('effects_variant'):
        from scripts.openmontage_retime_effects import joint_review_candidates
        candidates = joint_review_candidates(verified, variant['basis_candidates'], variant['curves'],
            receipt['effects_variant']['effects'], media)
    else:
        candidates = review_candidates(verified, variant['basis_candidates'], variant['curves'])
    if candidates != variant['review_candidates']:
        raise ValueError('native speed review bindings changed')
    if (await read_pipeline(call) != variant['pipeline']
            or [row['item'] for row in await read_grades(call, candidates)] != variant['grade_readback']):
        raise ValueError('native speed pipeline or grades changed')
    return candidates, verified


async def capture_retime_job_frames(call, receipt, current, candidates, output):
    variant = receipt['retime_variant']
    media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
    probes, geometry = await read_video_probes(call, allow_transitions=bool(receipt.get('effects_variant')))
    if geometry != variant['geometry']:
        raise ValueError('native speed picture geometry changed')
    with tempfile.TemporaryDirectory(prefix='openmontage-retime-capture-') as folder:
        verified = await verify_variant_live(call, Path(variant['workspace_root']), receipt, current,
            probes, media, Path(folder) / 'Before.drp')
        cuts = {row['cut'] for row in variant['curves']}
        ordinary = [{**candidate, 'cut_index': index} for index, candidate in enumerate(candidates, 1) if index not in cuts]
        frames = []
        if ordinary:
            normal = output / 'normal'
            normal.mkdir()
            frames.extend(await capture_frames(call, ordinary, current['id'], normal))
        sampling = verified
        if receipt.get('effects_variant'):
            from scripts.openmontage_retime_effects import joint_speed_samples
            samples = joint_speed_samples(variant['curves'], candidates, receipt['effects_variant']['effects'])
            sampling = copy.deepcopy(verified)
            for row in sampling['clips']:
                if row['retimed']:
                    row['frames'] = samples[row['cut']]
        speed_frames = await capture_retime_frames(call, current, sampling, receipt['timeline_fps'], output / 'retime')
        for frame in speed_frames:
            base = {row['record_frame'] for row in candidates[frame['cut_index'] - 1]['frames']}
            if frame['record_frame'] not in base:
                frame['frame_kind'] = 'native_retime'
            frame['retime_sample'] = True
        frames.extend(speed_frames)
        if receipt.get('effects_variant'):
            from scripts.openmontage_effects import capture_dissolve_frames
            effects = receipt['effects_variant']['effects']
            composites = await capture_dissolve_frames(call, current, verified['raw_timeline_items'],
                {'status': 'native_effect_structure_verified', 'clips': verified['clips']}, effects,
                receipt['timeline_fps'], output / 'effect-frames', curves=variant['curves'])
            frames.extend({**row, 'frame_kind': 'native_effect', 'cut_index': row['after_cut']} for row in composites)
        fresh, fresh_geometry = await read_video_probes(call, allow_transitions=bool(receipt.get('effects_variant')))
        if (fresh != probes or fresh_geometry != geometry
                or await verify_variant_live(call, Path(variant['workspace_root']), receipt, current,
                    fresh, media, Path(folder) / 'After.drp') != verified):
            raise ValueError('native speed content changed during picture capture')
    return sorted(frames, key=lambda row: (row['cut_index'], row['record_frame']))


def checked_retime_frames(job, receipt, checked):
    review = checked.get('retime_review', {})
    variant = receipt['retime_variant']
    if receipt.get('effects_variant'):
        from scripts.openmontage_retime_effects import joint_speed_samples
        samples = joint_speed_samples(variant['curves'], variant['review_candidates'], receipt['effects_variant']['effects'])
    else:
        samples = {curve['cut']: speed_review_frames(curve) for curve in variant['curves']}
    expected = [(cut, row['record_frame']) for cut, rows in samples.items() for row in rows]
    frames = review.get('frames', [])
    if ([(row['cut_index'], row['record_frame']) for row in frames] != expected
            or len(review.get('observations', [])) != len(frames)
            or [row['path'] for row in review['observations']] != [row['path'] for row in frames]):
        raise ValueError('speed picture review must cover every current curve sample')
    for frame in frames:
        image = Path(frame['path'])
        if image.is_symlink() or not image.is_file() or not image.resolve().is_relative_to(job.resolve()):
            raise ValueError('speed picture frame is missing or outside its job')


async def run_retime_preparation(workspace, plan_path, sha, requests):
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, sha)
    job, plan, receipt = load_job(workspace, plan_path, sha)
    async with stdio_client(_server_from_config(workspace / '.claude/montage-mcp.json')) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {'action': action, 'params': params or {}}))
            await call('resolve_control', 'launch')
            return await prepare_retimes(call, workspace, job, plan, receipt, sha, requests)


async def run_retime_inspection(workspace, plan_path, sha):
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, sha)
    job, plan, receipt = load_job(workspace, plan_path, sha)
    async with stdio_client(_server_from_config(workspace / '.claude/montage-mcp.json')) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {'action': action, 'params': params or {}}))
            await call('resolve_control', 'launch')
            return await inspect_retimes(call, workspace, job, plan, receipt, sha)


def grade_content(values):
    return [{key: value for key, value in row['item'].items() if key != 'id'} for row in values]


def audio_content(values):
    return [{**track, 'items': [{key: value for key, value in item.items() if key != 'id'}
        for item in track['items']]} for track in values]


async def execute_prepared_retimes(call, workspace, job, plan, receipt, sha, raw):
    """Consume one preparation once, even when an import reply is lost."""
    path = preparation_path(job, raw)
    state = retime_state(job, sha)
    if (state.get('retime_receipt_path') != str(path)
            or state.get('retime_preparation_status') != 'retime_prepared_pending_native_import'
            or state.get('retime_execution_status') is not None):
        raise ValueError('execute only the latest unattempted speed preparation')
    prepared = json.loads(path.read_text())
    if prepared['artifact_type'] != 'resolve_native_drt':
        raise ValueError('speed execution requires the native DRT preparation')
    artifacts = [Path(prepared[key]) for key in ('project_backup', 'native_timeline_export', 'prepared_timeline')]
    if any(p.is_symlink() or not p.is_file() or p.parent.resolve() != path.parent.resolve() for p in artifacts):
        raise ValueError('speed artifacts must remain in their preparation')
    if checked_picture(job, receipt) is None:
        raise ValueError('complete parent picture checks before importing speed')
    before = await inspect_live(call, receipt)
    if before != (prepared['basis']['current'], prepared['basis']['candidates'], prepared['basis']['geometry']):
        raise ValueError('speed parent picture or native ranges changed')
    media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
    curves = compile_retimes(receipt, before[0], before[1], media, await asyncio.to_thread(indexed_limits, plan), prepared['requests'])
    sequence = bind_exported_timeline(artifacts[1], receipt, before[1])
    if (curves != prepared['curves'] or sequence != prepared['exported_sequence']
            or select_exported_sequence(artifacts[0], receipt, before[1]) != prepared['project_backup_sequence']):
        raise ValueError('speed preparation source, index or native bindings changed')
    await asyncio.to_thread(verify_prepared_retimes, workspace, artifacts[1], artifacts[2], sequence,
        curves, media, prepared['authored']['bindings'])
    original = await source_snapshot(call, receipt)
    audio = await audio_tracks(call)
    audio_bindings = await read_audio_bindings(call, audio)
    grades, pipeline = await read_grades(call, before[1]), await read_pipeline(call)
    timelines = (await call('timeline', 'list'))['timelines']
    if await inspect_live(call, receipt) != before:
        raise ValueError('speed parent changed before import')
    attempt = path.parent / 'import-attempt.json'
    result = {'format': 'openmontage-retime-execution-1', 'job_id': job.name, 'plan_sha256': sha,
        'prepared_receipt_path': str(path), 'receipt_path': str(attempt), 'status': 'started',
        'native_import_verified': False, 'canonical_job_created': False, 'visual_speed_verified': False,
        'audio_review': 'audio_not_reviewed', 'final_film': False}
    with attempt.open('x') as stream:
        json.dump(result, stream)
    output = path.parent / 'native-execution'
    def save():
        write_json(attempt, result)
    try:
        output.mkdir()
        # Compare the complete fresh parent's native parameters before mutation.
        preflight = output / 'ParentReadback.drp'
        if not (await call('project_manager', 'export_project', {'name': receipt['project']['name'],
                'path': str(preflight), 'with_stills_and_luts': True}))['success']:
            raise ValueError('native speed parent readback export failed')
        live_sequence = select_exported_sequence(preflight, receipt, before[1])
        parent_root = _parse_sequence(_archive(preflight)[live_sequence['entry']])
        # DRT and DRP exports encode grade Bodies differently. Compare a fresh
        # project export to the preparation's project export, not its DRT clone.
        # The DRT authoring preflight above still verifies every other byte.
        prepared_root = _parse_sequence(_archive(artifacts[0])[prepared['project_backup_sequence']['entry']])
        from scripts.openmontage_native_history import compare_recovered_parameters
        if not await asyncio.to_thread(compare_recovered_parameters, workspace, parent_root, prepared_root):
            raise ValueError('prepared speed native parameters no longer match the parent')
        imported = await call('timeline', 'import_timeline_checked', {'path': str(artifacts[2]),
            'timeline_name': 'OpenMontage Speed ' + path.parent.name[-12:],
            'import_source_clips': False, 'require_temp_path': False})
        result['import_response'] = imported
        save()
        after = (await call('timeline', 'list'))['timelines']
        prior = {row['id']: row['name'] for row in timelines}
        fresh = [row for row in after if row['id'] not in prior]
        if (imported.get('success') is not True or imported.get('created_new') is not True
                or len(fresh) != 1 or fresh[0]['id'] != imported.get('id')
                or {row['id']: row['name'] for row in after if row['id'] in prior} != prior):
            raise ValueError('speed import did not create exactly one independent timeline')
        result['working_timeline'] = fresh[0]
        save()
        if not (await call('timeline', 'set_current', {'index': fresh[0]['index']}))['success']:
            raise ValueError('native speed timeline selection failed')
        current = await call('timeline', 'get_current')
        if (current['id'], current['name']) != (fresh[0]['id'], fresh[0]['name']):
            raise ValueError('native speed current timeline differs from the imported identity')
        def save_setting(response):
            result['settings_mutation_response'] = response
            save()
        archives = await restore_imported_inheritance(call, current, after, save_setting, 'openmontage-' + path.parent.name)
        result['recoverable_archives'] = archives
        probes, geometry = await read_video_probes(call)
        readback = output / 'ImportedReadback.drp'
        if not (await call('project_manager', 'export_project', {'name': receipt['project']['name'],
                'path': str(readback), 'with_stills_and_luts': True}))['success']:
            raise ValueError('native speed readback export failed')
        verified = await asyncio.to_thread(verify_retimed_sequence, workspace, readback, current, probes,
            receipt, before[1], sequence, curves, media)
        candidates = review_candidates(verified, before[1], curves)
        child_grades = await read_grades(call, candidates)
        child_audio = await audio_tracks(call)
        child_root = _parse_sequence(_archive(readback)[verified['entry']])
        if (geometry != before[2] or await read_pipeline(call) != pipeline
                or grade_content(child_grades) != grade_content(grades)
                or audio_content(child_audio) != audio_content(audio)
                or await read_audio_bindings(call, child_audio) != audio_bindings
                or not await asyncio.to_thread(compare_recovered_parameters, workspace, parent_root, child_root)):
            raise ValueError('native speed import changed picture, native grades or audio')
        name = 'OpenMontage Speed ' + path.parent.name[-12:]
        if not (await call('timeline', 'set_name', {'name': name}))['success']:
            raise ValueError('native speed timeline rename failed')
        renamed = await call('timeline', 'get_current')
        if renamed != {**current, 'name': name}:
            raise ValueError('native speed timeline name did not read back')
        variant = {'parent_job_id': job.name, 'workspace_root': str(workspace.resolve()),
            'native_execution_receipt_path': str(attempt), 'basis_receipt': copy.deepcopy(receipt),
            'basis_candidates': before[1], 'exported_sequence': sequence, 'curves': curves,
            'review_candidates': candidates, 'geometry': geometry,
            'grade_readback': [row['item'] for row in child_grades], 'pipeline': pipeline,
            'native_readback_path': str(readback), 'native_readback_entry': verified['entry']}
        frames = await capture_retime_frames(call, renamed, {**verified, 'timeline_id': renamed['id']},
            receipt['timeline_fps'], output / 'speed-frames')
        final = output / 'SpeedVerified.drp'
        envelope = {**copy.deepcopy(receipt), 'retime_variant': variant}
        fresh_probes, fresh_geometry = await read_video_probes(call)
        if fresh_probes != probes or fresh_geometry != geometry:
            raise ValueError('native speed range or geometry changed during capture')
        if await verify_variant_live(call, workspace, envelope, renamed, fresh_probes, media, final) != {**verified, 'timeline_id': renamed['id']}:
            raise ValueError('native speed map changed during capture')
        if (await read_grades(call, candidates) != child_grades or await read_pipeline(call) != pipeline
                or await audio_tracks(call) != child_audio or await read_audio_bindings(call, child_audio) != audio_bindings):
            raise ValueError('native speed grades or audio changed during capture')
        if {row['id']: row['name'] for row in (await call('timeline', 'list'))['timelines']} != {
                **prior, fresh[0]['id']: name, **{row['id']: row['name'] for row in archives}}:
            raise ValueError('native speed execution has an unexplained timeline change')
        variant.update(native_readback_path=str(final))
        result.update(status='native_retime_variant_pending_review', native_import_verified=True,
            working_timeline=renamed, timeline_items=[row['item'] for row in verified['clips']],
            retime_variant=variant, after_frames=frames)
    except BaseException as error:
        result.update(status='failed_requires_inspection', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        try:
            await open_working_copy(call, receipt)
            if (await inspect_live(call, receipt) != before or await source_snapshot(call, receipt) != original
                    or await audio_tracks(call) != audio or await read_audio_bindings(call, audio) != audio_bindings
                    or await read_grades(call, before[1]) != grades or await read_pipeline(call) != pipeline):
                raise ValueError('original or parent changed during native speed import')
            result['original_and_parent_unchanged'] = True
        except BaseException as error:
            result.update(status='failed_requires_inspection', error=f'{type(error).__name__}: {error}')
            raise
        finally:
            save()
    return result


async def publish_retime_job(call, workspace, parent, plan, receipt, sha, native):
    from scripts.openmontage_preview import capture_job_frames
    from scripts.openmontage_audio import inherit_applied_music
    from scripts.openmontage_rhythm import rhythm_artifacts, copy_rhythm_artifacts
    if (native['status'] != 'native_retime_variant_pending_review' or not native['native_import_verified']
            or not native['original_and_parent_unchanged'] or native['job_id'] != parent.name
            or native['plan_sha256'] != sha or native['canonical_job_created']):
        raise ValueError('speed publication requires one completed native import')
    execution = Path(native['receipt_path'])
    preparation_path(parent, native['prepared_receipt_path'])
    if execution.name != 'import-attempt.json' or execution.parent != Path(native['prepared_receipt_path']).parent:
        raise ValueError('native speed publication receipt does not belong to the preparation')
    if execution.is_symlink() or json.loads(execution.read_text()) != native:
        raise ValueError('native speed publication requires the unchanged saved execution readback')
    attempt = execution.parent / 'retime-job-attempt.json'
    result = {'format': 'openmontage-retime-job-1', 'job_id': parent.name, 'plan_sha256': sha,
        'receipt_path': str(attempt), 'status': 'started', 'canonical_job_created': False,
        'native_execution_receipt_path': str(execution), 'visual_speed_verified': False,
        'audio_review': 'audio_not_reviewed', 'final_film': False}
    with attempt.open('x') as stream:
        json.dump(result, stream)
    child = workspace / 'work' / ('openmontage-app-' + uuid.uuid4().hex)
    def save():
        write_json(attempt, result)
        if child.is_dir():
            write_json(child / 'retime-job-operation.json', result)
    try:
        parent_before = await inspect_live(call, receipt)
        original = await source_snapshot(call, receipt)
        rhythm = rhythm_artifacts(parent, sha)
        child.mkdir()
        result.update(retime_job_id=child.name, retime_plan_path=str(child / 'assembly-plan.json'))
        variant = copy.deepcopy(receipt)
        for key in ('picture_check_receipt', 'picture_preview', 'project_export'):
            variant.pop(key, None)
        variant.update(source_timeline=receipt['working_timeline'], working_timeline=native['working_timeline'],
            timeline_items=native['timeline_items'], retime_variant=copy.deepcopy(native['retime_variant']))
        variant['retime_variant']['operation_receipt_path'] = str(attempt)
        result['retime_variant'] = copy.deepcopy(variant['retime_variant'])
        if variant.get('style_variant'):
            variant['style_variant']['grade_readback'] = variant['retime_variant']['grade_readback']
        save()
        await open_working_copy(call, variant)
        current, candidates, geometry = await inspect_live(call, variant)
        await inherit_applied_music(call, parent, child, variant, sha,
            binding_method='native_speed_import_inherited_track_no_audio_append')
        output = child / ('preview-' + uuid.uuid4().hex)
        output.mkdir()
        frames = await capture_job_frames(call, variant, current, candidates, output)
        if await inspect_live(call, variant) != (current, candidates, geometry):
            raise ValueError('speed child changed during its independent frame capture')
        capture = {'job_id': child.name, 'plan_sha256': sha, 'operation': 'frames', 'status': 'frames_ready_for_review',
            'picture_verification': 'pending', 'picture_preview': None, 'frames': frames,
            'review_timeline': current, 'review_candidates': candidates, 'review_geometry': geometry,
            'frame_capture_receipt': str(output / 'operation.json'), 'final_film': False, 'audio_review': 'audio_not_reviewed'}
        write_json(output / 'operation.json', capture)
        write_json(child / 'preview-current.json', capture)
        await open_working_copy(call, receipt)
        if await inspect_live(call, receipt) != parent_before or await source_snapshot(call, receipt) != original:
            raise ValueError('parent or original changed during speed child publication')
        copy_rhythm_artifacts(parent, child, sha, rhythm)
        write_json(child / 'resolve-receipt.json', variant)
        write_json(child / 'assembly-plan.json', plan)
        from scripts.openmontage_project import ARTIFACTS
        for name in ARTIFACTS:
            source = parent / (name + '.json')
            if source.is_file():
                write_json(child / (name + '.json'), json.loads(source.read_text()))
        result.update(status='retime_variant_pending_review', canonical_job_created=True, working_timeline=current,
            after_frames=frames)
        native.update(canonical_job_created=True, retime_job_id=child.name)
        write_json(execution, native)
        return result
    except BaseException as error:
        result.update(status='failed_requires_inspection', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        try:
            await open_working_copy(call, receipt)
        except BaseException as error:
            result.update(status='failed_requires_inspection', error=f'{type(error).__name__}: {error}')
            raise
        finally:
            save()


async def run_retime_execution(workspace, plan_path, sha, prepared_path):
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, sha)
    job, plan, receipt = load_job(workspace, plan_path, sha)
    async with stdio_client(_server_from_config(workspace / '.claude/montage-mcp.json')) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {'action': action, 'params': params or {}}))
            await call('resolve_control', 'launch')
            native = await execute_prepared_retimes(call, workspace, job, plan, receipt, sha, prepared_path)
            return await publish_retime_job(call, workspace, job, plan, receipt, sha, native)
