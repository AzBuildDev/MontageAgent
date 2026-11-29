"""Separate sampled-animation contract: pixels, existing author, native boundaries."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts import openmontage_reference_animation as animation
from scripts.openmontage_reference_layout import validate_compiled
from tests import test_openmontage_reference_layout as layout_fixtures

compiled_graph = layout_fixtures.compiled_graph


def animated_calls(spec):
    calls = compiled_graph(spec)
    return calls[:-1] + [{'action': 'add_keyframe', 'params': {
        'tool_name': key['tool'], 'input_name': key['input'], 'time': key['time'], 'value': key['value']}}
        for key in spec['keyframes']] + calls[-1:]


class AnimationFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.shot = self.make_shot()

    def image(self, name, bounds=None, size=(1280, 640)):
        return layout_fixtures.OpenMontageReferenceLayoutTests.image(self, name, bounds, size)

    def make_shot(self, bounds=None, name='reference'):
        bounds = bounds or [(448, 176, 832, 464), (384, 128, 896, 512), (320, 80, 960, 560)]
        paths = [self.image(f'{name}-{index}.png', rect) for index, rect in enumerate(bounds)]
        return {'id': name, 'in_seconds': 10, 'out_seconds': 14, 'frames': [
            {'absolute_path': str(path), 'index': index + 1, 'time_seconds': time}
            for index, (path, time) in enumerate(zip(paths, [11, 12, 13]))]}

    async def advanced(self, action, args, *, tool):
        self.assertEqual((action, tool), ('to_api_calls', 'fusion'))
        return {'apiCalls': animated_calls(args['spec']) if args['spec'].get('keyframes') else compiled_graph(args['spec'])}


class AnimatedLayoutTests(AnimationFixture, unittest.IsolatedAsyncioTestCase):

    def test_three_pixels_establish_samples_not_an_arbitrary_motion_claim(self):
        samples = animation.measured_scaling_samples(self.shot)
        self.assertEqual([r['shot_fraction'] for r in samples], [.25, .5, .75])
        self.assertEqual([r['measured']['bounds'] for r in samples],
            [[448, 176, 832, 464], [384, 128, 896, 512], [320, 80, 960, 560]])
        static = self.make_shot([(448, 176, 832, 464)] * 3, 'static')
        self.assertIsNone(animation.measured_scaling_samples(static))
        for name, bounds in [('translated', [(448, 176, 832, 464), (400, 128, 912, 512), (320, 80, 960, 560)]),
                ('deforming', [(448, 176, 832, 464), (384, 140, 896, 500), (320, 80, 960, 560)]),
                ('full', [(0, 0, 1280, 640)] * 3)]:
            with self.subTest(name=name):
                self.assertIsNone(animation.measured_scaling_samples(self.make_shot(bounds, name)))

    def test_temporal_identity_rejects_disordered_outside_or_nonfinite_samples(self):
        for index, field, value in [(1, 'index', 1), (0, 'time_seconds', 15),
                                  (1, 'time_seconds', 11), (2, 'time_seconds', float('nan')),
                                  (0, 'time_seconds', True)]:
            shot = copy.deepcopy(self.shot)
            shot['frames'][index][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                animation.measured_scaling_samples(shot)

    def test_native_time_mapping_uses_inclusive_render_range_not_source_or_timeline_offset(self):
        samples = animation.measured_scaling_samples(self.shot)
        self.assertEqual(animation.bind_sample_times(samples, {'start': 100, 'end': 199}, 100),
            [124.75, 149.5, 174.25])
        self.assertEqual(animation.bind_sample_times(samples, {'start': -20, 'end': 79}, 100),
            [4.75, 29.5, 54.25])
        for range_, duration in [({'start': 0, 'end': 100}, 100), ({'start': 0, 'end': 1}, 2),
            ({'start': False, 'end': 99}, 100), ({'start': .5, 'end': 99.5}, 100)]:
            with self.subTest(range=range_), self.assertRaises(ValueError):
                animation.bind_sample_times(samples, range_, duration)

    def test_source_resolution_and_common_mask_aspect_are_bound(self):
        samples = animation.measured_scaling_samples(self.shot)
        spec = animation.animation_spec(samples, (1920, 1080), (3840, 2160), [10, 20, 30], frame_range={'start': 0, 'end': 40})
        curves = {(tool, control): [k['value'] for k in spec['keyframes']
            if k['tool'] == tool and k['input'] == control and k['time'] in (10, 20, 30)]
            for tool, control in animation.ANIMATED_INPUTS}
        for actual, expected in zip(curves[('MontageInset', 'Size')], [.2, 4/15, 1/3]):
            self.assertAlmostEqual(actual, expected, places=11)
        for values in curves.values():
            self.assertAlmostEqual(values[1] / values[0], 4/3)
            self.assertAlmostEqual(values[2] / values[0], 5/3)
        self.assertEqual({node['name']: node for node in spec['nodes']}['MontageInset']['inputs']['Center'], [.5, .5])

    def test_compiler_keys_are_closed_and_static_contract_still_rejects_them(self):
        spec = animation.animation_spec(animation.measured_scaling_samples(self.shot),
            (1920, 1080), (3840, 2160), [10, 40, 80], frame_range={'start': 0, 'end': 99})
        calls = animated_calls(spec)
        animation.validate_animation_compiled(spec, calls)
        with self.assertRaisesRegex(ValueError, 'unexpected'):
            validate_compiled(spec, calls)
        variants = [calls[:-2] + calls[-1:], calls[:-1] + [calls[-2]] + calls[-1:],
                    calls[:1] + [calls[-2]] + calls[1:-2] + calls[-1:]]
        altered = copy.deepcopy(calls); altered[-2]['params']['value'] += .01; variants.append(altered)
        extra = calls[:-1] + [{'action': 'delete_tool', 'params': {'tool_name': 'MediaIn1'}}] + calls[-1:]
        variants.append(extra)
        for variant in variants:
            with self.subTest(variant=variant[-3:]), self.assertRaises(ValueError):
                animation.validate_animation_compiled(spec, variant)
        for field, value in [('value', True), ('value', float('inf')), ('value', 0), ('time', float('nan'))]:
            changed = copy.deepcopy(spec); changed['keyframes'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                animation.validate_animation_compiled(changed, animated_calls(changed))

    def test_real_existing_advanced_codec_compiles_the_declared_graph_and_keys(self):
        root = Path(__file__).resolve().parents[1]
        config = json.loads((root / '.claude/montage-mcp.json').read_text())
        program = """
import {readFileSync} from 'node:fs';
const r = JSON.parse(readFileSync(0, 'utf8'));
const {fusionTool} = await import(r.module);
const result = await fusionTool.handler({action:'to_api_calls',args:{spec:r.spec}});
process.stdout.write('\\nRESULT '+JSON.stringify(result)+'\\n');
"""
        spec = animation.animation_spec(animation.measured_scaling_samples(self.shot),
            (1920, 1080), (3840, 2160), [24.5, 49, 73.5], frame_range={'start': 0, 'end': 99})
        result = subprocess.run([config['mcpServers']['davinci-resolve-advanced']['command'],
            '--input-type=module', '-e', program], input=json.dumps({'spec': spec,
                'module': (root / 'vendor/davinci-resolve-mcp/resolve-advanced/server/tools/fusion.mjs').as_uri()}),
            text=True, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        animation.validate_animation_compiled(spec, json.loads(result.stdout.rsplit('RESULT ', 1)[1])['apiCalls'])

    def test_authored_keys_survive_native_comp_decimal_serialization_exactly(self):
        spec = animation.animation_spec(animation.measured_scaling_samples(self.shot),
            (1920, 1080), (3840, 2160), [10/3, 20/3, 10], frame_range={'start': 0, 'end': 20})
        # Real .comp recovery writes 0.39999999999999997 as 0.4.
        # Author stable decimal numbers; do not loosen native key comparison.
        for key in spec['keyframes']:
            self.assertEqual(float(format(key['value'], '.15g')), key['value'])
            self.assertEqual(float(format(key['time'], '.15g')), key['time'])

    async def test_opt_in_preparation_keeps_static_and_skips_unsupported_motion(self):
        static = self.make_shot([(448, 176, 832, 464)] * 3, 'static')
        moved = self.make_shot([(448, 176, 832, 464), (400, 128, 912, 512), (320, 80, 960, 560)], 'moved')
        target = self.image('target.png', size=(1920, 1080))
        frames = [{'cut_index': index, 'path': str(target)} for index in range(1, 4) for _ in range(3)]
        result = await animation.prepare_reference_layouts(self.advanced, self.root,
            {'detected_shots': [static, self.shot, moved]}, frames, self.root)
        self.assertEqual(result['policy'], animation.MIXED_LAYOUT_POLICY)
        self.assertEqual([row['cut_index'] for row in result['layouts']], [1, 2])
        self.assertNotIn('animation_policy', result['layouts'][0])
        self.assertEqual(result['layouts'][1]['timing_binding'], 'reference_fractions_pending_native_render_range')
        self.assertFalse(result['layouts'][1]['layout_applied'])
        self.assertEqual(result['layouts'][1]['native_validation'], 'pending')
        self.assertEqual(result['skipped'][0]['cut_index'], 3)
        self.assertNotIn('native_frame_range', result['layouts'][1])


class NativeAnimationTests(AnimationFixture, unittest.IsolatedAsyncioTestCase):
    """The native fake tests ownership/readback failures, not actual rendered motion."""
    def setUp(self):
        super().setUp()
        self.native = layout_fixtures.NativeInsetExecutionTests()
        self.native.setUp()
        self.keys = {}
        self.modifiers = {}
        self.frame_range = {'start': 100, 'end': 199}
        self.current_time = 0
        self.interpolation = 'normal'
        self.bad_keys = False
        self.bad_modifier = False
        self.bad_export = False
        self.layout = {'cut_index': 1, 'animation_policy': animation.ANIMATION_POLICY,
            'reference_shot': self.shot, 'samples': animation.measured_scaling_samples(self.shot),
            'output_size': [1920, 1080]}

    async def call(self, tool, action, params):
        key = (params.get('tool_name'), params.get('input_name'))
        if action == 'get_frame_range':
            return copy.deepcopy(self.frame_range)
        if action == 'add_keyframe':
            # Resolve stores fractional Fusion key times at four decimal
            # places, as read on the retained real App failure.
            params = {**params, 'time': round(params['time'], 4)}
            if key not in self.keys:
                self.keys[key] = [{'time': self.current_time, 'value': self.native.values[key]}]
            self.keys[key][:] = [row for row in self.keys[key] if row['time'] != params['time']]
            self.keys[key].append({'time': params['time'], 'value': params['value']})
            self.keys[key].sort(key=lambda row: row['time'])
            name = '.'.join(key) + 'Spline'
            self.modifiers[name] = {'name': name, 'type': 'Expression' if self.bad_modifier else 'BezierSpline'}
            node = self.native.nodes[key[0]]
            node['inputs'][:] = [port for port in node['inputs'] if port['id'] != key[1]]
            node['inputs'].append({'id': key[1], 'connected_to': name})
            return {'success': True}
        if action == 'probe_fusion_tool':
            return {'found': True, 'tool': copy.deepcopy(self.modifiers[params['tool_name']])}
        if action == 'probe_fusion_comp':
            tools = copy.deepcopy(list(self.native.nodes.values()))
            return {'tools': tools, 'tool_count': len(tools), 'attrs': {'COMPN_CurrentTime': self.current_time}}
        if action == 'get_keyframes':
            rows = copy.deepcopy(self.keys.get(key, []))
            return {'keyframes': rows[:-1] if self.bad_keys else rows}
        if action == 'get_input' and key in self.keys:
            curve = self.keys[key]
            time = params.get('time', curve[0]['time'])
            if time <= curve[0]['time']: return {'value': curve[0]['value']}
            if time >= curve[-1]['time']: return {'value': curve[-1]['value']}
            a, b = next((a, b) for a, b in zip(curve, curve[1:]) if a['time'] <= time <= b['time'])
            ratio = (time - a['time']) / (b['time'] - a['time'])
            if self.interpolation == 'static': ratio = 1
            if self.interpolation == 'overshoot': ratio = 1.5
            if self.interpolation == 'deformed' and key[1] == 'Height': ratio = .3
            return {'value': a['value'] + (b['value'] - a['value']) * ratio}
        if action == 'export_comp':
            if not self.bad_export: Path(params['path']).write_text('Native test recovery comp')
            return {'success': not self.bad_export}
        return await self.native.call(tool, action, params)

    async def apply(self):
        self.records = []
        return await animation.apply_animated_layouts(self.call, self.advanced, [self.layout],
            [{'timeline_item_id': 'item', 'record_start_frame': 216000, 'record_end_frame': 216100}],
            lambda rows: self.records.append(copy.deepcopy(rows)), self.root)

    async def test_native_binding_midpoints_and_recovery_do_not_approve_picture(self):
        rows = await self.apply()
        row = rows[0]
        self.assertEqual(row['native_frame_range'], self.frame_range)
        self.assertEqual(row['source_binding'], {k: self.native.attrs[k] for k in animation.SOURCE_KEYS})
        self.assertEqual(row['source_dimensions'], [3840, 2160])
        self.assertEqual(row['modifier_anchor_time'], 0)
        self.assertEqual(len(row['spec']['keyframes']), 18)
        self.assertTrue(Path(row['recovery_comp_path']).is_file())
        self.assertEqual(row['status'], 'readback_verified_pending_picture_review')
        self.assertNotIn('visual_style_verified', row)
        await animation.verify_reference_layouts(self.call, rows)

    async def test_native_creation_anchor_at_first_frame_is_declared_not_ignored(self):
        self.current_time = self.frame_range['start']
        rows = await self.apply()
        self.assertEqual(len(rows[0]['spec']['keyframes']), 15)
        self.assertEqual([key['time'] for key in self.keys[('MontageInset', 'Size')]],
            [100, 124.75, 149.5, 174.25, 199])

    async def test_actual_analyzer_fractional_times_are_authored_at_native_precision(self):
        self.frame_range = {'start': 0, 'end': 269}
        self.shot.update(in_seconds=0, out_seconds=4.505)
        for frame, time in zip(self.shot['frames'], [1.126, 2.252, 3.379]):
            frame['time_seconds'] = time
        self.layout.update(reference_shot=self.shot, samples=animation.measured_scaling_samples(self.shot))
        rows = await animation.apply_animated_layouts(self.call, self.advanced, [self.layout],
            [{'timeline_item_id': 'item', 'record_start_frame': 216000, 'record_end_frame': 216270}],
            lambda _: None, self.root)
        expected_times = [0, 67.2351, 134.4701, 201.7649, 269]
        for tool, control in animation.ANIMATED_INPUTS:
            self.assertEqual([key['time'] for key in self.keys[(tool, control)]], expected_times)
            declared = [key['time'] for key in rows[0]['spec']['keyframes']
                        if key['tool'] == tool and key['input'] == control]
            self.assertEqual(declared, expected_times)
        # Quantization is authored before writing, never a tolerance at readback.
        self.keys[('MontageInset', 'Size')][1]['time'] += .0001
        with self.assertRaisesRegex(ValueError, 'key times'):
            await animation.verify_animated_layouts(self.call, rows)

    async def test_static_overshoot_and_independently_deforming_masks_are_rejected(self):
        for mode in ('static', 'overshoot', 'deformed'):
            self.native.setUp(); self.keys = {}; self.modifiers = {}; self.interpolation = mode
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                await self.apply()
            self.assertEqual(self.records[-1][0]['status'], 'started')

    async def test_changed_native_keys_modifier_source_or_time_are_not_accepted(self):
        rows = await self.apply()
        self.bad_keys = True
        with self.assertRaisesRegex(ValueError, 'key times'):
            await animation.verify_animated_layouts(self.call, rows)
        self.bad_keys = False
        self.frame_range['end'] += 1
        with self.assertRaisesRegex(ValueError, 'native timing'):
            await animation.verify_animated_layouts(self.call, rows)
        self.frame_range['end'] -= 1
        self.native.nodes['MediaIn1']['attrs']['TOOLI_Clip_TrimIn'] += 1
        with self.assertRaisesRegex(ValueError, 'source or trim'):
            await animation.verify_animated_layouts(self.call, rows)

    async def test_existing_comp_and_changed_preparation_fail_before_mutation(self):
        self.native.count = 1
        with self.assertRaisesRegex(ValueError, 'never overwritten'):
            await self.apply()
        self.assertFalse(any(action == 'add_comp' for _, action, _ in self.native.calls))
        self.native.count = 0
        self.layout['samples'][0]['shot_fraction'] = .1
        with self.assertRaisesRegex(ValueError, 'fresh measured'):
            await self.apply()
        self.assertFalse(any(action == 'add_comp' for _, action, _ in self.native.calls))

    async def test_wrong_modifier_or_failed_recovery_never_marks_completed(self):
        self.bad_modifier = True
        with self.assertRaisesRegex(ValueError, 'scalar modifier'):
            await self.apply()
        self.native.setUp(); self.keys = {}; self.modifiers = {}; self.bad_modifier = False
        self.bad_export = True
        with self.assertRaisesRegex(ValueError, 'recovery export'):
            await self.apply()
        self.assertEqual(self.records[-1][0]['status'], 'started')


if __name__ == '__main__':
    unittest.main()
