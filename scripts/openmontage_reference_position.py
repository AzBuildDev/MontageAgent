"""Sample-bound inset translation in the output canvas, through native Paths.

Fixed-size translation is a separate recipe from the accepted centered scale
recipe. Three measured positions establish samples and endpoint holds; they
do not establish the reference's continuous trajectory or easing.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from pathlib import Path

from PIL import Image

from scripts.candidate_geometry_plan import write_json
from scripts.openmontage_reference_animation import bind_sample_times
from scripts.openmontage_reference_layout import (
    LAYOUT_READY, SOURCE_KEYS, fusion_spec, graph_connections, input_matches,
    prepare_layouts, project_layout, validate_compiled,
)
from scripts.reference_canvas_layout import detect_frame_canvas_layout, measure_frame_canvas_layout

POSITION_POLICY = 'sampled_output_inset_position_fusion_v1'
MIXED_POSITION_LAYOUT_POLICY = 'measured_static_and_sampled_position_fusion_v1'
POSITION_INPUTS = (('MontageComposite', 'Center'), ('MontageWindow', 'Center'))


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def measured_position_samples(shot: dict) -> list[dict] | None:
    frames = shot['frames']
    if len(frames) != 3 or [row['index'] for row in frames] != [1, 2, 3]:
        raise ValueError('position needs three ordered reference samples')
    times = [row['time_seconds'] for row in frames]
    start, end = shot['in_seconds'], shot['out_seconds']
    if not all(finite(v) for v in (start, end, *times)) or not start <= times[0] < times[1] < times[2] < end:
        raise ValueError('position sample times must be ordered inside the reference shot')
    measured = [measure_frame_canvas_layout(row['absolute_path']) for row in frames]
    if any(row is None or row['layout'] == 'full_frame' for row in measured):
        return None
    first = measured[0]
    def geometry(row):
        l, t, r, b = row['bounds']
        return [r-l, b-t], [(l+r)/2, (t+b)/2]
    size, _ = geometry(first)
    for row in measured:
        dimensions, _ = geometry(row)
        if (row['canvas'] != first['canvas'] or row['layout'] != first['layout']
                or any(abs(a-b) > 2 for a,b in zip(dimensions,size))
                or any(abs(a-b) > 3 for a,b in zip(row['matte_rgb'],first['matte_rgb']))):
            return None
    centers = [geometry(row)[1] for row in measured]
    if all(max(c[axis] for c in centers)-min(c[axis] for c in centers) <= 4 for axis in (0,1)):
        return None
    return [{'reference_path': frame['absolute_path'], 'reference_time_seconds': time,
             'shot_fraction': (time-start)/(end-start), 'measured': row}
            for frame,time,row in zip(frames,times,measured)]


def position_spec(samples: list[dict], output_size: tuple[int,int], source_size: tuple[int,int],
                  native_sample_times: list[float], *, frame_range: dict,
                  modifier_anchor_time: float | None = None) -> dict:
    if len(samples) != 3 or len(native_sample_times) != 3 or not all(finite(v) for v in native_sample_times):
        raise ValueError('position needs three finite native comp times')
    times = [round(v,4) for v in native_sample_times]
    start,end = frame_range['start'],frame_range['end']
    if not all(finite(v) for v in (start,end)) or not start < times[0] < times[1] < times[2] < end:
        raise ValueError('position needs distinct native samples and endpoint holds')
    projected = [project_layout(row['measured'],output_size) for row in samples]
    result = fusion_spec(samples[0]['measured'],projected[0],source_size)
    nodes = {node['name']:node for node in result['nodes']}
    # Transform uses the source canvas. Keeping it centered avoids the rejected
    # 4K-source/1080p-mask endpoint clipping; Merge and mask share output space.
    nodes['MontageInset']['inputs']['Center'] = [.5,.5]
    nodes['MontageComposite']['inputs']['Center'] = copy.deepcopy(projected[0]['center'])
    points = [[float(format(v,'.12g')) for v in row['center']] for row in projected]
    curve = [{'time':start,'value':points[0]}, *[{'time':t,'value':p} for t,p in zip(times,points)],
             {'time':end,'value':points[-1]}]
    anchor = start if modifier_anchor_time is None else modifier_anchor_time
    if not finite(anchor):
        raise ValueError('position modifier creation time must be finite')
    anchor = round(anchor,4)
    if anchor not in [key['time'] for key in curve]:
        point = points[0] if anchor < start else points[-1]
        if start < anchor < end:
            a,b = next((a,b) for a,b in zip(curve,curve[1:]) if a['time'] < anchor < b['time'])
            fraction = (anchor-a['time'])/(b['time']-a['time'])
            point = [float(format(x+(y-x)*fraction,'.12g')) for x,y in zip(a['value'],b['value'])]
        curve.append({'time':anchor,'value':point})
        curve.sort(key=lambda key:key['time'])
    result['keyframes'] = [{'tool':tool,'input':control,'modifier':'Path',
                            'time':key['time'],'value':copy.deepcopy(key['value'])}
                           for tool,control in POSITION_INPUTS for key in curve]
    return result


def validate_position_compiled(spec: dict, calls: list[dict], *, expected_spec: dict | None = None) -> None:
    if expected_spec is not None and spec != expected_spec:
        raise ValueError('measured position recipe changed')
    nodes = {node['name']:node for node in spec['nodes']}
    if nodes['MontageInset']['inputs']['Center'] != [.5,.5]:
        raise ValueError('source Transform must stay centered; movement belongs to output Merge')
    keys = spec.get('keyframes',[])
    if len(keys) not in (10,12) or {(k['tool'],k['input']) for k in keys} != set(POSITION_INPUTS):
        raise ValueError('position needs exactly two output-space Path curves')
    curves = {}
    for key in keys:
        if (key.get('modifier') != 'Path' or not finite(key['time'])
                or not isinstance(key['value'],list) or len(key['value']) != 2
                or not all(finite(v) and 0 < v < 1 for v in key['value'])):
            raise ValueError('position needs finite bounded Point keys with Path modifiers')
        curves.setdefault((key['tool'],key['input']),[]).append(key)
    values = list(curves.values())
    if (any(len(curve) != len(keys)//2 or any(a['time'] >= b['time'] for a,b in zip(curve,curve[1:]))
            for curve in values) or [(k['time'],k['value']) for k in values[0]] != [(k['time'],k['value']) for k in values[1]]):
        raise ValueError('position and mask must share ordered native sample times and points')
    expected = [{'action':'add_keyframe','params':{'tool_name':k['tool'],'input_name':k['input'],
                'time':k['time'],'value':k['value'],'modifier':'Path'}} for k in keys]
    actual = [row for row in calls if row['action'] == 'add_keyframe']
    if actual != expected or calls[-len(expected)-1:-1] != expected:
        raise ValueError('Fusion author changed, moved or omitted Point keys')
    validate_compiled(spec,[row for row in calls if row['action'] != 'add_keyframe'])


async def prepare_reference_positions(advanced, workspace: Path, mechanical: dict,
                                      frames: list[dict], output: Path) -> dict:
    """Prepare static insets plus fixed-size output-space position samples."""
    result = await prepare_layouts(advanced, workspace, mechanical, frames, output)
    result['policy'] = MIXED_POSITION_LAYOUT_POLICY
    remaining = []
    for skipped in result['skipped']:
        index = skipped['cut_index']
        shot = mechanical['detected_shots'][index - 1]
        samples = measured_position_samples(shot)
        if samples is None:
            remaining.append(skipped)
            continue
        targets = [frame for frame in frames if frame['cut_index'] == index]
        if len(targets) != 3:
            raise ValueError('position layout needs all three current picture frames')
        for frame in targets:
            path = Path(frame['path'])
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(workspace):
                raise ValueError('position target frame is unavailable or outside the workspace')
        if any(detect_frame_canvas_layout(frame['path']) != 'full_frame' for frame in targets):
            remaining.append({'cut_index': index, 'reason': 'target already has a matte or unknown outer canvas'})
            continue
        with Image.open(targets[1]['path']) as picture:
            size = picture.size
        fractions = [sample['shot_fraction'] for sample in samples]
        spec = position_spec(samples, size, size, fractions, frame_range={'start': 0, 'end': 1})
        compiled = (await advanced('to_api_calls', {'spec': spec}, tool='fusion'))['apiCalls']
        validate_position_compiled(spec, compiled)
        folder = output / f'position-cut-{index}'
        folder.mkdir()
        write_json(folder / 'spec.json', spec)
        write_json(folder / 'api-calls.json', compiled)
        result['layouts'].append({'cut_index': index, 'reference_shot_id': shot['id'],
            'reference_frames': [frame['absolute_path'] for frame in shot['frames']],
            'position_policy': POSITION_POLICY, 'reference_shot': copy.deepcopy(shot),
            'samples': samples, 'output_size': list(size),
            'spec_path': str(folder / 'spec.json'), 'api_calls_path': str(folder / 'api-calls.json'),
            'native_validation': 'pending', 'layout_applied': False,
            'timing_binding': 'reference_fractions_pending_native_render_range'})
    result['layouts'].sort(key=lambda row: row['cut_index'])
    result['skipped'] = remaining
    result['status'] = LAYOUT_READY if result['layouts'] else 'not_required'
    result['limitations'] = [
        'Only static insets and measured fixed-size output-space position samples are supported.',
        'Three samples do not reconstruct the original trajectory or easing curve.',
        'Native Point Paths, Displacement curves and exported path points are verified independently.',
        'Source subjects can be cropped; new frames and temporal playback still need review.']
    return result


def _tool_block(text: str, name: str, kind: str) -> str:
    patterns = [rf'(?m)^\s*{re.escape(name)}\s*=\s*{kind}\s*\{{',
                rf'(?m)^\s*\["{re.escape(name)}"\]\s*=\s*{kind}\s*\{{']
    match = next((found for pattern in patterns if (found := re.search(pattern, text))), None)
    if match is None:
        raise ValueError(f'exported composition is missing {kind} {name}')
    start = text.find('{', match.start())
    depth = 0
    for index in range(start, len(text)):
        if text[index] == '{':
            depth += 1
        elif text[index] == '}':
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    raise ValueError(f'exported composition has an unterminated {kind} {name}')


def exported_path_points(path: Path, modifier_bindings: dict[str, str]) -> dict[str, list[list[float]]]:
    """Read concrete PolyLine points from a recovery .comp; live PolyLine reads are empty."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise ValueError('position recovery composition is unavailable')
    text = path.read_text(errors='strict')
    result = {}
    for control, name in modifier_bindings.items():
        block = _tool_block(text, name, 'Path')
        points = []
        in_points = False
        for line in block.splitlines():
            if 'Points = {' in line:
                in_points = True
                continue
            if in_points and re.match(r'^\s*}\s*,?\s*$', line):
                break
            if in_points and (x := re.search(r'\bX\s*=\s*([-+0-9.eE]+)', line)):
                y = re.search(r'\bY\s*=\s*([-+0-9.eE]+)', line)
                if y is None:
                    raise ValueError('exported Path point has no Y coordinate')
                point = [float(x.group(1)), float(y.group(1))]
                if not all(finite(value) for value in point):
                    raise ValueError('exported Path point is non-finite')
                points.append(point)
        if len(points) < 2:
            raise ValueError('exported Path has no usable PolyLine movement')
        result[control] = points
    return result


def validate_exported_path_points(spec: dict, path: Path, modifier_bindings: dict[str, str]) -> dict[str, list[list[float]]]:
    points = exported_path_points(path, modifier_bindings)
    curves = {}
    for key in spec['keyframes']:
        curves.setdefault(f"{key['tool']}.{key['input']}", []).append(key['value'])
    canonical = None
    for control, values in curves.items():
        actual = points[control]
        # Resolve exports one PolyLine point for every Point keyframe.  A held
        # endpoint therefore appears twice in the Path and must remain part of
        # the strict geometry proof rather than being compacted away.
        if len(actual) != len(values):
            raise ValueError('exported Path point count differs from the declared movement')
        expected_deltas = [[value[0] - values[0][0], value[1] - values[0][1]] for value in values]
        actual_deltas = [[value[0] - actual[0][0], value[1] - actual[0][1]] for value in actual]
        if any(not input_matches(got, expected) for got, expected in zip(actual_deltas, expected_deltas)):
            raise ValueError('exported Path points differ from the declared output-space movement')
        normalized = [[round(value, 9) for value in point] for point in actual_deltas]
        if canonical is not None and normalized != canonical:
            raise ValueError('image and mask exported Paths do not share the same movement')
        canonical = normalized
    return points


def validate_displacement_curves(spec: dict, rows: list[list[dict]]) -> None:
    curves = {}
    for key in spec['keyframes']:
        curves.setdefault((key['tool'], key['input']), []).append(key)
    expected = next(iter(curves.values()))
    expected_times = [key['time'] for key in expected]
    expected_vectors = [key['value'] for key in expected]
    for keys in rows:
        if [key.get('time') for key in keys] != expected_times:
            raise ValueError('position Displacement times changed')
        values = [key.get('value') for key in keys]
        if (not all(finite(value) and 0 <= value <= 1 for value in values)
                or values[0] != 0 or values[-1] != 1
                or any(a > b for a, b in zip(values, values[1:]))):
            raise ValueError('position Displacement values are invalid')
        for index, (left, right) in enumerate(zip(expected_vectors, expected_vectors[1:])):
            if (left == right) != (values[index] == values[index + 1]):
                raise ValueError('position Displacement holds differ from Point holds')
    if len(rows) != 2 or rows[0] != rows[1]:
        raise ValueError('image and mask Displacement curves disagree')


def point_keyframes_match(actual: list[dict], expected: list[dict]) -> bool:
    """Compare native Point keys without weakening their time/value binding.

    Resolve serializes a Point value from ``get_keyframes`` as a numbered
    dictionary (including a zero Z component), while the authored value is an
    XY list.  ``input_matches`` already performs that closed XY conversion.
    """
    def value_matches(got, wanted):
        if isinstance(got, dict):
            return (set(got) == {'1', '2', '3'} and input_matches(got, wanted)
                    and finite(got['3']) and abs(got['3']) < 1e-6)
        return input_matches(got, wanted)
    return (isinstance(actual, list) and len(actual) == len(expected)
            and all(isinstance(got, dict) and set(got) == {'time', 'value'}
                    and got['time'] == wanted['time']
                    and value_matches(got['value'], wanted['value'])
                    for got, wanted in zip(actual, expected)))


def validate_position_playback_bounds(layouts: list[dict], bounds: list[list[int]],
                                      canvas_size: tuple[int, int], *,
                                      center_tolerance_pixels: int = 8,
                                      size_tolerance_pixels: int = 8,
                                      max_step_pixels: int = 12) -> dict:
    """Validate every decoded frame without inferring a Path's easing.

    ``bounds`` are exclusive ``[left, top, right, bottom]`` content bounds in
    timeline order. The check binds native Point samples to decoded pixels,
    proves fixed-size in-canvas playback, and rejects discontinuities. It only
    constrains playback to the measured sample envelope; it does not claim the
    motion between samples matches the reference trajectory.
    """
    width, height = canvas_size
    tolerances = (center_tolerance_pixels, size_tolerance_pixels, max_step_pixels)
    if (not isinstance(layouts, list) or not layouts
            or not isinstance(bounds, list)
            or not all(isinstance(value, int) and not isinstance(value, bool) and value > 0
                       for value in (width, height, *tolerances))):
        raise ValueError('position playback needs layouts, bounds and positive integer limits')
    durations = [row.get('duration_frames') for row in layouts]
    if (not all(isinstance(value, int) and not isinstance(value, bool) and value > 1
                for value in durations)
            or sum(durations) != len(bounds)):
        raise ValueError('position playback frame coverage differs from the applied layouts')

    offset = 0
    summaries = []
    previous_cut = 0
    for row, duration in zip(layouts, durations):
        cut_index = row.get('cut_index')
        if (not isinstance(cut_index, int) or isinstance(cut_index, bool)
                or cut_index <= previous_cut or row.get('position_policy') != POSITION_POLICY
                or row.get('output_size') != [width, height]):
            raise ValueError('position playback layout order, policy or canvas changed')
        previous_cut = cut_index
        spec = row.get('spec')
        if not isinstance(spec, dict):
            raise ValueError('position playback layout has no native specification')
        nodes = {node.get('name'): node for node in spec.get('nodes', [])
                 if isinstance(node, dict)}
        window = nodes.get('MontageWindow', {}).get('inputs', {})
        window_size = [window.get('Width'), window.get('Height')]
        if not all(finite(value) and value > 0 for value in window_size):
            raise ValueError('position playback has no finite fixed-size output window')
        expected_size = [window_size[0] * width, window_size[1] * height]
        curves = {}
        for key in spec.get('keyframes', []):
            curves.setdefault((key.get('tool'), key.get('input')), []).append(key)
        image_curve = curves.get(('MontageComposite', 'Center'))
        mask_curve = curves.get(('MontageWindow', 'Center'))
        comparable = lambda curve: [(key.get('time'), key.get('value'), key.get('modifier'))
                                    for key in curve or []]
        if (set(curves) != set(POSITION_INPUTS) or not image_curve
                or comparable(image_curve) != comparable(mask_curve)
                or any(not finite(key.get('time')) or not isinstance(key.get('value'), list)
                       or key.get('modifier') != 'Path' or len(key['value']) != 2
                       or not all(finite(value) and 0 < value < 1 for value in key['value'])
                       for key in image_curve)):
            raise ValueError('position playback image and mask samples changed')
        if any(left['time'] >= right['time'] for left, right in zip(image_curve, image_curve[1:])):
            raise ValueError('position playback native Point sample times changed')
        frame_range = row.get('native_frame_range', {})
        start, end = frame_range.get('start'), frame_range.get('end')
        if (not finite(start) or not finite(end) or end <= start
                or abs((end - start + 1) - duration) > 1e-6
                or image_curve[0]['time'] != start or image_curve[-1]['time'] != end):
            raise ValueError('position playback native range differs from its frame coverage')

        segment = bounds[offset:offset + duration]
        normalized = []
        for box in segment:
            if (not isinstance(box, list) or len(box) != 4
                    or not all(isinstance(value, int) and not isinstance(value, bool) for value in box)):
                raise ValueError('position playback contains an invalid or empty content bound')
            left, top, right, bottom = box
            if not (0 < left < right < width and 0 < top < bottom < height):
                raise ValueError('position playback content touches or crosses the canvas edge')
            box_size = [right - left, bottom - top]
            if any(abs(actual - expected) > size_tolerance_pixels
                   for actual, expected in zip(box_size, expected_size)):
                raise ValueError('position playback fixed-size window drifted')
            normalized.append({'box': box, 'center': [(left + right) / 2, (top + bottom) / 2]})

        sample_frames = []
        for key in image_curve:
            index = round(key['time'] - start)
            if not 0 <= index < duration:
                raise ValueError('position playback sample falls outside its decoded segment')
            wanted = [key['value'][0] * width, key['value'][1] * height]
            actual = normalized[index]['center']
            if any(abs(got - expected) > center_tolerance_pixels
                   for got, expected in zip(actual, wanted)):
                raise ValueError('position playback pixels differ from a native Point sample')
            sample_frames.append(offset + index)

        planned = [[key['value'][0] * width, key['value'][1] * height] for key in image_curve]
        for axis in (0, 1):
            low = min(point[axis] for point in planned) - center_tolerance_pixels
            high = max(point[axis] for point in planned) + center_tolerance_pixels
            actual = [frame['center'][axis] for frame in normalized]
            if min(actual) < low or max(actual) > high:
                raise ValueError('position playback moved outside the measured sample envelope')
            delta = planned[-1][axis] - planned[0][axis]
            if abs(delta) > center_tolerance_pixels and actual[-1] * math.copysign(1, delta) <= actual[0] * math.copysign(1, delta):
                raise ValueError('position playback moved opposite to its native Point samples')
        steps = [max(abs(right['center'][axis] - left['center'][axis]) for axis in (0, 1))
                 for left, right in zip(normalized, normalized[1:])]
        if steps and max(steps) > max_step_pixels:
            raise ValueError('position playback contains a discontinuous frame-to-frame jump')
        widths = [frame['box'][2] - frame['box'][0] for frame in normalized]
        heights = [frame['box'][3] - frame['box'][1] for frame in normalized]
        summaries.append({'cut_index': cut_index, 'start_frame': offset,
            'end_frame_exclusive': offset + duration, 'sample_frames': sample_frames,
            'left_range': [min(frame['box'][0] for frame in normalized),
                           max(frame['box'][0] for frame in normalized)],
            'top_range': [min(frame['box'][1] for frame in normalized),
                          max(frame['box'][1] for frame in normalized)],
            'width_range': [min(widths), max(widths)],
            'height_range': [min(heights), max(heights)],
            'max_center_step_pixels': max(steps, default=0)})
        offset += duration
    canonical = json.dumps(bounds, separators=(',', ':'), ensure_ascii=True).encode()
    return {'status': 'verified', 'policy': POSITION_POLICY,
        'canvas_size': [width, height], 'frames_checked': len(bounds),
        'bounds_sha256': hashlib.sha256(canonical).hexdigest(),
        'center_tolerance_pixels': center_tolerance_pixels,
        'size_tolerance_pixels': size_tolerance_pixels,
        'max_step_pixels': max_step_pixels, 'segments': summaries,
        'claims': {'every_frame_nonempty': True, 'fixed_size': True,
            'inside_canvas': True, 'native_samples_match': True,
            'sample_envelope_only': True, 'reference_trajectory_or_easing_reconstructed': False}}


async def verify_position_layouts(call, rows: list[dict]) -> None:
    """Verify Point keys, native Displacement and exported Path geometry."""
    for row in rows:
        if row.get('position_policy') != POSITION_POLICY:
            raise ValueError('unknown position layout recipe')
        spec = row['spec']
        validate_position_compiled(spec, row['compiled_calls'])
        locator = {'track_type': 'video', 'track_index': 1, 'item_index': row['cut_index'] - 1}
        if (await call('timeline_item', 'get_unique_id', locator))['id'] != row['timeline_item_id']:
            raise ValueError('position layout item changed')
        if (await call('timeline_item_fusion', 'get_comp_count', locator))['count'] != 1:
            raise ValueError('position layout composition count changed')
        scope = {'timeline_item': locator, 'comp_index': 1}
        graph = await call('fusion_comp', 'probe_fusion_comp', {**scope, 'include_io': True})
        nodes = {node['name']: node for node in graph['tools']}
        paths = row['modifier_bindings']
        if (set(paths) != {f'{tool}.{control}' for tool, control in POSITION_INPUTS}
                or len(set(paths.values())) != 2):
            raise ValueError('position layout needs two independently bound native Paths')
        splines = row['displacement_bindings']
        if set(splines) != set(paths.values()) or len(set(splines.values())) != 2:
            raise ValueError('position Paths need two independently bound Displacement splines')
        expected_nodes = {node['name']: node['type'] for node in spec['nodes']}
        allowed = set(expected_nodes) | set(paths.values()) | set(splines.values())
        if (graph['tool_count'] != len(nodes) or set(nodes) != allowed
                or any(nodes.get(name, {}).get('type') != kind for name, kind in expected_nodes.items())
                or any(nodes[name]['type'] != 'Path' for name in paths.values())
                or any(nodes[name]['type'] != 'BezierSpline' for name in splines.values())):
            raise ValueError('position layout native graph changed')
        frame_range = await call('fusion_comp', 'get_frame_range', scope)
        if (frame_range != row['native_frame_range']
                or measured_position_samples(row['reference_shot']) != row['samples']
                or position_spec(row['samples'], tuple(row['output_size']), tuple(row['source_dimensions']),
                    bind_sample_times(row['samples'], frame_range, row['duration_frames']), frame_range=frame_range,
                    modifier_anchor_time=row['modifier_anchor_time']) != spec):
            raise ValueError('position reference samples or native timing changed')
        attrs = nodes['MediaIn1']['attrs']
        if ([attrs['TOOLI_Clip_Width'], attrs['TOOLI_Clip_Height']] != row['source_dimensions']
                or attrs['TOOLI_Clip_Aspect'] != 1 or {key: attrs[key] for key in SOURCE_KEYS} != row['source_binding']):
            raise ValueError('position layout source or trim changed')
        curves = {}
        for key in spec['keyframes']:
            curves.setdefault((key['tool'], key['input']), []).append({'time': key['time'], 'value': key['value']})
        native_displacements = []
        for node in spec['nodes']:
            native = nodes[node['name']]
            if native['attrs'].get('TOOLB_PassThrough') is not False:
                raise ValueError('position layout node bypassed')
            actual = {port['id']: port['connected_to'] for port in native['inputs'] if port['connected_to']}
            expected_wiring = {name: port.split('.')[0] for name, port in graph_connections(node).items()}
            expected_wiring.update({control: paths[f'{tool}.{control}']
                for tool, control in POSITION_INPUTS if tool == node['name']})
            if actual != expected_wiring:
                raise ValueError('position layout wiring changed')
            for name, expected in node.get('inputs', {}).items():
                params = {**scope, 'tool_name': node['name'], 'input_name': name}
                keys = (await call('fusion_comp', 'get_keyframes', params))['keyframes']
                curve = curves.get((node['name'], name))
                if curve:
                    if not point_keyframes_match(keys, curve):
                        raise ValueError('position Point key times or values changed')
                    for key in curve:
                        value = (await call('fusion_comp', 'get_input', {**params, 'time': key['time']}))['value']
                        if not input_matches(value, key['value']):
                            raise ValueError('position Point sample readback changed')
                elif keys or not input_matches((await call('fusion_comp', 'get_input', params))['value'], expected):
                    raise ValueError('position layout static input changed')
        for path_name in paths.values():
            path_node = nodes[path_name]
            displacement = next((port['connected_to'] for port in path_node['inputs']
                                 if port['id'] == 'Displacement'), None)
            if displacement != splines[path_name]:
                raise ValueError('position Path Displacement binding changed')
            # Resolve 21 returns null for PolyLine. This call is diagnostic only;
            # exported .comp points below provide the required spatial evidence.
            await call('fusion_comp', 'get_input', {**scope, 'tool_name': path_name, 'input_name': 'PolyLine'})
            displacement_keys = (await call('fusion_comp', 'get_keyframes', {
                **scope, 'tool_name': path_name, 'input_name': 'Displacement'}))['keyframes']
            native_displacements.append(displacement_keys)
        validate_displacement_curves(spec, native_displacements)
        recovery = Path(row['recovery_comp_path'])
        if hashlib.sha256(recovery.read_bytes()).hexdigest() != row['recovery_comp_sha256']:
            raise ValueError('position recovery composition changed')
        validate_exported_path_points(spec, recovery, paths)


async def apply_position_layouts(call, advanced, layouts: list[dict], candidates: list[dict], record,
                                 output: Path) -> list[dict]:
    """Apply the closed output-space Point recipe on a separate timeline."""
    applied = []
    for layout in layouts:
        if (layout.get('position_policy') != POSITION_POLICY
                or measured_position_samples(layout['reference_shot']) != layout['samples']):
            raise ValueError('prepare a fresh measured position recipe')
        index = layout['cut_index']
        candidate = candidates[index - 1]
        locator = {'track_type': 'video', 'track_index': 1, 'item_index': index - 1}
        item_id = candidate['timeline_item_id']
        if (await call('timeline_item', 'get_unique_id', locator))['id'] != item_id:
            raise ValueError('position inset target identity changed')
        if (await call('timeline_item_fusion', 'get_comp_count', locator))['count'] != 0:
            raise ValueError('existing Fusion composition is never overwritten')
        row = {'cut_index': index, 'timeline_item_id': item_id, 'status': 'started',
            'position_policy': POSITION_POLICY, 'samples': copy.deepcopy(layout['samples']),
            'reference_shot': copy.deepcopy(layout['reference_shot']), 'output_size': layout['output_size'],
            'duration_frames': candidate['record_end_frame'] - candidate['record_start_frame']}
        applied.append(row)
        record(applied)
        if not (await call('timeline_item_fusion', 'add_comp', locator))['success']:
            raise ValueError('could not create position inset composition')
        scope = {'timeline_item': locator, 'comp_index': 1}
        initial = await call('fusion_comp', 'probe_fusion_comp', {**scope, 'include_io': True})
        if initial['tool_count'] != 2 or {(tool['name'], tool['type']) for tool in initial['tools']} != {
                ('MediaIn1', 'MediaIn'), ('MediaOut1', 'MediaOut')}:
            raise ValueError('new position composition is not native MediaIn/MediaOut')
        attrs = next(tool['attrs'] for tool in initial['tools'] if tool['name'] == 'MediaIn1')
        if attrs['TOOLI_Clip_Aspect'] != 1:
            raise ValueError('non-square source pixels need separate position calibration')
        frame_range = await call('fusion_comp', 'get_frame_range', scope)
        dimensions = [attrs['TOOLI_Clip_Width'], attrs['TOOLI_Clip_Height']]
        times = bind_sample_times(row['samples'], frame_range, row['duration_frames'])
        anchor = initial['attrs']['COMPN_CurrentTime']
        spec = position_spec(row['samples'], tuple(row['output_size']), tuple(dimensions), times,
            frame_range=frame_range, modifier_anchor_time=anchor)
        calls = (await advanced('to_api_calls', {'spec': spec}, tool='fusion'))['apiCalls']
        validate_position_compiled(spec, calls)
        row.update(spec=spec, source_dimensions=dimensions, native_frame_range=frame_range,
            modifier_anchor_time=anchor, compiled_calls=calls,
            source_binding={key: attrs[key] for key in SOURCE_KEYS})
        record(applied)
        await call('fusion_comp', 'start_undo', {**scope, 'name': 'OpenMontage sampled inset position'})
        try:
            for step in calls[1:-1]:
                params = step['params']
                if step['action'] == 'add_tool' and params['name'] not in {'MediaIn1', 'MediaOut1'}:
                    reply = await call('fusion_comp', 'safe_add_tool', {
                        **scope, 'tool_type': params['tool_type'], 'name': params['name']})
                    if reply['tool']['name'] != params['name'] or reply['tool']['type'] != params['tool_type']:
                        raise ValueError('native position tool differs from compiled graph')
                elif step['action'] == 'set_input':
                    reply = await call('fusion_comp', 'safe_set_inputs', {**scope, 'tool_name': params['tool_name'],
                        'inputs': {params['input_name']: params['value']}, 'readback': True})
                    if not reply['success'] or not input_matches(reply['results'][params['input_name']].get('value'), params['value']):
                        raise ValueError('native position input has no matching readback')
                elif step['action'] == 'connect':
                    if not (await call('fusion_comp', 'safe_connect_tools', {**scope,
                            'target_tool': params['target_tool'], 'source_tool': params['source_tool'],
                            'input_name': params['input_name']}))['success']:
                        raise ValueError('native position connection failed')
                elif step['action'] == 'add_keyframe':
                    if params.get('modifier') != 'Path' or not (await call(
                            'fusion_comp', 'add_keyframe', {**scope, **params}))['success']:
                        raise ValueError('native position Point key write failed')
        finally:
            await call('fusion_comp', 'end_undo', {**scope, 'keep': True})
        graph = await call('fusion_comp', 'probe_fusion_comp', {**scope, 'include_io': True})
        nodes = {tool['name']: tool for tool in graph['tools']}
        row['modifier_bindings'] = {f'{tool}.{control}': next(
            port['connected_to'] for port in nodes[tool]['inputs'] if port['id'] == control)
            for tool, control in POSITION_INPUTS}
        row['displacement_bindings'] = {path: next(
            port['connected_to'] for port in nodes[path]['inputs'] if port['id'] == 'Displacement')
            for path in row['modifier_bindings'].values()}
        recovery = output / f'PositionInset-{index}.comp'
        if recovery.exists():
            raise ValueError('position recovery export must not overwrite an existing file')
        if (not (await call('timeline_item_fusion', 'export_comp', {
                **locator, 'index': 1, 'path': str(recovery)}))['success']
                or not recovery.is_file() or recovery.stat().st_size == 0):
            raise ValueError('native position recovery export failed')
        row.update(recovery_comp_path=str(recovery),
            recovery_comp_sha256=hashlib.sha256(recovery.read_bytes()).hexdigest())
        validate_exported_path_points(spec, recovery, row['modifier_bindings'])
        record(applied)
        await verify_position_layouts(call, [row])
        row['status'] = 'readback_verified_pending_picture_review'
        record(applied)
    return applied
