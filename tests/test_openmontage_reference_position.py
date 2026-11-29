"""Moving-inset geometry regressions, including the rejected source-space recipe."""
import copy
import json
from pathlib import Path
import subprocess
import unittest

from tests.test_openmontage_reference_animation import AnimationFixture
from tests.test_openmontage_reference_layout import compiled_graph
from scripts import openmontage_reference_position as position
from scripts.openmontage_reference_animation import measured_scaling_samples


def compiled(spec):
    calls = compiled_graph(spec)
    return calls[:-1] + [{'action': 'add_keyframe', 'params': {
        'tool_name': k['tool'], 'input_name': k['input'], 'time': k['time'],
        'value': k['value'], 'modifier': k['modifier']}} for k in spec['keyframes']] + calls[-1:]


class PositionTests(AnimationFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.shot = self.make_shot([(128, 176, 512, 464), (448, 176, 832, 464),
                                   (768, 176, 1152, 464)], 'moving')

    def spec(self, **kwargs):
        return position.position_spec(position.measured_position_samples(self.shot),
            (1920, 1080), (3840, 2160), [10, 20, 30], frame_range={'start': 0, 'end': 40}, **kwargs)

    def test_pixels_establish_positions_and_old_scaling_remains_strict(self):
        samples = position.measured_position_samples(self.shot)
        self.assertEqual([s['shot_fraction'] for s in samples], [.25, .5, .75])
        self.assertEqual([s['measured']['bounds'][0] for s in samples], [128, 448, 768])
        self.assertIsNone(measured_scaling_samples(self.shot))
        self.assertIsNone(position.measured_position_samples(self.make_shot()))
        self.assertIsNone(position.measured_position_samples(self.make_shot([(128,176,512,464)] * 3)))
        # Shape-changing motion needs a separate scale+position recipe.
        self.assertIsNone(position.measured_position_samples(self.make_shot(
            [(128,176,512,464), (448,160,832,480), (768,176,1152,464)])))

    def test_inset_stays_centered_in_source_space_and_moves_only_in_output_space(self):
        spec = self.spec()
        nodes = {n['name']: n for n in spec['nodes']}
        self.assertEqual(nodes['MontageInset']['inputs']['Center'], [.5,.5])
        # 384x288 reference content projected into 1920x1080 is 576x432;
        # covering that rectangle from a 3840x2160 source requires .2.
        self.assertEqual(nodes['MontageInset']['inputs']['Size'], .2)
        self.assertEqual(nodes['MontageWindow']['inputs']['Width'], .3)
        self.assertEqual(nodes['MontageWindow']['inputs']['Height'], .4)
        self.assertEqual({(k['tool'],k['input']) for k in spec['keyframes']},
                         {('MontageComposite','Center'), ('MontageWindow','Center')})
        for tool in ('MontageComposite','MontageWindow'):
            keys = [k for k in spec['keyframes'] if k['tool'] == tool]
            self.assertEqual([k['time'] for k in keys], [0,10,20,30,40])
            self.assertEqual([k['value'] for k in keys], [[.25,.5],[.25,.5],[.5,.5],[.75,.5],[.75,.5]])
            self.assertTrue(all(k['modifier'] == 'Path' for k in keys))

    def test_diagonal_and_reverse_motion_keep_three_observed_positions(self):
        self.shot = self.make_shot([(768,300,1152,588), (448,176,832,464), (128,40,512,328)], 'diagonal')
        spec = self.spec(modifier_anchor_time=15)
        keys = [k for k in spec['keyframes'] if k['tool'] == 'MontageComposite']
        self.assertEqual([k['time'] for k in keys], [0,10,15,20,30,40])
        self.assertEqual(keys[2]['value'], [.625,.413888888889])
        self.assertEqual(keys[3]['value'], [.5,.5])

    def test_offcenter_output_fit_binds_letterbox_offsets(self):
        spec = position.position_spec(position.measured_position_samples(self.shot),
            (1080,1920), (3840,2160), [10,20,30], frame_range={'start':0,'end':40})
        nodes = {n['name']:n for n in spec['nodes']}
        self.assertEqual(nodes['MontageInset']['inputs']['Center'], [.5,.5])
        self.assertAlmostEqual(nodes['MontageWindow']['inputs']['Height'], 243/1920)
        self.assertEqual([k['value'][1] for k in spec['keyframes']], [.5]*10)

    def test_compile_rejects_wrong_space_modifier_extra_missing_or_shifted_keys(self):
        spec = self.spec()
        position.validate_position_compiled(spec, compiled(spec))
        changes = [('modifier','BezierSpline'), ('tool','MontageInset'), ('value',[.6,.5]), ('time',20)]
        for field,value in changes:
            bad = copy.deepcopy(spec);bad['keyframes'][1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                position.validate_position_compiled(spec, compiled(bad), expected_spec=spec)
        calls = compiled(spec)
        for bad in [calls[:-2]+calls[-1:], calls[:-1]+[calls[-2]]+calls[-1:],
                    calls[:1]+[calls[-2]]+calls[1:-2]+calls[-1:]]:
            with self.assertRaises(ValueError):position.validate_position_compiled(spec,bad)
        bad = copy.deepcopy(spec)
        next(n for n in bad['nodes'] if n['name']=='MontageInset')['inputs']['Center']=[.375,.5]
        with self.assertRaises(ValueError):position.validate_position_compiled(bad,compiled(bad))

    def test_bad_times_quantization_collisions_and_nonfinite_points_fail(self):
        for times in [[10,10,30],[0,10,20],[10,20,40],[10,10.00001,30],[True,20,30],[10,float('nan'),30]]:
            with self.subTest(times=times),self.assertRaises(ValueError):
                position.position_spec(position.measured_position_samples(self.shot),(1920,1080),(3840,2160),
                                       times,frame_range={'start':0,'end':40})
        bad=copy.deepcopy(self.shot);bad['frames'][1]['index']=1
        with self.assertRaises(ValueError):position.measured_position_samples(bad)
        bad=copy.deepcopy(self.shot);bad['frames'][1]['time_seconds']=float('inf')
        with self.assertRaises(ValueError):position.measured_position_samples(bad)

    def test_existing_advanced_action_preserves_every_path_modifier(self):
        root=Path(__file__).resolve().parents[1]
        config=json.loads((root/'.claude/montage-mcp.json').read_text())
        program="""
import {readFileSync} from 'node:fs';
const r=JSON.parse(readFileSync(0,'utf8'));
const {fusionTool}=await import(r.module);
const result=await fusionTool.handler({action:'to_api_calls',args:{spec:r.spec}});
process.stdout.write(JSON.stringify(result.apiCalls));
"""
        spec=self.spec()
        result=subprocess.run([config['mcpServers']['davinci-resolve-advanced']['command'],'--input-type=module','-e',program],
            input=json.dumps({'module':str(root/'vendor/davinci-resolve-mcp/resolve-advanced/server/tools/fusion.mjs'),
                              'spec':spec}),text=True,capture_output=True,check=True)
        position.validate_position_compiled(spec,json.loads(result.stdout))

    async def test_opt_in_preparation_keeps_static_and_adds_only_fixed_size_position(self):
        static = self.make_shot([(128,176,512,464)] * 3, 'static')
        scaling = self.make_shot([(128,176,512,464), (128,140,640,524), (128,80,768,560)], 'scaling')
        target = self.image('target.png', size=(1920,1080))
        frames = [{'cut_index': index, 'path': str(target)} for index in range(1,4) for _ in range(3)]
        async def advanced(action, args, *, tool):
            self.assertEqual((action, tool), ('to_api_calls', 'fusion'))
            return {'apiCalls': compiled(args['spec']) if args['spec'].get('keyframes') else compiled_graph(args['spec'])}
        result = await position.prepare_reference_positions(advanced, self.root,
            {'detected_shots': [static, self.shot, scaling]}, frames, self.root)
        self.assertEqual(result['policy'], position.MIXED_POSITION_LAYOUT_POLICY)
        self.assertEqual([row['cut_index'] for row in result['layouts']], [1,2])
        self.assertNotIn('position_policy', result['layouts'][0])
        self.assertEqual(result['layouts'][1]['position_policy'], position.POSITION_POLICY)
        self.assertEqual([row['cut_index'] for row in result['skipped']], [3])

    def test_displacement_requires_exact_times_holds_and_two_matching_native_curves(self):
        spec = self.spec()
        keys = [{'time': time, 'value': value} for time, value in
                zip([0,10,20,30,40], [0,0,.5,1,1])]
        position.validate_displacement_curves(spec, [keys, copy.deepcopy(keys)])
        variants = []
        wrong_time = copy.deepcopy(keys); wrong_time[2]['time'] = 20.1; variants.append([wrong_time, keys])
        wrong_hold = copy.deepcopy(keys); wrong_hold[1]['value'] = .1; variants.append([wrong_hold, wrong_hold])
        mismatch = copy.deepcopy(keys); mismatch[2]['value'] = .6; variants.append([keys, mismatch])
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                position.validate_displacement_curves(spec, rows)

    def test_native_point_key_readback_accepts_numbered_xyz_but_keeps_exact_binding(self):
        expected = [{'time': time, 'value': value} for time,value in zip(
            [0, 67.2351, 134.4701, 201.7649, 269],
            [[.4375,.5],[.4375,.5],[.5,.5],[.5625,.5],[.5625,.5]])]
        actual = [{'time': row['time'], 'value': {'1': row['value'][0], '2': row['value'][1], '3': 0.0}}
                  for row in expected]
        self.assertTrue(position.point_keyframes_match(actual, expected))
        for change in [('time', 67.2352), ('x', .4376), ('missing_z', None), ('extra_key', None)]:
            bad = copy.deepcopy(actual)
            if change[0] == 'time': bad[1]['time'] = change[1]
            elif change[0] == 'x': bad[1]['value']['1'] = change[1]
            elif change[0] == 'missing_z': del bad[1]['value']['3']
            else: bad[1]['unexpected'] = True
            with self.subTest(change=change[0]):
                self.assertFalse(position.point_keyframes_match(bad, expected))

    def test_retained_native_export_proves_two_matching_path_point_sequences(self):
        root = Path(__file__).resolve().parents[1]
        comp = root / 'tests/fixtures/reference-position-restored-merge-point.comp'
        import hashlib,json
        provenance=json.loads(comp.with_suffix('.provenance.json').read_text())
        self.assertEqual(hashlib.sha256(comp.read_bytes()).hexdigest(),provenance['sha256'])
        bindings = {'MontageComposite.Center':'Path1', 'MontageWindow.Center':'Path2'}
        points = position.exported_path_points(comp, bindings)
        self.assertEqual(points['MontageComposite.Center'], [[-.2,0],[0,0],[.2,0]])
        self.assertEqual(points['MontageWindow.Center'], points['MontageComposite.Center'])
        spec = {'keyframes': [
            {'tool': tool, 'input': control, 'time': time, 'value': value, 'modifier':'Path'}
            for tool,control in position.POSITION_INPUTS
            for time,value in zip([0,134.5,269], [[.3,.5],[.5,.5],[.7,.5]])]}
        position.validate_exported_path_points(spec, comp, bindings)

    def test_native_export_keeps_held_endpoint_points_strictly_bound(self):
        comp = self.root / 'held-endpoints.comp'
        points = [[-.25,0],[-.25,0],[0,0],[.25,0],[.25,0]]
        tool = lambda name: f'''{name} = Path {{
            Inputs = {{
                PolyLine = Input {{ Value = Polyline {{ Points = {{
                    {chr(10).join(f'{{ X = {x}, Y = {y} }},' for x,y in points)}
                }} }} }}
            }}
        }}'''
        comp.write_text('Composition { Tools = {\n' + tool('Path1') + '\n' + tool('Path2') + '\n} }')
        bindings = {'MontageComposite.Center':'Path1', 'MontageWindow.Center':'Path2'}
        spec = {'keyframes': [
            {'tool': name, 'input': control, 'time': time, 'value': value, 'modifier':'Path'}
            for name,control in position.POSITION_INPUTS
            for time,value in zip([0,10,20,30,40], [[.25,.5],[.25,.5],[.5,.5],[.75,.5],[.75,.5]])]}
        position.validate_exported_path_points(spec, comp, bindings)
        shortened = copy.deepcopy(spec)
        shortened['keyframes'] = [key for key in shortened['keyframes'] if key['time'] != 10]
        with self.assertRaisesRegex(ValueError, 'point count'):
            position.validate_exported_path_points(shortened, comp, bindings)

    def playback_fixture(self):
        spec = self.spec()
        curve = [key for key in spec['keyframes'] if key['tool'] == 'MontageComposite']
        boxes = []
        for frame in range(41):
            left, right = next((a, b) for a, b in zip(curve, curve[1:])
                               if a['time'] <= frame <= b['time'])
            fraction = (frame - left['time']) / (right['time'] - left['time'])
            center = [a + (b - a) * fraction for a, b in zip(left['value'], right['value'])]
            pixel = [round(center[0] * 1920), round(center[1] * 1080)]
            boxes.append([pixel[0] - 288, pixel[1] - 216,
                          pixel[0] + 288, pixel[1] + 216])
        layout = {'cut_index': 1, 'position_policy': position.POSITION_POLICY,
                  'output_size': [1920, 1080], 'duration_frames': 41,
                  'native_frame_range': {'start': 0, 'end': 40}, 'spec': spec}
        return [layout], boxes

    def test_every_decoded_position_frame_is_bound_to_native_samples_and_fixed_geometry(self):
        layouts, boxes = self.playback_fixture()
        report = position.validate_position_playback_bounds(
            layouts, boxes, (1920, 1080), max_step_pixels=50)
        self.assertEqual(report['status'], 'verified')
        self.assertEqual(report['frames_checked'], 41)
        self.assertEqual(report['segments'][0]['sample_frames'], [0, 10, 20, 30, 40])
        self.assertEqual(report['segments'][0]['width_range'], [576, 576])
        self.assertFalse(report['claims']['reference_trajectory_or_easing_reconstructed'])

    def test_position_playback_rejects_missing_clipped_drifting_reversed_or_jumping_frames(self):
        layouts, boxes = self.playback_fixture()
        changes = {}
        changes['missing'] = boxes[:-1]
        clipped = copy.deepcopy(boxes); clipped[5][0] = 0; changes['clipped'] = clipped
        drifting = copy.deepcopy(boxes); drifting[5][2] += 20; changes['drifting'] = drifting
        empty = copy.deepcopy(boxes); empty[5] = []; changes['empty'] = empty
        jumping = copy.deepcopy(boxes); jumping[15] = [700,324,1276,756]; changes['jumping'] = jumping
        reversed_sample = copy.deepcopy(boxes); reversed_sample[40] = boxes[0]; changes['reversed'] = reversed_sample
        for name, bad in changes.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                position.validate_position_playback_bounds(
                    layouts, bad, (1920, 1080), max_step_pixels=50)

    def test_position_playback_rejects_changed_policy_range_mask_or_cut_order(self):
        layouts, boxes = self.playback_fixture()
        variants = []
        for field, value in [('position_policy', 'old_source_space'),
                             ('cut_index', 0), ('output_size', [1080, 1920]),
                             ('native_frame_range', {'start': 0, 'end': 41})]:
            bad = copy.deepcopy(layouts); bad[0][field] = value; variants.append(bad)
        bad = copy.deepcopy(layouts)
        next(key for key in bad[0]['spec']['keyframes']
             if key['tool'] == 'MontageWindow')['value'] = [.3, .5]
        variants.append(bad)
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                position.validate_position_playback_bounds(
                    rows, boxes, (1920, 1080), max_step_pixels=50)

