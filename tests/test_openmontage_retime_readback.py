"""Native speed readback/capture boundaries; synthetic stills are not pixels."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile
from scripts import openmontage_retime as retime
from scripts import openmontage_retime_native as native
from tests import test_openmontage_effects as fixtures


class SpeedReadbackTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DissolveArchiveTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.receipt = copy.deepcopy(f.receipt)
        self.current = {**f.current, 'id': 'new-timeline'}
        self.sequence = {**copy.deepcopy(f.sequence),
            'live_to_exported_item_ids': {row['id']: row['id'] for row in f.items}}
        self.curves = retime.compile_retimes(f.receipt, f.current, f.candidates, f.media, f.limits,
            [{'cut': 1, 'points': [{'record_frame': 0, 'source_offset_frame': 0},
                {'record_frame': 12, 'source_offset_frame': 6}, {'record_frame': 24, 'source_offset_frame': 30}]}])
        self.spec = retime.native_timemap_spec(self.curves[0], 48, 240)
        self.maps = [{'form': 'retimed', **self.spec},
            *[{'form': 'identity', 'type': 2, 'seconds': [239/24]} for _ in range(2)]]
        self.probes = [{'item': {**item, 'id': 'new-' + item['id']},
            'media': {'id': candidate['media_pool_item_id']}, 'source_start': 48,
            'source_end': 78 if index == 0 else 72}
            for index, (item, candidate) in enumerate(zip(f.items, f.candidates))]
        self.xml = f.xml
        for item in f.items:
            self.xml = self.xml.replace('DbId="' + item['id'] + '"', 'DbId="new-' + item['id'] + '"')
        self.xml = self.xml.replace('<EffectFiltersBA>', '<MediaTimemapBA>test-map</MediaTimemapBA><EffectFiltersBA>')
        self.write()

    def write(self, xml=None, extra=False):
        f = self.fixture
        with ZipFile(f.target, 'w') as archive:
            archive.writestr(self.sequence['entry'], xml or self.xml)
            if extra:
                archive.writestr('SeqContainer/duplicate.xml', xml or self.xml)

    def verify(self):
        f = self.fixture
        with patch.object(native, 'codec_maps', return_value=self.maps):
            return native.verify_retimed_sequence(f.root, f.target, self.current, self.probes,
                self.receipt, f.candidates, self.sequence, self.curves, f.media)

    def test_piecewise_samples_bind_each_segment_boundary_and_fractional_position(self):
        checked = self.verify()
        samples = checked['clips'][0]['frames']
        self.assertEqual([row['record_frame'] for row in samples], [100, 106, 111, 112, 113, 118, 123])
        self.assertEqual([row['predicted_source_frame'] for row in samples], [48, 51, 53, 54, 56, 66, 76])
        self.assertEqual(samples[2]['predicted_source_position'], {'numerator': 107, 'denominator': 2})
        self.assertTrue(samples[2]['source_interpolation_possible'])
        self.assertFalse(checked['visual_speed_verified'])
        self.assertFalse(checked['source_origin_pixel_verified'])
        self.assertFalse(checked['clips'][1]['retimed'])
        self.assertEqual(checked['clips'][1]['frames'], [])

    def test_native_music_duplicate_checks_maps_against_unchanged_authoring_basis_and_new_review_ids(self):
        from scripts.openmontage_revision import rebound_retime
        from scripts.openmontage_retime_job import review_candidates
        verified = self.verify()
        candidates = review_candidates(verified, self.fixture.candidates, self.curves)
        old_items = [row['item'] for row in self.probes]
        speed = {'basis_receipt': self.receipt, 'basis_candidates': self.fixture.candidates,
            'exported_sequence': self.sequence, 'curves': self.curves,
            'review_candidates': candidates, 'grade_readback': [{'id': row['id'], 'grade': 'opaque'} for row in old_items]}
        copied_items = [{**item, 'id': 'music-' + item['id']} for item in old_items]
        copied = rebound_retime(speed, old_items, copied_items,
            {'parent_job_id': 'speed-parent', 'receipt_path': 'music-copy.json'})
        for old, new in zip(old_items, copied_items, strict=True):
            self.xml = self.xml.replace('DbId="' + old['id'] + '"', 'DbId="' + new['id'] + '"')
        self.probes = [{**probe, 'item': item} for probe, item in zip(self.probes, copied_items, strict=True)]
        self.current['id'] = 'music-copy'
        self.write()
        verified_copy = self.verify()
        self.assertEqual(review_candidates(verified_copy, copied['basis_candidates'], copied['curves']), copied['review_candidates'])
        self.assertEqual(copied['curves'], self.curves)
        self.assertFalse(verified_copy['visual_speed_verified'])
        self.probes[0]['source_end'] = 72
        with self.assertRaisesRegex(ValueError, 'SDK source ending'):
            self.verify()

    def test_source_end_must_come_from_exact_sdk_range_not_normal_duration(self):
        for index, end in ((0, 72), (0, 77), (0, 79), (1, 71), (2, 73)):
            before = self.probes[index]['source_end']
            self.probes[index]['source_end'] = end
            with self.subTest(index=index, end=end), self.assertRaisesRegex(ValueError, 'SDK source ending'):
                self.verify()
            self.probes[index]['source_end'] = before

    def test_source_start_readback_has_no_one_frame_tolerance(self):
        for index in (0, 1, 2):
            for start in (47, 49):
                self.probes[index]['source_start'] = start
                with self.subTest(index=index, start=start), self.assertRaisesRegex(ValueError, 'binding changed'):
                    self.verify()
            self.probes[index]['source_start'] = 48

    def test_selected_and_unselected_media_paths_origins_and_cuts_are_bound(self):
        for xml in (self.xml.replace('<In>48</In>', '<In>49</In>', 1),
            self.xml.replace('/local/2.mov', '/local/wrong.mov'),
            self.xml.replace('<Start>124</Start>', '<Start>125</Start>'),
            self.xml.replace('<Duration>24</Duration>', '<Duration>23</Duration>', 1)):
            self.write(xml)
            with self.subTest(xml=xml), self.assertRaisesRegex(ValueError, 'binding changed'):
                self.verify()
        self.write()
        self.probes[2]['media']['id'] = 'wrong-media'
        with self.assertRaisesRegex(ValueError, 'binding changed'):
            self.verify()

    def test_native_curve_and_unrequested_speed_cannot_change(self):
        for index, key, value in ((0, 'recordDurationSec', 2.0), (0, 'keyframes', []),
            (0, 'sourceDurationSec', 0), (1, 'form', 'retimed'), (2, 'seconds', [0])):
            old = self.maps[index][key]
            self.maps[index][key] = value
            with self.subTest(index=index, key=key), self.assertRaisesRegex(ValueError, 'speed map'):
                self.verify()
            self.maps[index][key] = old

    def test_duplicate_missing_extra_generator_layer_or_export_cloned_ids_reject(self):
        self.write(extra=True)
        with self.assertRaisesRegex(ValueError, 'uniquely bind'):
            self.verify()
        for xml in (self.xml.replace('DbId="new-item-', 'DbId="export-clone-'),
            self.xml.replace('</Sm2TiVideoClip></Element>', '</Sm2TiVideoClip><Sm2TiGenerator/></Element>', 1),
            self.xml.replace('Sm2SequenceContainer', 'WrongContainer'),
            self.xml.replace('</VideoTrackVec>', '<Element><Sm2TiTrack/></Element></VideoTrackVec>')):
            self.write(xml)
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                self.verify()

    def test_stale_curve_rates_identity_and_allowed_source_range_reject(self):
        for key, value in (('timeline_rate', {'numerator': 30, 'denominator': 1}),
            ('source_rate', {'numerator': 30, 'denominator': 1}), ('source_sha256', 'changed'),
            ('timeline_item_id', 'wrong'), ('candidate_id', 'wrong'), ('allowed_end_frame', 77)):
            old = self.curves[0][key]
            self.curves[0][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'bound cut'):
                self.verify()
            self.curves[0][key] = old

    def test_ending_duplicates_and_missing_curves_reject(self):
        self.current['end_frame'] += 1
        with self.assertRaisesRegex(ValueError, 'ending changed'):
            self.verify()
        self.current['end_frame'] -= 1
        for curves in ([], self.curves * 2):
            old = self.curves
            self.curves = curves
            with self.assertRaisesRegex(ValueError, 'requested cuts'):
                self.verify()
            self.curves = old


class SpeedCaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / 'frames'
        self.current = {'id': 'ramp', 'start_frame': 100, 'end_frame': 124}
        f = fixtures.DissolveFixture()
        f.setUp()
        curve = retime.compile_retimes(f.receipt, f.current, f.candidates, f.media, f.limits,
            [{'cut': 1, 'speed': 0.5}])[0]
        self.item = copy.deepcopy(f.items[0])
        self.checked = {'status': 'native_speed_structure_verified', 'timeline_id': 'ramp', 'timeline_fps': 24,
            'clips': [{'cut': 1, 'item': self.item, 'retimed': True, 'media_pool_item_id': 'media-0',
                'frames': retime.speed_review_frames(curve)}]}
        self.page, self.tc = 'deliver', '00:00:04:04'
        self.wrong_item = self.failed_export = self.changed_layout = self.drop_frame = False
        self.calls = []

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == 'get_setting':
            return {'settings': '24'}
        if action == 'get_current':
            return copy.deepcopy(self.current)
        if action == 'get_items':
            return {'items': [] if self.changed_layout else [copy.deepcopy(self.item)]}
        if action == 'get_current_timecode':
            return {'timecode': self.tc.replace(':', ';') if self.drop_frame else self.tc}
        if action == 'set_current_timecode':
            self.tc = params['timecode']
            return {'success': True}
        if action == 'get_page':
            return {'page': self.page}
        if action == 'open_page':
            self.page = params['page']
            return {'success': True}
        if action == 'get_current_video_item':
            return {'id': 'wrong' if self.wrong_item else self.item['id']}
        if action == 'export_frame_as_still':
            if self.failed_export:
                return {'success': False}
            Path(params['path']).write_bytes(b'synthetic still, not pixel evidence')
            return {'success': True}
        self.fail('unexpected operation ' + action)

    async def capture(self, fps=24):
        return await native.capture_retime_frames(self.call, self.current, self.checked, fps, self.output)

    async def test_capture_records_predicted_fractional_position_without_claiming_source_pixels(self):
        frames = await self.capture()
        self.assertEqual([row['record_frame'] for row in frames], [100, 112, 123])
        self.assertTrue(frames[-1]['source_interpolation_possible'])
        self.assertTrue(all(row['source'] == 'resolve_native_retime' and not row['visual_speed_verified'] for row in frames))
        self.assertEqual((self.page, self.tc), ('deliver', '00:00:04:04'))
        self.assertFalse(any(action == 'candidate_review_capture' for _, action, _ in self.calls))

    async def test_wrong_item_is_not_exported_and_transient_context_restored(self):
        self.wrong_item = True
        with self.assertRaisesRegex(ValueError, 'item changed'):
            await self.capture()
        self.assertEqual((self.page, self.tc), ('deliver', '00:00:04:04'))
        self.assertFalse(any(action == 'export_frame_as_still' for _, action, _ in self.calls))

    async def test_failed_export_never_retries_and_keeps_attempt_directory(self):
        self.failed_export = True
        with self.assertRaisesRegex(ValueError, 'export failed'):
            await self.capture()
        self.assertEqual(sum(action == 'export_frame_as_still' for _, action, _ in self.calls), 1)
        self.assertEqual((self.page, self.tc), ('deliver', '00:00:04:04'))
        with self.assertRaises(FileExistsError):
            await self.capture()

    async def test_stale_layout_rate_or_timeline_reject_before_output(self):
        self.changed_layout = True
        with self.assertRaisesRegex(ValueError, 'layout changed'):
            await self.capture()
        self.changed_layout = False
        with self.assertRaisesRegex(ValueError, 'frame rate'):
            await self.capture(30)
        self.checked['timeline_id'] = 'other'
        with self.assertRaisesRegex(ValueError, 'timeline'):
            await self.capture()
        self.assertFalse(self.output.exists())

    async def test_drop_frame_stops_without_reinterpreting_timecode(self):
        self.drop_frame = True
        with self.assertRaisesRegex(ValueError, 'drop-frame'):
            await self.capture()
        self.assertFalse(self.output.exists())
