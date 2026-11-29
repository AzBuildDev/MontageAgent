"""Independent native LUT and pixel checks for a DJI technical timeline."""
from __future__ import annotations

import hashlib
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory

from scripts.source_color_registry import _read_regular, verified_dji_lut


def verify_grade(recipe, template, actual, native_path):
    from scripts.openmontage_style import native_grade_content

    expected = native_grade_content(template)
    observed = native_grade_content(actual)
    # Resolve's native LUT corrector stores the path and the slot metadata as
    # separate fields. Compare the entire corrector and the remaining grade.
    if (len(expected) != 1 or expected != observed or expected[0]['enabled'] is not True
            or expected[0]['keyframed'] is not False or actual.get('connections') != template.get('connections')):
        raise ValueError('native DJI grade differs from the verified single-node LUT template')
    native_sha = hashlib.sha256(_read_regular(Path(native_path), 128 * 1024)).hexdigest()
    verified_dji_lut(recipe)
    return {'native_readback_verified': True, 'source_conversion_applied': True,
            'template_sha256': recipe['sha256'], 'native_export_sha256': native_sha,
            'native_comparison': 'strict_dji_lut', 'lut_sha256': recipe['lut_sha256']}


def _png(path):
    content = _read_regular(path, 128 * 1024 * 1024)
    if content[:16] != b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR' or len(content) < 33:
        raise ValueError('DJI pixel check requires native PNG stills')
    width, height = struct.unpack('>II', content[16:24])
    if not (0 < width <= 8192 and 0 < height <= 8192):
        raise ValueError('DJI pixel check still dimensions are unsupported')
    return content, (width, height)


def _pixels(content, lut_directory, *, converted=False):
    filters = ['format=rgb48le']
    if converted:
        filters.append('lut3d=file=transform.cube:interp=tetrahedral')
    filters.extend(('scale=256:144:flags=area', 'format=rgb24'))
    result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-f', 'png_pipe', '-i', 'pipe:0',
                             '-filter_threads', '2', '-vf', ','.join(filters), '-frames:v', '1',
                             '-f', 'rawvideo', 'pipe:1'],
                            cwd=lut_directory, input=content, capture_output=True, timeout=30, check=True)
    if len(result.stdout) != 256 * 144 * 3:
        raise ValueError('DJI pixel check could not decode the bound PNG')
    return result.stdout


def _error(actual, expected):
    channels = tuple(sum(abs(a - b) for a, b in zip(actual[i::3], expected[i::3], strict=True)) / (len(actual) // 3)
                     for i in range(3))
    return max(channels)


def verify_pixels(recipe, before_path, after_path):
    before, dimensions = _png(Path(before_path))
    after, actual_dimensions = _png(Path(after_path))
    if dimensions != actual_dimensions:
        raise ValueError('DJI pixel check still dimensions changed')
    lut = verified_dji_lut(recipe)
    with TemporaryDirectory(prefix='montage-dji-pixel-check-') as folder:
        (Path(folder) / 'transform.cube').write_bytes(lut)
        correct = _pixels(before, folder, converted=True)
        bypass = _pixels(before, folder)
        actual = _pixels(after, folder)
    error = _error(actual, correct)
    bypass_error = _error(actual, bypass)
    if error > 2 or bypass_error < 4 or bypass_error < 2 * error:
        raise ValueError('DJI native output pixels do not independently establish the approved transform')
    return {'before_sha256': hashlib.sha256(before).hexdigest(), 'after_sha256': hashlib.sha256(after).hexdigest(),
            'lut_sha256': recipe['lut_sha256'], 'worst_rgb_channel_mae': round(error, 4),
            'bypass_worst_rgb_channel_mae': round(bypass_error, 4)}


def verify_sdr_delivery_pixels(output, job, items, picture):
    """Match the encoded deliverable to one approved Resolve frame per cut."""
    candidates = picture.get('candidates')
    if (not isinstance(candidates, list) or not 1 <= len(items) <= 256
            or [row.get('timeline_item_id') for row in candidates] != [item['id'] for item in items]):
        raise ValueError('SDR output pixel check requires the approved working timeline cuts')
    samples = []
    for candidate, item in zip(candidates, items, strict=True):
        frames = candidate.get('frames')
        if (not isinstance(frames, list) or not frames or any(
                type(frame.get('record_frame')) is not int
                or not item['start'] <= frame['record_frame'] < item['end'] for frame in frames)):
            raise ValueError('SDR output pixel sample falls outside its exact approved cut')
        frame = min(frames, key=lambda row: abs(2 * row['record_frame'] - item['start'] - item['end'] + 1))
        path = Path(frame['absolute_path'])
        if not path.is_relative_to(job) or path.resolve(strict=True) != path:
            raise ValueError('SDR output reference frame is outside the reviewed job')
        samples.append((item['id'], frame['record_frame'], path))
    offsets = [record_frame - items[0]['start'] for _, record_frame, _ in samples]
    if offsets != sorted(set(offsets)):
        raise ValueError('SDR output pixel check requires ordered unique frame offsets')
    select = '+'.join(f'eq(n\\,{offset})' for offset in offsets)
    decoded = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-filter_threads', '2',
                              '-i', str(output), '-map', '0:v:0', '-vf',
                              f'select={select},scale=256:144:in_color_matrix=bt709:flags=area',
                              '-fps_mode', 'passthrough', '-frames:v', str(len(samples)), '-pix_fmt', 'rgb24',
                              '-f', 'rawvideo', 'pipe:1'], capture_output=True, timeout=300, check=True).stdout
    frame_bytes = 256 * 144 * 3
    if len(decoded) != frame_bytes * len(samples):
        raise ValueError('SDR output is missing approved comparison frames')
    proof = []
    for index, (item_id, frame, path) in enumerate(samples):
        reference, _ = _png(path)
        expected = _pixels(reference, None)
        actual = decoded[index * frame_bytes:(index + 1) * frame_bytes]
        error = _error(actual, expected)
        if error > 6:
            raise ValueError(f'SDR output frame {frame} differs from the approved Resolve color')
        proof.append({'timeline_item_id': item_id, 'record_frame': frame,
                      'reference_sha256': hashlib.sha256(reference).hexdigest(),
                      'decoded_sha256': hashlib.sha256(actual).hexdigest(),
                      'worst_rgb_channel_mae': round(error, 4)})
    return {'format': 'montage-sdr-output-pixels-1', 'samples': proof}


def verify_task_sdr_delivery_pixels(state, receipt, video):
    """Compare the exact saved Resolve review to the encoded SDR output."""
    from scripts.resolve_production_backend import MAX_EVENT
    from scripts.resolve_task_backend import _read

    if any(video.get(key) not in (None, 'unknown', 'bt709')
           for key in ('color_space', 'color_primaries', 'color_transfer')):
        raise ValueError('SDR delivery declares a conflicting color signal')
    pointer = _read(state.job / 'picture-check-current.json', MAX_EVENT)
    picture_path = Path(pointer['receipt_path'])
    if (pointer['plan_sha256'] != state.digest or picture_path.parent != state.job
            or picture_path.resolve(strict=True) != picture_path):
        raise ValueError('SDR output pixel check requires the retained approved picture review')
    picture = _read(picture_path, MAX_EVENT)
    if (picture.get('timeline_id') != state.timeline_id or picture.get('status') != 'repaired_frames_verified'):
        raise ValueError('SDR output pixel review does not match this timeline')
    return verify_sdr_delivery_pixels(state.output, state.job, receipt['timeline_items'], picture)


def pixel_proof_matches(proof, *, recipe, index, frame, before, after, hashes):
    """Reload a proof only with its exact Resolve-owned before and after files."""
    if not isinstance(proof, dict):
        return False
    error = proof.get('worst_rgb_channel_mae')
    bypass = proof.get('bypass_worst_rgb_channel_mae')
    return (type(error) in (int, float) and type(bypass) in (int, float) and 0 <= error <= 2
            and 4 <= bypass <= 255 and bypass >= 2 * error
            and before in hashes and after in hashes
            and proof == {'cut_index': index, 'record_frame': frame, 'before_path': before, 'after_path': after,
                          'before_sha256': hashes[before], 'after_sha256': hashes[after],
                          'lut_sha256': recipe['lut_sha256'], 'worst_rgb_channel_mae': error,
                          'bypass_worst_rgb_channel_mae': bypass})


def require_technical_pixel_proofs(operation, cuts, frames, originals, hashes):
    dji_cuts = [cut for cut in cuts if 'lut_sha256' in cut['recipe']]
    proofs = operation.get('technical_pixel_verification', [])
    if type(proofs) is not list or len(proofs) != len(dji_cuts):
        raise ValueError('technical color publication requires one DJI pixel proof per converted cut')
    for cut, proof in zip(dji_cuts, proofs, strict=True):
        index = cut['cut_index']
        samples = [row for row in frames if row['cut_index'] == index]
        if len(samples) != 3 or not pixel_proof_matches(proof, recipe=cut['recipe'], index=index,
                frame=samples[1]['record_frame'], before=originals[index - 1], after=samples[1]['path'], hashes=hashes):
            raise ValueError('technical color pixel proof differs from the exact native cut and stills')
