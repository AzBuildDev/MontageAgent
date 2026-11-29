"""Sample-bound centered inset scaling through the existing Fusion author.

This is a separate recipe, not a relaxation of the static inset contract.
Three measured frames establish three samples, not arbitrary continuous motion.
"""
from __future__ import annotations

import copy
import math
from pathlib import Path

from PIL import Image

from scripts.openmontage_reference_layout import (
    LAYOUT_READY, SOURCE_KEYS, fusion_spec, graph_connections, input_matches,
    prepare_layouts, project_layout, validate_compiled,
)
from scripts.candidate_geometry_plan import write_json
from scripts.reference_canvas_layout import detect_frame_canvas_layout, measure_frame_canvas_layout

ANIMATION_POLICY = 'sampled_centered_inset_scale_fusion_v1'
MIXED_LAYOUT_POLICY = 'measured_static_and_sampled_scale_fusion_v1'
ANIMATED_INPUTS = (('MontageInset', 'Size'), ('MontageWindow', 'Width'), ('MontageWindow', 'Height'))


def measured_scaling_samples(shot: dict) -> list[dict] | None:
    """Return concrete measured samples only for a stable centered rectangle."""
    frames = shot['frames']
    if len(frames) != 3 or [row['index'] for row in frames] != [1, 2, 3]:
        raise ValueError('animation needs three ordered reference samples')
    times = [row['time_seconds'] for row in frames]
    start, end = shot['in_seconds'], shot['out_seconds']
    if (any(isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t)
            for t in [start, end, *times]) or not start <= times[0] < times[1] < times[2] < end):
        raise ValueError('animation sample times must be ordered inside the reference shot')
    measured = [measure_frame_canvas_layout(row['absolute_path']) for row in frames]
    if any(row is None or row['layout'] == 'full_frame' for row in measured):
        return None
    first = measured[0]
    def dimensions(row):
        left, top, right, bottom = row['bounds']
        return right - left, bottom - top, [(left + right) / 2, (top + bottom) / 2]
    width, height, center = dimensions(first)
    for row in measured:
        w, h, c = dimensions(row)
        if (row['canvas'] != first['canvas'] or row['layout'] != first['layout']
                or any(abs(a - b) > 2 for a, b in zip(c, center))
                or abs(h - height * w / width) > 2
                or any(abs(a - b) > 3 for a, b in zip(row['matte_rgb'], first['matte_rgb']))):
            return None
    if max(dimensions(row)[0] for row in measured) - min(dimensions(row)[0] for row in measured) <= 4:
        return None  # Static frames retain the existing static path.
    return [{'reference_path': frame['absolute_path'], 'reference_time_seconds': time,
        'shot_fraction': (time - start) / (end - start), 'measured': row}
        for frame, time, row in zip(frames, times, measured)]


def animation_spec(samples: list[dict], output_size: tuple[int, int], source_size: tuple[int, int],
                   native_sample_times: list[float], *, frame_range: dict,
                   modifier_anchor_time: float | None = None) -> dict:
    """Native times must be read/bound by the caller, not guessed from timecode."""
    if (len(samples) != 3 or len(native_sample_times) != 3
            or any(isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) for t in native_sample_times)
            or not native_sample_times[0] < native_sample_times[1] < native_sample_times[2]):
        raise ValueError('animation needs three distinct native comp times')
    # Resolve stores fractional Fusion key positions to four decimal places.
    # Bind that observed native grid before writing, rather than allowing a
    # readback tolerance. Scalar values separately use recoverable decimals.
    native_sample_times = [round(time, 4) for time in native_sample_times]
    # A common scale curve preserves the first measured aspect exactly. Up to
    # two pixels of boundary rounding is tolerated during measurement, not
    # translated into independently deforming width and height animations.
    first = project_layout(samples[0]['measured'], output_size)
    specs = []
    first_width = samples[0]['measured']['bounds'][2] - samples[0]['measured']['bounds'][0]
    for row in samples:
        scale = (row['measured']['bounds'][2] - row['measured']['bounds'][0]) / first_width
        projected = copy.deepcopy(first)
        projected.update(width=first['width'] * scale, height=first['height'] * scale)
        w, h = output_size
        cx, cy = first['center'][0] * w, (1 - first['center'][1]) * h
        projected['bounds'] = [cx - projected['width'] * w / 2, cy - projected['height'] * h / 2,
                               cx + projected['width'] * w / 2, cy + projected['height'] * h / 2]
        specs.append(fusion_spec(samples[0]['measured'], projected, source_size))
    result = copy.deepcopy(specs[0])
    # Pixel rounding cannot move the nominally fixed center between samples.
    nodes = [{row['name']: row for row in spec['nodes']} for spec in specs]
    for sample in nodes:
        for name in ('MontageInset', 'MontageWindow'):
            sample[name]['inputs']['Center'] = copy.deepcopy(nodes[0][name]['inputs']['Center'])
    start, end = frame_range['start'], frame_range['end']
    if (any(isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t)
            for t in (start, end)) or not start < native_sample_times[0] < native_sample_times[-1] < end):
        raise ValueError('animation samples need explicit native endpoint holds')
    anchor = start if modifier_anchor_time is None else modifier_anchor_time
    if isinstance(anchor, bool) or not isinstance(anchor, (int, float)) or not math.isfinite(anchor):
        raise ValueError('native modifier creation time must be finite')
    anchor = round(anchor, 4)
    result['keyframes'] = []
    for name, control in ANIMATED_INPUTS:
        curve = [{'time': time, 'value': sample[name]['inputs'][control]}
                 for sample, time in zip(nodes, native_sample_times)]
        curve = [{'time': start, 'value': curve[0]['value']}, *curve, {'time': end, 'value': curve[-1]['value']}]
        # Resolve AddModifier seeds a key at the comp's current time. Declare
        # that creation anchor explicitly instead of tolerating an unknown key
        # or deleting animation after mutation. It follows the same held /
        # piecewise-linear scale curve and does not create a fourth observation.
        if anchor not in [key['time'] for key in curve]:
            value = curve[0]['value'] if anchor < start else curve[-1]['value']
            if start < anchor < end:
                a, b = next((a, b) for a, b in zip(curve, curve[1:]) if a['time'] < anchor < b['time'])
                value = a['value'] + (b['value'] - a['value']) * (anchor - a['time']) / (b['time'] - a['time'])
            curve.append({'time': anchor, 'value': value})
            curve.sort(key=lambda key: key['time'])
        result['keyframes'].extend({'tool': name, 'input': control,
            'time': round(key['time'], 4), 'value': float(format(key['value'], '.12g'))}
            for key in curve)
    return result


def bind_sample_times(samples: list[dict], frame_range: dict, duration_frames: int) -> list[float]:
    """Bind fractions to the inclusive native render range, including trimmed clips."""
    start, end = frame_range['start'], frame_range['end']
    if (any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
            or int(v) != v for v in (start, end, duration_frames))
            or duration_frames < 3 or end - start + 1 != duration_frames):
        raise ValueError('native animation range must match the exact replacement duration')
    fractions = [row['shot_fraction'] for row in samples]
    if (len(fractions) != 3 or any(isinstance(v, bool) or not isinstance(v, (int, float))
            or not math.isfinite(v) for v in fractions)
            or not 0 <= fractions[0] < fractions[1] < fractions[2] < 1):
        raise ValueError('animation samples must be ordered fractions of the reference shot')
    return [start + (end - start) * fraction for fraction in fractions]


async def prepare_reference_layouts(advanced, workspace: Path, mechanical: dict,
                                   frames: list[dict], output: Path) -> dict:
    """Opt-in static plus sampled-scaling preparation; native timing stays pending."""
    result = await prepare_layouts(advanced, workspace, mechanical, frames, output)
    result['policy'] = MIXED_LAYOUT_POLICY
    remaining = []
    for skipped in result['skipped']:
        index = skipped['cut_index']
        shot = mechanical['detected_shots'][index - 1]
        samples = measured_scaling_samples(shot)
        if samples is None:
            remaining.append(skipped)
            continue
        targets = [frame for frame in frames if frame['cut_index'] == index]
        if len(targets) != 3:
            raise ValueError('animated layout needs all three current picture frames')
        for frame in targets:
            path = Path(frame['path'])
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(workspace):
                raise ValueError('animated target frame is unavailable or outside the workspace')
        if any(detect_frame_canvas_layout(frame['path']) != 'full_frame' for frame in targets):
            remaining.append({'cut_index': index, 'reason': 'target already has a matte or unknown outer canvas'})
            continue
        with Image.open(targets[1]['path']) as picture:
            size = picture.size
        fractions = [sample['shot_fraction'] for sample in samples]
        spec = animation_spec(samples, size, size, fractions, frame_range={'start': 0, 'end': 1})
        compiled = (await advanced('to_api_calls', {'spec': spec}, tool='fusion'))['apiCalls']
        validate_animation_compiled(spec, compiled)
        folder = output / f'animation-cut-{index}'
        folder.mkdir()
        write_json(folder / 'spec.json', spec)
        write_json(folder / 'api-calls.json', compiled)
        result['layouts'].append({'cut_index': index, 'reference_shot_id': shot['id'],
            'reference_frames': [frame['absolute_path'] for frame in shot['frames']],
            'animation_policy': ANIMATION_POLICY, 'reference_shot': copy.deepcopy(shot),
            'samples': samples, 'output_size': list(size),
            'spec_path': str(folder / 'spec.json'), 'api_calls_path': str(folder / 'api-calls.json'),
            'native_validation': 'pending', 'layout_applied': False,
            'timing_binding': 'reference_fractions_pending_native_render_range'})
    result['layouts'].sort(key=lambda row: row['cut_index'])
    result['skipped'] = remaining
    result['status'] = LAYOUT_READY if result['layouts'] else 'not_required'
    result['limitations'] = [
        'Only static insets and measured fixed-center same-aspect scale samples are supported.',
        'Three samples do not reconstruct arbitrary motion or the reference easing curve.',
        'Native times, source dimensions and modifiers are bound during independent variant execution.',
        'Source subjects can be cropped; new frames and temporal playback still need review.']
    return result


def validate_animation_compiled(spec: dict, calls: list[dict]) -> None:
    """Accept only three curves with samples, endpoint holds and a creation anchor."""
    declared = spec.get('keyframes', [])
    if (len(declared) not in (15, 18) or {(row['tool'], row['input']) for row in declared} != set(ANIMATED_INPUTS)):
        raise ValueError('animation must bind exactly three supported scalar curves')
    curves = {}
    for row in declared:
        curves.setdefault((row['tool'], row['input']), []).append(row)
        if (isinstance(row['time'], bool) or not isinstance(row['time'], (int, float)) or not math.isfinite(row['time'])
                or isinstance(row['value'], bool) or not isinstance(row['value'], (int, float))
                or not math.isfinite(row['value']) or row['value'] <= 0):
            raise ValueError('animation key times and positive scale values must be finite')
    for curve in curves.values():
        if len(curve) != len(declared) // 3 or any(a['time'] >= b['time'] for a, b in zip(curve, curve[1:])):
            raise ValueError('animation curve needs ordered samples and explicit holds')
    if len({tuple(row['time'] for row in curve) for curve in curves.values()}) != 1:
        raise ValueError('animation curves must share sample times')
    keys = [row for row in calls if row['action'] == 'add_keyframe']
    expected = [{'action': 'add_keyframe', 'params': {'tool_name': row['tool'], 'input_name': row['input'],
        'time': row['time'], 'value': row['value']}} for row in declared]
    if keys != expected or calls[-len(keys) - 1:-1] != expected:
        raise ValueError('Fusion author changed, moved or omitted animation keys')
    validate_compiled(spec, [row for row in calls if row['action'] != 'add_keyframe'])


async def verify_animated_layouts(call, rows: list[dict]) -> None:
    """Read native graph, source, keys and interpolated scale, never approve pixels."""
    for row in rows:
        if row.get('animation_policy') != ANIMATION_POLICY:
            raise ValueError('unknown animated layout recipe')
        spec = row['spec']
        validate_animation_compiled(spec, row['compiled_calls'])
        locator = {'track_type': 'video', 'track_index': 1, 'item_index': row['cut_index'] - 1}
        if (await call('timeline_item', 'get_unique_id', locator))['id'] != row['timeline_item_id']:
            raise ValueError('animated layout item changed')
        if (await call('timeline_item_fusion', 'get_comp_count', locator))['count'] != 1:
            raise ValueError('animated layout composition count changed')
        scope = {'timeline_item': locator, 'comp_index': 1}
        graph = await call('fusion_comp', 'probe_fusion_comp', {**scope, 'include_io': True})
        nodes = {node['name']: node for node in graph['tools']}
        modifiers = row['modifier_bindings']
        if (set(modifiers) != {f'{tool}.{control}' for tool, control in ANIMATED_INPUTS}
                or len(set(modifiers.values())) != 3):
            raise ValueError('animated layout needs three independently bound scalar modifiers')
        expected_nodes = {n['name']: n['type'] for n in spec['nodes']}
        if (len(nodes) != len(graph['tools']) or graph['tool_count'] != len(nodes)
                or any(nodes.get(name, {}).get('type') != kind for name, kind in expected_nodes.items())
                or any(name not in modifiers.values() or node['type'] != 'BezierSpline'
                       for name, node in nodes.items() if name not in expected_nodes)):
            raise ValueError('animated layout native graph changed')
        for name in modifiers.values():
            modifier = await call('fusion_comp', 'probe_fusion_tool', {**scope, 'tool_name': name})
            if (modifier.get('found') is not True or modifier['tool']['name'] != name
                    or modifier['tool']['type'] != 'BezierSpline'):
                raise ValueError('animated layout scalar modifier changed')
        frame_range = await call('fusion_comp', 'get_frame_range', scope)
        if (frame_range != row['native_frame_range']
                or measured_scaling_samples(row['reference_shot']) != row['samples']
                or animation_spec(row['samples'], tuple(row['output_size']), tuple(row['source_dimensions']),
                    bind_sample_times(row['samples'], frame_range, row['duration_frames']), frame_range=frame_range,
                    modifier_anchor_time=row['modifier_anchor_time']) != spec):
            raise ValueError('animated layout reference samples or native timing changed')
        attrs = nodes['MediaIn1']['attrs']
        if ([attrs['TOOLI_Clip_Width'], attrs['TOOLI_Clip_Height']] != row['source_dimensions']
                or attrs['TOOLI_Clip_Aspect'] != 1 or {key: attrs[key] for key in SOURCE_KEYS} != row['source_binding']):
            raise ValueError('animated layout source or trim changed')
        curves = {}
        for key in spec['keyframes']:
            curves.setdefault((key['tool'], key['input']), []).append({'time': key['time'], 'value': key['value']})
        for node in spec['nodes']:
            native = nodes[node['name']]
            if native['attrs'].get('TOOLB_PassThrough') is not False:
                raise ValueError('animated layout node bypassed')
            actual = {port['id']: port['connected_to'] for port in native['inputs'] if port['connected_to']}
            expected_wiring = {name: port.split('.')[0] for name, port in graph_connections(node).items()}
            expected_wiring.update({control: modifiers[f'{tool}.{control}']
                for tool, control in ANIMATED_INPUTS if tool == node['name']})
            if actual != expected_wiring:
                raise ValueError('animated layout wiring changed')
            for name, expected in node.get('inputs', {}).items():
                params = {**scope, 'tool_name': node['name'], 'input_name': name}
                keys = (await call('fusion_comp', 'get_keyframes', params))['keyframes']
                curve = curves.get((node['name'], name))
                if curve:
                    if keys != curve:
                        raise ValueError('animated layout key times or values changed')
                elif keys or not input_matches((await call('fusion_comp', 'get_input', params))['value'], expected):
                    raise ValueError('animated layout static input changed')
        times = next(iter(curves.values()))
        # All scalar curves represent the same uniform scale. Intermediate
        # readback rejects a static last-write-wins result and independent drift.
        for left, right in zip(times, times[1:]):
            time = (left['time'] + right['time']) / 2
            ratios = []
            for (tool, control), curve in curves.items():
                value = (await call('fusion_comp', 'get_input', {**scope, 'tool_name': tool, 'input_name': control, 'time': time}))['value']
                a = next(k['value'] for k in curve if k['time'] == left['time'])
                b = next(k['value'] for k in curve if k['time'] == right['time'])
                if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
                    raise ValueError('animated layout intermediate value unreadable')
                if a == b:
                    if not input_matches(value, a):
                        raise ValueError('constant scale segment moved')
                else:
                    ratio = (value - a) / (b - a)
                    if not 0 < ratio < 1:
                        raise ValueError('animated layout interpolation is static or overshoots')
                    ratios.append(ratio)
            if ratios and max(ratios) - min(ratios) > 1e-5:
                raise ValueError('animated layout scale and mask interpolation disagree')
        for (tool, control), curve in curves.items():
            for time, expected in ((frame_range['start'], curve[0]['value']), (frame_range['end'], curve[-1]['value'])):
                value = (await call('fusion_comp', 'get_input', {**scope, 'tool_name': tool,
                    'input_name': control, 'time': time}))['value']
                if not input_matches(value, expected):
                    raise ValueError('animated layout extrapolates beyond the measured endpoints')


async def apply_animated_layouts(call, advanced, layouts: list[dict], candidates: list[dict], record,
                                output: Path) -> list[dict]:
    """Execute only the closed sampled recipe on a separately created timeline."""
    applied = []
    for layout in layouts:
        if (layout.get('animation_policy') != ANIMATION_POLICY
                or measured_scaling_samples(layout['reference_shot']) != layout['samples']):
            raise ValueError('prepare a fresh measured animation recipe')
        index = layout['cut_index']
        candidate = candidates[index - 1]
        locator = {'track_type': 'video', 'track_index': 1, 'item_index': index - 1}
        item_id = candidate['timeline_item_id']
        if (await call('timeline_item', 'get_unique_id', locator))['id'] != item_id:
            raise ValueError('animated inset target identity changed')
        if (await call('timeline_item_fusion', 'get_comp_count', locator))['count'] != 0:
            raise ValueError('existing Fusion composition is never overwritten')
        row = {'cut_index': index, 'timeline_item_id': item_id, 'status': 'started',
            'animation_policy': ANIMATION_POLICY, 'samples': copy.deepcopy(layout['samples']),
            'reference_shot': copy.deepcopy(layout['reference_shot']), 'output_size': layout['output_size'],
            'duration_frames': candidate['record_end_frame'] - candidate['record_start_frame']}
        applied.append(row)
        record(applied)
        if not (await call('timeline_item_fusion', 'add_comp', locator))['success']:
            raise ValueError('could not create animated inset composition')
        scope = {'timeline_item': locator, 'comp_index': 1}
        initial = await call('fusion_comp', 'probe_fusion_comp', {**scope, 'include_io': True})
        if initial['tool_count'] != 2 or {(t['name'], t['type']) for t in initial['tools']} != {
                ('MediaIn1', 'MediaIn'), ('MediaOut1', 'MediaOut')}:
            raise ValueError('new animation composition is not native MediaIn/MediaOut')
        attrs = next(t['attrs'] for t in initial['tools'] if t['name'] == 'MediaIn1')
        if attrs['TOOLI_Clip_Aspect'] != 1:
            raise ValueError('non-square source pixels need separate layout calibration')
        frame_range = await call('fusion_comp', 'get_frame_range', scope)
        dimensions = [attrs['TOOLI_Clip_Width'], attrs['TOOLI_Clip_Height']]
        times = bind_sample_times(row['samples'], frame_range, row['duration_frames'])
        anchor = initial['attrs']['COMPN_CurrentTime']
        spec = animation_spec(row['samples'], tuple(row['output_size']), tuple(dimensions), times,
            frame_range=frame_range, modifier_anchor_time=anchor)
        calls = (await advanced('to_api_calls', {'spec': spec}, tool='fusion'))['apiCalls']
        validate_animation_compiled(spec, calls)
        row.update(spec=spec, source_dimensions=dimensions, native_frame_range=frame_range, modifier_anchor_time=anchor,
            compiled_calls=calls, source_binding={key: attrs[key] for key in SOURCE_KEYS})
        record(applied)
        await call('fusion_comp', 'start_undo', {**scope, 'name': 'OpenMontage sampled inset scaling'})
        try:
            for step in calls[1:-1]:
                p = step['params']
                if step['action'] == 'add_tool' and p['name'] not in {'MediaIn1', 'MediaOut1'}:
                    reply = await call('fusion_comp', 'safe_add_tool', {**scope, 'tool_type': p['tool_type'], 'name': p['name']})
                    if reply['tool']['name'] != p['name'] or reply['tool']['type'] != p['tool_type']:
                        raise ValueError('native animated tool differs from compiled graph')
                elif step['action'] == 'set_input':
                    reply = await call('fusion_comp', 'safe_set_inputs', {**scope, 'tool_name': p['tool_name'],
                        'inputs': {p['input_name']: p['value']}, 'readback': True})
                    if not reply['success'] or not input_matches(reply['results'][p['input_name']].get('value'), p['value']):
                        raise ValueError('native animated input has no matching readback')
                elif step['action'] == 'connect':
                    if not (await call('fusion_comp', 'safe_connect_tools', {**scope, 'target_tool': p['target_tool'],
                            'source_tool': p['source_tool'], 'input_name': p['input_name']}))['success']:
                        raise ValueError('native animated connection failed')
                elif step['action'] == 'add_keyframe':
                    if not (await call('fusion_comp', 'add_keyframe', {**scope, **p}))['success']:
                        raise ValueError('native animation key write failed')
        finally:
            await call('fusion_comp', 'end_undo', {**scope, 'keep': True})
        graph = await call('fusion_comp', 'probe_fusion_comp', {**scope, 'include_io': True})
        nodes = {tool['name']: tool for tool in graph['tools']}
        row['modifier_bindings'] = {f'{tool}.{control}': next(
            port['connected_to'] for port in nodes[tool]['inputs'] if port['id'] == control)
            for tool, control in ANIMATED_INPUTS}
        record(applied)
        await verify_animated_layouts(call, [row])
        path = output / f'AnimatedInset-{index}.comp'
        if path.exists():
            raise ValueError('animation recovery export must not overwrite an existing file')
        if (not (await call('timeline_item_fusion', 'export_comp', {**locator, 'index': 1, 'path': str(path)}))['success']
                or not path.is_file() or path.stat().st_size == 0):
            raise ValueError('native animation recovery export failed')
        row.update(status='readback_verified_pending_picture_review', recovery_comp_path=str(path))
        record(applied)
    return applied


async def verify_reference_layouts(call, rows: list[dict]) -> None:
    """Dispatch by the explicit recipe; historical static rows stay strict."""
    from scripts.openmontage_reference_layout import verify_layouts
    from scripts.openmontage_reference_position import POSITION_POLICY, verify_position_layouts
    animated, positioned, static = [], [], []
    for row in rows:
        if 'position_policy' in row:
            if row['position_policy'] != POSITION_POLICY:
                raise ValueError('unknown position layout recipe')
            positioned.append(row)
        elif 'animation_policy' in row:
            if row['animation_policy'] != ANIMATION_POLICY:
                raise ValueError('unknown animated layout recipe')
            animated.append(row)
        else:
            static.append(row)
    await verify_layouts(call, static)
    await verify_animated_layouts(call, animated)
    await verify_position_layouts(call, positioned)
