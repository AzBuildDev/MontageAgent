"""Joint native speed/effect bindings; never edit, import or grant approval."""
import asyncio
import copy
from pathlib import Path
import tempfile

from scripts.openmontage_effects import (
    _archive, _parse_sequence, _video_items, single_clip_frames, single_clip_window,
)
from scripts.openmontage_retime import speed_review_frames
from scripts.openmontage_retime_native import verify_retimed_sequence


async def fresh_speed_basis(call, receipt, current, candidates, media):
    if not receipt.get('retime_variant'):
        return None
    from scripts.openmontage_retime_job import read_video_probes, verify_variant_live
    probes, geometry = await read_video_probes(call)
    with tempfile.TemporaryDirectory(prefix='openmontage-effect-speed-basis-') as folder:
        verified = await verify_variant_live(call, Path(receipt['retime_variant']['workspace_root']),
            receipt, current, probes, media, Path(folder) / 'Readback.drp')
    if (geometry != receipt['retime_variant']['geometry']
            or [row['item'] for row in verified['clips']] != receipt['timeline_items']
            or [(row['media_pool_item_id'], row['source_start_frame'], row['source_end_frame'])
                for row in verified['clips']] != [(row['media_pool_item_id'], row['source_start_frame'],
                row['source_end_frame']) for row in candidates]):
        raise ValueError('effect speed basis differs from the current repaired picture')
    return verified


def verify_speed_effect_archive(workspace, path, current, probes, receipt, media, effects):
    variant = receipt['retime_variant']
    return verify_retimed_sequence(workspace, path, current, probes, variant['basis_receipt'],
        variant['basis_candidates'], variant['exported_sequence'], variant['curves'], media, effects=effects)


def native_origin_options(verified):
    return {'native_in_frames': [row['native_in_frame'] for row in verified['clips']]} if verified is not None else {}


def verify_exported_speed_maps(workspace, path, sequence, verified, receipt, media):
    """Decode cloned-ID DRT maps using source ranges from fresh live proof.

    These projected probes are offline bindings, not another SDK observation.
    The prepared export must implement every previously verified speed map
    before it can be imported, including unrequested identity maps.
    """
    variant = receipt['retime_variant']
    probes = [{'item': {**row['item'], 'id': clip['id']}, 'media': {'id': row['media_pool_item_id']},
        'source_start': row['source_start_frame'], 'source_end': row['source_end_frame']}
        for row, clip in zip(verified['clips'], sequence['clips'], strict=True)]
    result = verify_retimed_sequence(workspace, path, receipt['working_timeline'], probes,
        variant['basis_receipt'], variant['basis_candidates'], variant['exported_sequence'], variant['curves'], media)
    return {'status': 'offline_exported_speed_maps_verified', 'speed_map_count': result['speed_map_count'],
        'native_import_verified': False}


async def verify_speed_effect_parameters(workspace, before_path, before_entry, after_path, verified):
    """Remove only classified inserted transitions from an inspection copy.

    Preserve all old native audio, grades, inactive versions and sequence
    parameters. New transition parameters belong to the new full native
    baseline and must also match across its independent readbacks.
    """
    from scripts.openmontage_native_history import compare_recovered_parameters
    before = _parse_sequence(_archive(before_path)[before_entry])
    after = _parse_sequence(_archive(after_path)[verified['entry']])
    clips = {row['item_index'] for row in verified['clips']}
    wrapper = after.find('./VideoTrackVec/Element/Sm2TiTrack/Items')
    elements = _video_items(after)
    removed = []
    for index, element in enumerate(elements):
        if index in clips:
            continue
        if (len(element) != 1 or element[0].tag != 'Sm2TiTransition'
                or element[0].attrib['DbId'] != verified['raw_timeline_items'][index]['id']):
            raise ValueError('unbound native effect cannot be excluded from speed parameter comparison')
        removed.append(element)
        wrapper.remove(element)
    if len(removed) != verified['transition_count'] or not await asyncio.to_thread(
            compare_recovered_parameters, workspace, before, after):
        raise ValueError('speed effect import changed existing native grade or audio parameters')


def joint_review_candidates(verified, parent_candidates, curves, effects, media):
    from scripts.openmontage_retime_job import review_candidates
    candidates = review_candidates(verified, parent_candidates, curves)
    single_clip_frames(candidates, effects, {row['id']: row for row in media}, curves=curves)
    return candidates


def joint_speed_samples(curves, candidates, effects):
    return {curve['cut']: speed_review_frames(curve, single_clip_window=single_clip_window(
        curve['cut'], candidates[curve['cut'] - 1], effects)) for curve in curves}


def review_frame_counts(receipt):
    from scripts.openmontage_effects import dissolve_review_positions
    curves = receipt.get('retime_variant', {}).get('curves', [])
    effects = receipt.get('effects_variant', {}).get('effects', [])
    samples = joint_speed_samples(curves, receipt['retime_variant']['review_candidates'], effects) if curves and effects else {
        curve['cut']: speed_review_frames(curve) for curve in curves}
    return (sum(len(dissolve_review_positions(effect, curves)) for effect in effects),
        sum(len(rows) for rows in samples.values()))


def rebound_effect_speed(parent, native, candidates, child):
    variant = copy.deepcopy(parent)
    variant.update(parent_job_id=native['job_id'], operation_receipt_path=str(child / 'retime-job-operation.json'),
        native_execution_receipt_path=native['receipt_path'],
        native_readback_path=native['imported_readback_path'], native_readback_entry=native['speed_structure']['entry'],
        geometry=copy.deepcopy(native['review_geometry']), review_candidates=copy.deepcopy(candidates),
        grade_readback=[copy.deepcopy(row['item']) for row in native['grade_readback']],
        binding_method='native_effect_import_preserved_retime')
    return variant


def joint_speed_publication(parent, child, sha, variant, canonical, *, failure=None):
    return {'format': 'openmontage-retime-job-1',
        'status': 'failed_requires_inspection' if failure else 'retime_variant_pending_review' if canonical else 'started',
        'job_id': parent.name, 'retime_job_id': child.name, 'plan_sha256': sha,
        'receipt_path': str(child / 'retime-job-operation.json'),
        'native_execution_receipt_path': variant['native_execution_receipt_path'],
        'canonical_job_created': canonical, 'retime_variant': copy.deepcopy(variant),
        'visual_speed_verified': False, 'audio_review': 'audio_not_reviewed', 'final_film': False,
        **({'error': failure} if failure else {})}
