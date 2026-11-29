import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from scripts import openmontage_hdr_pq_measurement as hdr
from scripts.openmontage_hdr_calibration import pq_code, rec709_display_target, rec709_scene_target, slog3_code
from scripts.openmontage_hdr_technical import _managed_inputs
from scripts.openmontage_hdr_calibration import (
    SDR_SIGNALS, SLOG3_COLOUR_EXPOSURES, SLOG3_COLOUR_RAMPS, _evaluate_slog3_colour_ramps,
    _limited_yuv, _rec709_colour_target, _resembles_pq_signal_passthrough, _slog3_colour_patch,
)
from scripts.resolve_color_child_binding import _Files
from scripts.resolve_hdr_pq_review_backend import CLAIM_FILE, NAME, OfficialHDRPQReviewBackend, pq_review_state
from scripts.resolve_hdr_managed_creative import _hdr_nodes, _verify_hdr_style_parameters
from scripts.resolve_hdr_managed_review import _creative_terminal


class HDRPQMeasurementTests(unittest.TestCase):
    def test_unknown_creative_start_can_only_adopt_its_completed_job(self):
        exact = {'job_id': 'original', 'rendering': False,
                 'status': {'JobStatus': 'Complete', 'CompletionPercentage': 100}}
        self.assertTrue(_creative_terminal(exact, {'job_id': 'original'}))
        for status in ({**exact, 'job_id': 'different'}, {**exact, 'rendering': True},
                       {**exact, 'status': {'JobStatus': 'Ready', 'CompletionPercentage': 0}}):
            with self.subTest(status=status):
                self.assertFalse(_creative_terminal(status, {'job_id': 'original'}))

    def test_pq_history_rebinds_only_a_remounted_device_with_exact_video_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            job = Path(temporary).resolve()
            journal = job / 'queue'
            output = journal / 'media' / NAME
            output.parent.mkdir(parents=True)
            output.write_bytes(b'closed PQ test movie')
            output.chmod(0o666)
            (job / CLAIM_FILE).write_text(json.dumps({'journal_directory': str(journal),
                'plan_sha256': 'plan', 'output_path': str(output), 'timeline_id': 'test'}))
            identity = list(_Files.stamp(output.lstat()))
            identity[0] += 1
            measurement = {'status': 'hdr_pq_review_measured', 'plan_sha256': 'plan', 'timeline_id': 'test',
                'output_path': str(output), 'reference_white_verified': False, 'output_identity': identity,
                'output_sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
                'samples': [{'pixels_above_1000_nits': 0}]}
            receipt = journal / 'business-result.json'
            receipt.write_text(json.dumps(measurement))
            self.assertEqual(pq_review_state(job, 'plan')['hdr_pq_review_status'], measurement['status'])
            receipt.write_text(json.dumps({**measurement, 'output_sha256': '0' * 64}))
            with self.assertRaisesRegex(ValueError, 'checksum'):
                pq_review_state(job, 'plan')
            identity[1] += 1
            receipt.write_text(json.dumps(measurement))
            with self.assertRaisesRegex(ValueError, 'beyond a remount'):
                pq_review_state(job, 'plan')

    def test_hdr_creative_palette_converts_ui_saturation_to_native_ratio(self):
        decision={'palette':'cool_subtle','density':'neutral','saturation':'slightly_muted','black_point':'slightly_lift',
                  'reason':'Keep the snow neutral and preserve the warm lights.'}
        nodes=_hdr_nodes(decision)
        self.assertEqual(nodes[0]['params']['saturation'],48)
        palette={'params':{'saturation':.96,'lift':{'master':.001},'offset':{'r':-.0015,'g':0.,'b':.0015}}}
        density={'params':{'hdrZones':[{'name':'Global','exposure':-.04,'saturation':1.}]}}
        _verify_hdr_style_parameters([{},palette,density],nodes)
        palette['params']['saturation']=.0192
        with self.assertRaisesRegex(ValueError,'native units'):
            _verify_hdr_style_parameters([{},palette,density],nodes)

    def test_rec709_scene_recipe_preserves_input_identity_and_has_its_own_midtones(self):
        self.assertEqual(rec709_scene_target(1023),203)
        self.assertAlmostEqual(rec709_scene_target(512),52.79,places=2)
        self.assertLess(rec709_display_target(502),rec709_scene_target(512))
        basis={'cuts':[{'cut_index':1,'profile':'tagged_rec709','source_path':'/sample',
                        'source_fingerprint':{},'media_pool_item_id':'unique'}]}
        source={'sources':[{'cut_indices':[1],'evidence':{'native':{
            'Input Color Space':'Rec.709 (Scene)','Input Gamma':'Rec.709'}}}]}
        self.assertEqual(_managed_inputs(basis,source)[0]['recipe'],'rec709_scene')
        source['sources'][0]['evidence']['native']={}
        self.assertIsNone(_managed_inputs(basis,source)[0]['recipe'])

    def test_slog3_neutral_patch_codes_match_both_carriers(self):
        for full_range in (False,True):
            self.assertEqual(_slog3_colour_patch((1,1,1),.18,full_range=full_range), (420,512,512))

    def test_slog3_colour_gates_detect_clipped_channels_flattening_and_hue_shifts(self):
        rows=[]
        for name in SLOG3_COLOUR_RAMPS:
            for level,step in zip(SLOG3_COLOUR_EXPOSURES,(1,2,3),strict=True):
                rgb=(30*step,60*step,100*step)
                rows.append({'ramp':name,'peak_scene_reflectance':level,'control_rgb_nits':rgb,
                             'adjusted_rgb_nits':rgb,'luminance_nits':55*step,'peak_channel_nits':max(rgb)})
        self.assertTrue(_evaluate_slog3_colour_ramps(rows)['colour_response_verified'])
        rows[2].update(adjusted_rgb_nits=(1010,60,10),luminance_nits=rows[1]['luminance_nits'],
                       peak_channel_nits=1010)
        failed=_evaluate_slog3_colour_ramps(rows)
        self.assertFalse(failed['rgb_peak_bounded'])
        self.assertFalse(failed['luminance_steps_distinct'])
        self.assertFalse(failed['hue_within_tolerance'])

    def test_rec709_colour_reference_keeps_neutral_white_and_maps_red_primaries(self):
        np.testing.assert_allclose(_rec709_colour_target((940,512,512)), [203]*3, atol=1e-4)
        red=_rec709_colour_target(_limited_yuv((1,0,0),.2126,.0722))
        np.testing.assert_allclose(red, [127.36,14.03,3.33], atol=.3)

    def test_calibration_recognizes_pq_passthrough_without_confusing_it_with_mapped_white(self):
        codes=[round(64+876*value) for value in SDR_SIGNALS]
        rows=[{'input_code':code,'rendered_nits':float(hdr.pq_eotf((code-64)/876))*.994}
              for code in codes]
        self.assertTrue(_resembles_pq_signal_passthrough(rows))
        self.assertFalse(_resembles_pq_signal_passthrough(rows[:-1]))
        corrected=[{'input_code':code,'rendered_nits':rec709_display_target(code)} for code in codes]
        self.assertFalse(_resembles_pq_signal_passthrough(corrected))

    def test_slog3_chart_matches_sony_reference_codes(self):
        self.assertEqual([slog3_code(value) for value in (0, .18, .90)], [95, 420, 598])
        self.assertEqual(slog3_code(18.6), 941)
        with self.assertRaises(ValueError):
            slog3_code(-.01)

    def test_calibration_targets_distinguish_reference_white_from_peak(self):
        self.assertAlmostEqual(float(hdr.pq_eotf(pq_code(203))),203,places=5)
        self.assertAlmostEqual(float(hdr.pq_eotf(pq_code(1000))),1000,places=5)
        self.assertEqual(rec709_display_target(940),203)
        self.assertAlmostEqual(rec709_display_target(502),38.46,places=2)
        with self.assertRaises(ValueError):
            rec709_display_target(1023)

    def test_st2084_reference_points_decode_to_absolute_nits(self):
        values=hdr.pq_eotf(np.array([0,.50807842,.58068888,.75182710,1.]))
        np.testing.assert_allclose(values,[0,100,203,1000,10000],rtol=.00001,atol=.001)

    def test_luminance_is_derived_from_linear_rec2020_rgb(self):
        rgb=np.array([0,0,round(.75182710*65535)],dtype='<u2')
        with patch.object(hdr,'WIDTH',1),patch.object(hdr,'HEIGHT',1):
            measured=hdr._measure_frame(rgb.tobytes())
        self.assertAlmostEqual(measured['peak_nits'],262.7,places=1)
        self.assertEqual(measured['pixels_above_1000_nits'],0)
        self.assertAlmostEqual(measured['peak_channel_nits'],1000,delta=.2)
        red=np.array([0,0,round(.8*65535)],dtype='<u2')
        channel=hdr._measure_frame(red.tobytes(),(1,1))
        self.assertEqual(channel['pixels_above_1000_nits'],0)
        self.assertEqual(channel['pixels_with_channel_above_1000_nits'],1)

    def test_pq_review_accepts_only_the_observed_exclusive_end_clamp(self):
        backend=OfficialHDRPQReviewBackend.__new__(OfficialHDRPQReviewBackend)
        backend.parameters={'end':218699,'fps':59.94}
        before={'view':{'page':'edit','timecode':'01:00:44:59'}}
        backend._check_create_view(before,{'view':{'page':'edit','timecode':'01:00:44:58'}})
        for after in ({'page':'edit','timecode':'01:00:44:57'}, {'page':'deliver','timecode':'01:00:44:58'}):
            with self.assertRaisesRegex(ValueError,'exact end-frame clamp'):
                backend._check_create_view(before,{'view':after})
