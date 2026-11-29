"""Bind an intentional reference-grade change without weakening speed checks."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import re
import struct
import subprocess

from scripts.openmontage_effects import _archive, _parse_sequence, _content
from scripts.openmontage_retime import speed_review_frames

STYLE_BINDING = 'native_timeline_duplicate_reference_style_retime'
CLIP_PATH = './VideoTrackVec/Element/Sm2TiTrack/Items/Element/Sm2TiVideoClip'


def style_sample_times(candidates, curves):
    by_cut = {row['cut']: row for row in curves}
    return [(index, frame['record_frame']) for index, candidate in enumerate(candidates, 1)
        for frame in (speed_review_frames(by_cut[index]) if index in by_cut else candidate['frames'])]


def rebound_style_retime(speed, old_items, new_items, parent_job, operation_path):
    """Keep the immutable authoring basis; bind this copy's current identities."""
    identities = {old['id']: new['id'] for old, new in zip(old_items, new_items, strict=True)}
    if (len(identities) != len(old_items) or len(set(identities.values())) != len(new_items)
            or set(identities) & set(identities.values())):
        raise ValueError('reference-style copy needs independent, unique native clip identities')
    result = deepcopy(speed)
    result.update(parent_job_id=parent_job, operation_receipt_path=str(operation_path),
        binding_method=STYLE_BINDING)
    for candidate in result['review_candidates']:
        candidate['timeline_item_id'] = identities[candidate['timeline_item_id']]
    for grade in result['grade_readback']:
        grade['id'] = identities[grade['id']]
    return result


def _selection_fields(workspace, value, versions, active):
    """Use Advanced's Qt codec; retain all fields except bound selection/time."""
    data = bytes.fromhex(value)
    prefix = struct.pack('>II', 1, 1)
    for name, selected in (('ActiveVersionType', 0),
                           ('ActiveVersionNum', [row.attrib['DbId'] for row in versions].index(active) + 1)):
        label = name.encode('utf-16-be')
        expected = prefix + struct.pack('>I', len(label)) + label + struct.pack('>I', 2) + b'\0' + struct.pack('>i', selected)
        if data == expected:
            return []
    if len(data) < 8 or struct.unpack('>II', data[:8])[1] <= 1:
        raise ValueError('unknown or inconsistent native grade-version selection fields')
    config = json.loads((workspace / '.claude/montage-mcp.json').read_text())['mcpServers']['davinci-resolve-advanced']
    process = subprocess.run([config['command'], str(Path(__file__).with_name('native_grade_body.mjs')), str(workspace)],
        input=json.dumps({'operation': 'style_version_fields', 'fields': [[value,
            [row.attrib['DbId'] for row in versions].index(active)]]}),
        capture_output=True, text=True, timeout=30)
    if process.returncode:
        raise ValueError('native grade-version fields failed exact decoding: ' + process.stderr.strip())
    result = json.loads(process.stdout)
    if len(result) != 1:
        raise ValueError('native grade-version fields comparison coverage changed')
    return result[0]


def _table(clip):
    wrappers = clip.findall('./pLmVerTable')
    if len(wrappers) != 1 or len(wrappers[0]) != 1 or wrappers[0][0].tag != 'ListMgt::LmVersionTable':
        raise ValueError('reference-style grade needs one exact native local-version table')
    table = wrappers[0][0]
    locals_ = table.find('Locals')
    if locals_ is None or any(len(row) != 1 or row[0].tag != 'ListMgt::LmVersion' for row in locals_):
        raise ValueError('native local grade-version structure changed')
    versions = [row[0] for row in locals_]
    if not versions or len({row.attrib['DbId'] for row in versions}) != len(versions):
        raise ValueError('native local grade versions are missing or duplicated')
    return table, locals_, versions


def native_gallery_body_matches(workspace, native_body, gallery_body):
    if native_body == gallery_body:
        return True
    if any(not re.fullmatch(r'(?:80|81)(?:[a-fA-F0-9]{2})+', body) for body in (native_body, gallery_body)):
        return False
    config = json.loads((workspace / '.claude/montage-mcp.json').read_text())['mcpServers']['davinci-resolve-advanced']
    process = subprocess.run([config['command'], str(Path(__file__).with_name('native_grade_body.mjs')), str(workspace)],
        input=json.dumps({'operation': 'compare_native_gallery', 'pairs': [[native_body, gallery_body]]}),
        capture_output=True, text=True, timeout=30)
    if process.returncode:
        raise ValueError('native reference/gallery grade comparison failed: ' + process.stderr.strip())
    result = json.loads(process.stdout)
    if result not in ([True], [False]):
        raise ValueError('native reference/gallery grade comparison coverage changed')
    return result[0]


def gallery_clip_body(path):
    root = _parse_sequence(path.read_bytes())
    clips = root.findall('pClipFullVer')
    if (root.tag != 'Gallery::GyStill' or len(clips) != 1 or len(clips[0]) != 1
            or clips[0][0].tag != 'ListMgt::LmVersion' or clips[0][0].findtext('VerType') != '0'):
        raise ValueError('gallery readback needs its exact clip-local grade, not its track grade')
    bodies = clips[0][0].findall('Body')
    if len(bodies) != 1 or not bodies[0].text or len(bodies[0]) or bodies[0].attrib:
        raise ValueError('gallery clip-local grade Body is missing or ambiguous')
    return bodies[0].text


def verify_style_grade_transition(workspace, before, after, applied):
    """Only planned added local versions may differ; preserve all older bodies.

    Each new native Body is bound to an independently exported final gallery
    DRX. All other native grade/effect/Radiometry records stay under the existing
    lossless comparison, including non-target clips and inactive versions.
    """
    from scripts.openmontage_native_history import compare_recovered_parameters
    old, new = deepcopy(before), deepcopy(after)
    old_clips, new_clips = old.findall(CLIP_PATH), new.findall(CLIP_PATH)
    if ([clip.attrib['DbId'] for clip in old_clips] != [clip.attrib['DbId'] for clip in new_clips]
            or not old_clips):
        raise ValueError('native style transition changed its copied clip identities or order')
    seen = set()
    for row in applied:
        cut = row['cut_index']
        if cut in seen or not 1 <= cut <= len(old_clips) or row['status'] != 'readback_verified':
            raise ValueError('native reference-grade changes need unique completed cut bindings')
        seen.add(cut)
        old_clip, new_clip = old_clips[cut - 1], new_clips[cut - 1]
        if new_clip.attrib['DbId'] != row['timeline_item_id']:
            raise ValueError('native reference-grade change belongs to another clip')
        old_table, _, old_versions = _table(old_clip)
        new_table, new_locals, new_versions = _table(new_clip)
        active = new_versions[-1]
        if (len(new_versions) != len(old_versions) + 1
                or active.findtext('Name') != row['grade_version']
                or active.findtext('VerType') != '0' or new_table.findtext('VerType') != '0'
                or active.attrib['DbId'] in {version.attrib['DbId'] for version in old_versions}
                or new_table.findtext('pActive') != active.attrib['DbId'] or not active.findtext('Body')):
            raise ValueError('native reference-grade addition or active version changed')
        old_active, = [version for version in old_versions if version.attrib['DbId'] == old_table.findtext('pActive')]
        metadata = lambda version: [_content(child) for child in version
            if child.tag not in {'Name', 'Body', 'HasCorrection', 'DbSavedTime'}]
        if (metadata(active) != metadata(old_active) or active.findtext('HasCorrection') != 'true'
                or len(active.findall('Body')) != 1 or len(active.findall('Name')) != 1
                or len(active.findall('HasCorrection')) != 1
                or any(len(active.find(key)) or active.find(key).attrib for key in ('Name', 'Body', 'HasCorrection'))):
            raise ValueError('new native reference-grade version metadata changed')
        residuals = [_selection_fields(workspace, table.findtext('FieldsBlob'), versions, table.findtext('pActive'))
            for table, versions in ((old_table, old_versions), (new_table, new_versions))]
        if residuals[0] != residuals[1]:
            raise ValueError('native grade-version non-selection fields changed')
        drx = Path(row['readback_drx'])
        if drx.is_symlink() or not drx.is_file():
            raise ValueError('final reference-grade gallery readback is unavailable')
        if not native_gallery_body_matches(workspace, active.findtext('Body'), gallery_clip_body(drx)):
            raise ValueError(f'cut {cut} native reference-grade Body differs from its final gallery readback')
        # Restore only the validated intentional addition/selection in a copy.
        # The full old table, all opaque old versions and all FX must still match.
        new_locals.remove(new_locals[-1])
        old_active_index = [version.attrib['DbId'] for version in old_versions].index(old_table.findtext('pActive'))
        new_table.find('pActive').text = new_versions[old_active_index].attrib['DbId']
        new_table.find('FieldsBlob').text = old_table.findtext('FieldsBlob')
    if not seen or not compare_recovered_parameters(workspace, old, new):
        raise ValueError('reference styling changed preserved native grades, effects or Radiometry')
    return {'status': 'native_reference_grade_transition_verified', 'cuts': sorted(seen),
        'older_grade_versions_preserved': True, 'other_native_parameters_preserved': True,
        'visual_style_verified': False}


async def bind_styled_retime(call, workspace, receipt, current, candidates, geometry, before_path, before_entry, output, applied):
    """Publish a new native baseline only after maps and exact grade change pass."""
    from scripts.openmontage_retime_job import read_video_probes, review_candidates
    from scripts.openmontage_retime_native import verify_retimed_sequence
    from scripts.openmontage_style import read_grades, read_pipeline
    variant = receipt['retime_variant']
    media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
    probes, fresh_geometry = await read_video_probes(call)
    if fresh_geometry != geometry or await read_pipeline(call) != variant['pipeline']:
        raise ValueError('reference styling changed native speed geometry or color pipeline')
    if output.exists() or not (await call('project_manager', 'export_project', {
            'name': receipt['project']['name'], 'path': str(output), 'with_stills_and_luts': True}))['success']:
        raise ValueError('styled native speed baseline export failed or already exists')
    verified = await asyncio.to_thread(verify_retimed_sequence, workspace, output, current, probes,
        variant['basis_receipt'], variant['basis_candidates'], variant['exported_sequence'], variant['curves'], media)
    if review_candidates(verified, variant['basis_candidates'], variant['curves']) != candidates:
        raise ValueError('reference styling changed native speed review candidates')
    before = _parse_sequence(_archive(before_path)[before_entry])
    after = _parse_sequence(_archive(output)[verified['entry']])
    proof = await asyncio.to_thread(verify_style_grade_transition, workspace, before, after, applied)
    grades = [row['item'] for row in await read_grades(call, candidates)]
    updated = deepcopy(variant)
    updated.update(native_readback_path=str(output), native_readback_entry=verified['entry'],
        grade_readback=grades, reference_style_baseline={**proof,
            'before_path': str(before_path), 'before_entry': before_entry,
            'after_path': str(output), 'after_entry': verified['entry']})
    return updated
