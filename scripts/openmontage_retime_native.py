"""Native speed-map preparation; preserve all other archive bytes and grades."""
import json
import math
from fractions import Fraction
from pathlib import Path
import re
import subprocess
import uuid
from zipfile import ZipFile
from scripts.openmontage_effects import _archive, _parse_sequence, _video_items, SEQUENCE_ENTRY
from scripts.openmontage_retime import native_timemap_spec, speed_review_frames, _rate


def codec_maps(workspace, rows):
    config = json.loads((workspace / '.claude/montage-mcp.json').read_text())['mcpServers']['davinci-resolve-advanced']
    process = subprocess.run([config['command'], str(Path(__file__).with_name('native_retime_maps.mjs')), str(workspace)],
        input=json.dumps(rows), text=True, capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError('native speed codec failed: ' + process.stderr.strip())
    values = json.loads(process.stdout)
    if len(values) != len(rows):
        raise ValueError('native speed codec coverage changed')
    return values


def _replace_map(data, identity, old_hex, new_hex):
    pattern = rb'(<Sm2TiVideoClip\b[^>]*\bDbId="' + re.escape(identity.encode()) + rb'"[^>]*>)([\s\S]*?)(</Sm2TiVideoClip>)'
    matches = list(re.finditer(pattern, data))
    if len(matches) != 1:
        raise ValueError('native speed clip locator is ambiguous')
    match = matches[0]
    old = b'<MediaTimemapBA>' + old_hex.encode() + b'</MediaTimemapBA>'
    new = b'<MediaTimemapBA>' + new_hex.encode() + b'</MediaTimemapBA>'
    if match[2].count(old) != 1:
        raise ValueError('native speed map locator changed')
    replacement = match[1] + match[2].replace(old, new, 1) + match[3]
    return data[:match.start()] + replacement + data[match.end():]


def identity_map_matches(value, source):
    last = float(Fraction(int(source['frames']) - 1) / _rate(source['fps']))
    seconds = value.get('seconds')
    expected = [last] if isinstance(seconds, list) and len(seconds) == 1 else [last, 0, last, 0, last]
    return (value['form'] == 'identity' and value.get('type') == 2
        and isinstance(seconds, list) and len(seconds) == len(expected)
        and all(math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12) for a, b in zip(seconds, expected)))


def author_native_retimes(workspace, source, target, sequence, curves, media):
    """Write a new DRT changing only exactly bound clip MediaTimemapBA values.

    This does not import a timeline or certify speed/source-origin pixels.
    Curves are produced by compile_retimes against the actual native basis.
    """
    if source.resolve() == target.resolve() or target.exists() or target.is_symlink():
        raise ValueError('native speed preparation requires a new output')
    entries = _archive(source)
    if [name for name in entries if SEQUENCE_ENTRY.search(name)] != [sequence['entry']]:
        raise ValueError('native speed preparation requires one exported sequence')
    root = _parse_sequence(entries[sequence['entry']])
    if root.tag != 'Sm2SequenceContainer' or root.attrib['DbId'] != sequence['timeline_uuid']:
        raise ValueError('native speed sequence identity changed')
    elements = _video_items(root)
    if any(len(element) != 1 or element[0].tag != 'Sm2TiVideoClip' for element in elements):
        raise ValueError('native speed author needs the bound single-layer clip sequence')
    clips = [element[0] for element in elements]
    if len(clips) != len(sequence['clips']):
        raise ValueError('native speed author needs the bound single-layer clip sequence')
    for clip, expected in zip(clips, sequence['clips'], strict=True):
        observed = {'id':clip.attrib['DbId'], 'start':int(clip.findtext('Start')),
            'duration':int(clip.findtext('Duration')),
            'source_start_frame':int((clip.findtext('In') or '0').split('|')[0]),
            'source_path':clip.findtext('MediaFilePath')}
        if observed != expected:
            raise ValueError('native speed exported clip bindings changed')
    by_id = {row['id']: row for row in media}
    specs, bindings, seen = [], [], set()
    for curve in curves:
        clip = clips[curve['cut'] - 1]
        exported_id = sequence['live_to_exported_item_ids'][curve['timeline_item_id']]
        native_in = int((clip.findtext('In') or '0').split('|')[0])
        if (exported_id in seen or clip.attrib['DbId'] != exported_id
                or clip.findtext('MediaFilePath') != curve['source_path']
                or int(clip.findtext('Start')) != curve['record_start_frame']
                or int(clip.findtext('Duration')) != curve['record_end_frame'] - curve['record_start_frame']):
            raise ValueError('native speed clip identity, source or record range changed')
        seen.add(exported_id)
        if by_id[curve['media_pool_item_id']]['file_path'] != curve['source_path']:
            raise ValueError('native speed media binding changed')
        spec = native_timemap_spec(curve, native_in, int(by_id[curve['media_pool_item_id']]['frames']))
        spec['uniqueId'] = str(uuid.uuid4())
        specs.append(spec)
        bindings.append({'cut': curve['cut'], 'exported_item_id': exported_id,
            'old_hex': clip.findtext('MediaTimemapBA'), 'spec': spec})
    if not bindings:
        raise ValueError('choose at least one native speed curve')
    by_path = {row['file_path']: row for row in media}
    previous = codec_maps(workspace, [{'hex': clip.findtext('MediaTimemapBA')} for clip in clips])
    for value, clip in zip(previous, clips, strict=True):
        if not identity_map_matches(value, by_path[clip.findtext('MediaFilePath')]):
            raise ValueError('existing native speed map is not the bound full-media identity')
    encoded = codec_maps(workspace, specs)
    data = entries[sequence['entry']]
    for binding, value in zip(bindings, encoded, strict=True):
        if value['keyframes'] != binding['spec']['keyframes']:
            raise ValueError('native speed codec changed keyframes')
        data = _replace_map(data,binding['exported_item_id'],binding['old_hex'],value['hex'])
        binding['new_hex'] = value['hex']
    entries[sequence['entry']] = data
    with ZipFile(source) as original, ZipFile(target, 'x') as changed:
        for info in original.infolist():
            changed.writestr(info, entries.get(info.filename, b''))
    proof = verify_authored_retimes(source, target, sequence, bindings)
    return {'bindings': bindings, 'offline_verification': proof,
        'native_import_verified': False, 'native_source_origin_verified': False,
        'visual_speed_verified': False}


def verify_authored_retimes(before, after, sequence, bindings):
    old, new = _archive(before), _archive(after)
    target = sequence['entry']
    if set(old) != set(new) or any(old[name] != new[name] for name in old if name != target):
        raise ValueError('native speed author changed other archive entries')
    restored = new[target]
    seen = set()
    for row in bindings:
        if row['exported_item_id'] in seen:
            raise ValueError('duplicate native speed binding')
        seen.add(row['exported_item_id'])
        restored = _replace_map(restored,row['exported_item_id'],row['new_hex'],row['old_hex'])
    if not bindings or restored != old[target]:
        raise ValueError('native speed author changed clips, grades, audio or timeline settings')
    return {'status': 'offline_speed_maps_verified', 'speed_map_count': len(bindings),
        'all_other_native_content_unchanged': True, 'native_import_verified': False}


def verify_prepared_retimes(workspace, before, after, sequence, curves, media, bindings):
    """Rebind the prepared bytes to fresh curves before any native import.

    Reversibility alone does not establish that replacement maps implement
    the requested speeds. Decode them with the existing native codec as well.
    """
    proof = verify_authored_retimes(before, after, sequence, bindings)
    if [row['cut'] for row in bindings] != [row['cut'] for row in curves]:
        raise ValueError('prepared speed maps do not cover the current requested cuts')
    sources = {row['id']: row for row in media}
    source_paths = {row['file_path']: row for row in media}
    original = _parse_sequence(_archive(before)[sequence['entry']])
    clips = [element[0] for element in _video_items(original)]
    previous = codec_maps(workspace, [{'hex': clip.findtext('MediaTimemapBA')} for clip in clips])
    if any(not identity_map_matches(value, source_paths[clip.findtext('MediaFilePath')])
            for clip, value in zip(clips, previous, strict=True)):
        raise ValueError('prepared speed basis no longer has the full-media identity maps')
    decoded = codec_maps(workspace, [{'hex': row['new_hex']} for row in bindings])
    for binding, curve, value in zip(bindings, curves, decoded, strict=True):
        clip = sequence['clips'][curve['cut'] - 1]
        expected = native_timemap_spec(curve, clip['source_start_frame'],
            int(sources[curve['media_pool_item_id']]['frames']))
        if (binding['exported_item_id'] != sequence['live_to_exported_item_ids'][curve['timeline_item_id']]
                or binding['spec'] != {**expected, 'uniqueId': binding['spec']['uniqueId']}
                or value['form'] != 'retimed' or value['keyframes'] != expected['keyframes']
                or value['recordDurationSec'] != expected['recordDurationSec']
                or value['sourceDurationSec'] != expected['sourceDurationSec']):
            raise ValueError('prepared native speed map differs from the current curve')
    return proof


def verify_retimed_sequence(workspace, path, current, probes, receipt, candidates,
                            sequence, curves, media, *, effects=None):
    """Bind a live-ID project export to SDK ranges and every requested speed map.

    A DRT export clones IDs, so it cannot substitute for this live-ID DRP
    readback. Normal-speed duration-derived source ends do not verify retimes.
    This gate covers maps/ranges only; grades/audio/geometry need their own
    preservation checks, and captured pixels need a new review.
    """
    ids = [row['item']['id'] for row in probes]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('native speed readback has ambiguous item identities')
    matches = []
    for entry, data in _archive(path).items():
        if not SEQUENCE_ENTRY.search(entry):
            continue
        root = _parse_sequence(data)
        elements = root.findall('./VideoTrackVec/Element/Sm2TiTrack/Items/Element')
        if [node[0].attrib.get('DbId') for node in elements if len(node) == 1] == ids:
            matches.append((entry, root))
    if len(matches) != 1 or matches[0][1].tag != 'Sm2SequenceContainer':
        raise ValueError('cannot uniquely bind the native speed live sequence')
    entry, root = matches[0]
    elements = _video_items(root)
    raw_items = [row['item'] for row in probes]
    clip_indexes = list(range(len(elements)))
    if effects is not None:
        from scripts.openmontage_effects import verify_imported_sequence
        layout = verify_imported_sequence(path, current, probes, receipt, candidates, effects,
            native_in_frames=[row['source_start_frame'] for row in sequence['clips']])
        clip_indexes = [row['item_index'] for row in layout['clips']]
        elements = [elements[index] for index in clip_indexes]
        probes = [probes[index] for index in clip_indexes]
    if (any(len(node) != 1 or node[0].tag != 'Sm2TiVideoClip' for node in elements)
            or not len(elements) == len(probes) == len(candidates)
            == len(receipt['shots']) == len(receipt['timeline_items']) == len(sequence['clips'])):
        raise ValueError('native speed readback needs the complete single-layer clip sequence')
    requested = {row['cut']: row for row in curves}
    if not requested or len(requested) != len(curves) or any(cut < 1 or cut > len(probes) for cut in requested):
        raise ValueError('native speed readback has missing or duplicate requested cuts')
    by_id = {row['id']: row for row in media}
    if len(by_id) != len(media):
        raise ValueError('native speed readback has ambiguous media identities')
    decoded = codec_maps(workspace, [{'hex': node[0].findtext('MediaTimemapBA')} for node in elements])
    rows = []
    for cut, (element, probe, candidate, shot, original, baseline, value) in enumerate(zip(
            elements, probes, candidates, receipt['shots'], receipt['timeline_items'],
            sequence['clips'], decoded, strict=True), 1):
        node, item = element[0], probe['item']
        start, duration = int(node.findtext('Start')), int(node.findtext('Duration'))
        native_in = int((node.findtext('In') or '0').split('|')[0])
        source = by_id[candidate['media_pool_item_id']]
        if (item['start'] != start or item['duration'] != duration or item['end'] != start + duration
                or start != original['start'] or duration != original['duration']
                or start != candidate['record_start_frame'] or item['end'] != candidate['record_end_frame']
                or candidate['timeline_item_id'] != original['id']
                or baseline['id'] != sequence['live_to_exported_item_ids'][original['id']]
                or baseline['start'] != start or baseline['duration'] != duration
                or native_in != baseline['source_start_frame']
                or node.findtext('MediaFilePath') != shot['source_path']
                or baseline['source_path'] != shot['source_path'] or source['file_path'] != shot['source_path']
                or probe['media'].get('id') != source['id']
                or probe['source_start'] != candidate['source_start_frame']
                or (rows and rows[-1]['item']['end'] != start)):
            raise ValueError('native speed source, origin or record binding changed')
        curve = requested.get(cut)
        if curve:
            if (curve['timeline_item_id'] != original['id'] or curve['candidate_id'] != shot['candidate_id']
                    or curve['media_pool_item_id'] != source['id'] or curve['source_path'] != shot['source_path']
                    or curve['source_sha256'] != shot['source_sha256']
                    or curve['record_start_frame'] != start or curve['record_end_frame'] != item['end']
                    or Fraction(**curve['source_rate']) != _rate(source['fps'])
                    or Fraction(**curve['timeline_rate']) != _rate(receipt['timeline_fps'])
                    or curve['source_start_frame'] != candidate['source_start_frame']
                    or not curve['allowed_start_frame'] <= curve['source_start_frame']
                    < curve['source_end_frame'] <= curve['allowed_end_frame']):
                raise ValueError('native speed curve no longer belongs to its bound cut')
            spec = native_timemap_spec(curve, native_in, int(source['frames']))
            if (value['form'] != 'retimed' or value['keyframes'] != spec['keyframes']
                    or value['recordDurationSec'] != spec['recordDurationSec']
                    or value['sourceDurationSec'] != spec['sourceDurationSec']):
                raise ValueError('native speed map differs from the requested curve')
            expected_end = curve['source_end_frame']
            frames = speed_review_frames(curve)
        else:
            if not identity_map_matches(value, source):
                raise ValueError('unrequested native speed map changed')
            expected_end, frames = candidate['source_end_frame'], []
        # No global one-frame tolerance or duration-derived substitute for SDK.
        if probe['source_end'] != expected_end:
            raise ValueError('native speed SDK source ending differs from the bound range')
        rows.append({'cut': cut, 'item': item, 'item_index': clip_indexes[cut - 1],
            'media_pool_item_id': source['id'], 'source_frames': int(source['frames']), 'source_fps': source['fps'],
            'source_start_frame': probe['source_start'], 'source_end_frame': expected_end,
            'native_in_frame': native_in, 'retimed': curve is not None, 'frames': frames})
    if current['start_frame'] != rows[0]['item']['start'] or current['end_frame'] != rows[-1]['item']['end']:
        raise ValueError('native speed timeline ending changed')
    result = {'status': 'native_speed_structure_verified', 'entry': entry, 'clips': rows,
        'timeline_id': current['id'], 'timeline_fps': receipt['timeline_fps'],
        'curves': curves,
        'speed_map_count': len(curves), 'native_source_range_verified': True,
        'source_origin_pixel_verified': False, 'visual_speed_verified': False}
    if effects is not None:
        result.update(raw_timeline_items=raw_items, transition_count=layout['transition_count'],
            visual_effect_verified=False)
    return result


async def capture_retime_frames(call, current, verified, fps, output):
    """Export actual timeline frames; never use the normal-speed capture macro."""
    if verified['status'] != 'native_speed_structure_verified':
        raise ValueError('verify native speed structure before frame capture')
    if (verified['timeline_id'] != current['id'] or _rate(fps) != _rate(verified['timeline_fps'])
            or _rate((await call('timeline', 'get_setting', {'name': 'timelineFrameRate'}))['settings']) != _rate(fps)):
        raise ValueError('native speed capture timeline or frame rate binding changed')
    items = verified.get('raw_timeline_items', [row['item'] for row in verified['clips']])
    async def check_layout():
        if (await call('timeline', 'get_current') != current
                or (await call('timeline', 'get_items', {'track_type': 'video', 'index': 1}))['items'] != items):
            raise ValueError('native speed capture timeline or layout changed')
    await check_layout()
    rate = _rate(fps)
    tc_before = (await call('timeline_markers', 'get_current_timecode'))['timecode']
    if ';' in tc_before:
        raise ValueError('drop-frame speed capture needs a separate timecode binding')
    page = (await call('resolve_control', 'get_page'))['page']
    output.mkdir()
    frames = []
    try:
        if page != 'color':
            if not (await call('resolve_control', 'open_page', {'page': 'color'}))['success']:
                raise ValueError('Resolve did not open the Color page')
        for row in verified['clips']:
            if not row['retimed']:
                continue
            for sample in row['frames']:
                record = sample['record_frame']
                seconds, ff = divmod(record, round(rate))
                minutes, ss = divmod(seconds, 60)
                hh, mm = divmod(minutes, 60)
                tc = f'{hh:02}:{mm:02}:{ss:02}:{ff:02}'
                if not (await call('timeline_markers', 'set_current_timecode', {'timecode': tc}))['success']:
                    raise ValueError('native speed playhead seek failed')
                if ((await call('timeline_markers', 'get_current_timecode'))['timecode'] != tc
                        or await call('timeline', 'get_current') != current
                        or (await call('timeline_markers', 'get_current_video_item'))['id'] != row['item']['id']):
                    raise ValueError('native speed frame timeline, timecode or item changed')
                path = output / f'retime-{row["cut"]}-frame-{record}.png'
                if not (await call('project_settings', 'export_frame_as_still', {'path': str(path)}))['success']:
                    raise ValueError('native speed frame export failed')
                if not path.is_file() or path.stat().st_size == 0:
                    raise ValueError('Resolve did not create the native speed frame')
                frames.append({**sample, 'path': str(path), 'cut_index': row['cut'],
                    'timecode': tc, 'current_video_item_id': row['item']['id'],
                    'media_pool_item_id': row['media_pool_item_id'],
                    'source': 'resolve_native_retime', 'visual_speed_verified': False})
        await check_layout()
        return frames
    finally:
        if (await call('timeline', 'get_current'))['id'] == current['id']:
            if not (await call('timeline_markers', 'set_current_timecode', {'timecode': tc_before}))['success']:
                raise ValueError('native speed capture could not restore the playhead')
        if page != 'color':
            if not (await call('resolve_control', 'open_page', {'page': page}))['success']:
                raise ValueError('native speed capture could not restore the page')
