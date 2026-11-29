"""Joint speed/transition foundations, not App or rendered-pixel acceptance."""
import copy
from fractions import Fraction
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from scripts import openmontage_effects as effects
from scripts import openmontage_retime as retime
from scripts import openmontage_retime_native as native
from tests import test_openmontage_retime_readback as fixtures
from tests import test_openmontage_effects as effect_fixtures


class NativeHandleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = effect_fixtures.DissolveFixture()
        self.fixture.setUp()

    def curve(self, request=None):
        f = self.fixture
        return retime.compile_retimes(f.receipt, f.current, f.candidates, f.media, f.limits,
            [request or {'cut': 1, 'speed': .5}])[0]

    def test_half_speed_tail_uses_one_x_not_the_last_segment_slope(self):
        curve = self.curve()
        before = copy.deepcopy(curve)
        window = retime.native_handle_window(curve, 48, 240, 124, 130)
        self.assertEqual((window['source_start_frame'], window['source_end_frame']), (60, 66))
        self.assertEqual(window['last_source_position'], {'numerator': 65, 'denominator': 1})
        self.assertFalse(window['visual_speed_verified'])
        self.assertEqual(curve, before)

    def test_incoming_prefix_uses_native_origin_not_the_first_segment_speed(self):
        curve = self.curve()
        self.assertEqual(retime.native_source_position(curve, 48, 240, 94), 42)
        # Native In is in record frames. Its prefix slope need not be one x.
        self.assertEqual(retime.native_source_position(curve, 24, 240, 94), 36)
        self.assertEqual(retime.native_handle_window(curve, 24, 240, 94, 100)['source_end_frame'], 47)

    def test_piecewise_trim_and_both_handle_regions_share_the_same_exact_map(self):
        curve = self.curve({'cut': 1, 'points': [{'record_frame': 0, 'source_offset_frame': 0},
            {'record_frame': 12, 'source_offset_frame': 6}, {'record_frame': 24, 'source_offset_frame': 30}]})
        for record in range(100, 124):
            self.assertEqual(retime.native_source_position(curve, 48, 240, record),
                retime.mapped_source_position(curve, record))
        self.assertEqual(retime.native_source_position(curve, 48, 240, 124), 78)
        self.assertEqual(retime.native_source_position(curve, 48, 240, 129), 83)
        self.assertEqual(retime.native_source_position(curve, 48, 240, 99), 47)

    def test_mixed_ntsc_rates_keep_fractional_support_and_upper_neighbour(self):
        self.fixture.receipt['timeline_fps'] = 23.976
        self.fixture.media[0]['fps'] = '29.97'
        curve = self.curve({'cut': 1, 'speed': .51})
        window = retime.native_handle_window(curve, 48, 240, 124, 130)
        self.assertEqual(window['first_source_position'], {'numerator': 633, 'denominator': 10})
        self.assertEqual(window['last_source_position'], {'numerator': 1391, 'denominator': 20})
        self.assertEqual((window['source_start_frame'], window['source_end_frame']), (63, 71))
        self.assertTrue(window['boundary_interpolation_possible'])
        self.assertEqual(retime.native_source_position(curve, 48, 240, 99), 47)

    def test_no_origin_or_eof_clamping_or_normal_speed_fallback(self):
        curve = self.curve()
        for native_in, total, record in ((0, 240, 99), (48, 240, 51), (48, 66, 130)):
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, 'native speed map'):
                retime.native_source_position(curve, native_in, total, record)
        self.assertEqual(retime.native_source_position(curve, 48, 66, 129), 65)
        for start, end in ((124, 124), (124, 123), (True, 130)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                retime.native_handle_window(curve, 48, 240, start, end)


class CombinedNativeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.SpeedReadbackTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.effects = [f.fixture.effect]
        self.raw_probes = copy.deepcopy(f.probes)
        self.raw_probes.insert(1, {'item': {'id': 'native-transition', 'start': 118,
            'duration': 12, 'end': 130}, 'media': {'id': None}})
        root = ET.fromstring(f.xml)
        wrapper = root.find('./VideoTrackVec/Element/Sm2TiTrack/Items')
        wrapper.insert(1, ET.fromstring('<Element><Sm2TiTransition DbId="native-transition">'
            '<Start>118</Start><Duration>12</Duration><PrettyType>Cross Dissolve</PrettyType>'
            '<AlignmentType>2</AlignmentType></Sm2TiTransition></Element>'))
        self.xml = ET.tostring(root).decode()
        f.write(self.xml)

    def verify(self, effects_arg=True):
        f = self.fixture
        with patch.object(native, 'codec_maps', return_value=f.maps):
            return native.verify_retimed_sequence(f.fixture.root, f.fixture.target, f.current,
                self.raw_probes, f.receipt, f.fixture.candidates, f.sequence, f.curves,
                f.fixture.media, **({'effects': self.effects} if effects_arg else {}))

    def compiler_args(self, verified):
        f = self.fixture
        receipt = {**copy.deepcopy(f.receipt), 'timeline_items': [row['item'] for row in verified['clips']],
            'retime_variant': {'curves': copy.deepcopy(f.curves)}}
        candidates = copy.deepcopy(f.fixture.candidates)
        for candidate, row in zip(candidates, verified['clips'], strict=True):
            candidate.update(timeline_item_id=row['item']['id'], source_end_frame=row['source_end_frame'])
        return receipt, f.current, candidates, f.fixture.media, f.fixture.limits

    def test_verified_transition_is_classified_before_speed_map_projection(self):
        f = self.fixture
        before = copy.deepcopy((self.raw_probes, f.receipt, f.sequence, f.curves))
        archive = f.fixture.target.read_bytes()
        value = self.verify()
        self.assertEqual([row['item_index'] for row in value['clips']], [0, 2, 3])
        self.assertEqual(value['raw_timeline_items'], [row['item'] for row in self.raw_probes])
        self.assertEqual(value['transition_count'], 1)
        self.assertEqual(value['speed_map_count'], 1)
        self.assertFalse(value['visual_effect_verified'])
        self.assertFalse(value['visual_speed_verified'])
        self.assertEqual(value['clips'][0]['source_end_frame'], 78)
        self.assertEqual(f.fixture.target.read_bytes(), archive)
        self.assertEqual(before, (self.raw_probes, f.receipt, f.sequence, f.curves))
        with self.assertRaisesRegex(ValueError, 'single-layer clip sequence'):
            self.verify(effects_arg=False)

    def test_joint_validation_never_hides_unrequested_speed_or_wrong_sdk_end(self):
        f = self.fixture
        f.maps[1]['form'] = 'retimed'
        with self.assertRaisesRegex(ValueError, 'unrequested native speed map'):
            self.verify()
        f.maps[1]['form'] = 'identity'
        self.raw_probes[0]['source_end'] = 72
        with self.assertRaisesRegex(ValueError, 'SDK source ending'):
            self.verify()

    def test_missing_extra_unapproved_media_transition_or_source_changes_reject(self):
        f = self.fixture
        for xml in (self.xml.replace('Cross Dissolve', 'Dip To Color'),
            self.xml.replace('<AlignmentType>2', '<AlignmentType>1'),
            self.xml.replace('/local/2.mov', '/local/wrong.mov'),
            self.xml.replace('<In>48</In>', '<In>49</In>', 1),
            self.xml.replace('Sm2TiTransition', 'Sm2TiGenerator')):
            f.write(xml)
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                self.verify()
        f.write(self.xml)
        self.raw_probes[1]['media'] = {'id': 'not-a-transition'}
        with self.assertRaisesRegex(ValueError, 'requested effect'):
            self.verify()

    def test_speed_compiler_requires_actual_full_native_binding_and_preserves_inputs(self):
        verified = self.verify()
        args = self.compiler_args(verified)
        before = copy.deepcopy((args, verified))
        with self.assertRaisesRegex(ValueError, 'own native binding'):
            effects.compile_dissolves(*args, self.fixture.fixture.requests)
        compiled = effects.compile_dissolves(*args, self.fixture.fixture.requests, native_speed=verified)
        self.assertEqual(compiled[0]['left']['required_handle_frames'], 6)
        self.assertEqual(compiled[0]['left']['native_handle_window']['source_start_frame'], 78)
        self.assertEqual(compiled[0]['left']['native_handle_window']['source_end_frame'], 84)
        self.assertEqual(before, (args, verified))

    def test_stale_native_timeline_rates_source_support_or_map_binding_reject(self):
        verified = self.verify()
        args = self.compiler_args(verified)
        for target, key, value in ((verified, 'timeline_id', 'other'),
            (verified, 'timeline_fps', 30), (verified['clips'][0], 'source_frames', 239),
            (verified['clips'][2], 'source_fps', '30'), (verified['clips'][0], 'source_end_frame', 79),
            (verified, 'curves', [])):
            old = copy.deepcopy(target[key])
            target[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                effects.compile_dissolves(*args, self.fixture.fixture.requests, native_speed=verified)
            target[key] = old

    def test_indexed_handle_boundary_never_expands_to_physical_source_extent(self):
        verified = self.verify()
        args = self.compiler_args(verified)
        args[4]['clip:attempt:0']['end_seconds'] = Fraction(83, 24)
        with self.assertRaisesRegex(ValueError, 'insufficient indexed source handles'):
            effects.compile_dissolves(*args, self.fixture.fixture.requests, native_speed=verified)
        args[4]['clip:attempt:0']['end_seconds'] = Fraction(84, 24)
        self.assertEqual(effects.compile_dissolves(*args, self.fixture.fixture.requests,
            native_speed=verified)[0]['left']['required_handle_frames'], 6)

    def test_two_boundaries_keep_distinct_prefix_and_tail_windows_on_same_speed_clip(self):
        f = self.fixture
        curve = retime.compile_retimes(f.receipt, f.fixture.current, f.fixture.candidates,
            f.fixture.media, f.fixture.limits, [{'cut': 2, 'speed': .5}])[0]
        f.curves.append(curve)
        f.maps[1] = {'form': 'retimed', **retime.native_timemap_spec(curve, 48, 240)}
        self.raw_probes[2]['source_end'] = 60
        verified = self.verify()
        args = self.compiler_args(verified)
        requests = [{'after_cut': cut, 'kind': 'cross_dissolve', 'duration_frames': 12} for cut in (2, 1)]
        compiled = effects.compile_dissolves(*args, requests, native_speed=verified)
        incoming, outgoing = compiled[0]['right'], compiled[1]['left']
        self.assertEqual((incoming['native_handle_window']['source_start_frame'],
            incoming['native_handle_window']['source_end_frame']), (42, 48))
        self.assertEqual((outgoing['native_handle_window']['source_start_frame'],
            outgoing['native_handle_window']['source_end_frame']), (60, 66))
        self.assertIsNot(incoming['native_handle_window'], outgoing['native_handle_window'])


class NativeOriginExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = effect_fixtures.DissolveArchiveTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_mixed_rate_native_origin_is_not_replaced_with_sdk_source_frame(self):
        f = self.fixture
        candidates = copy.deepcopy(f.candidates)
        candidates[0]['source_start_frame'] = 60
        old = f.original.read_bytes()
        with self.assertRaisesRegex(ValueError, 'native source/range'):
            effects.select_exported_sequence(f.original, f.receipt, candidates)
        sequence = effects.select_exported_sequence(f.original, f.receipt, candidates, native_in_frames=[48] * 3)
        self.assertEqual(sequence['clips'][0]['source_start_frame'], 48)
        self.assertEqual(f.original.read_bytes(), old)
        f.write_native_timeline()
        timeline = effects.bind_exported_timeline(f.target, f.receipt, candidates, native_in_frames=[48] * 3)
        self.assertEqual(timeline['clips'][0]['source_start_frame'], 48)
        self.assertEqual(timeline['live_to_exported_item_ids']['item-0'], 'exported-0')
        for frames in ([48], [True, 48, 48], [48, -1, 48], [49, 48, 48]):
            with self.subTest(frames=frames), self.assertRaises(ValueError):
                effects.bind_exported_timeline(f.target, f.receipt, candidates, native_in_frames=frames)

