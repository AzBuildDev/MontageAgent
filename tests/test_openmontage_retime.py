"""Speed preparation math; fixtures do not establish native import or visuals."""
import copy
import unittest
from scripts import openmontage_retime as retime
from tests import test_openmontage_effects as fixtures


class SpeedCurveTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DissolveFixture()
        self.fixture.setUp()
        self.requests = [{"cut": 1, "speed": 0.5}]

    def compile(self):
        f = self.fixture
        return retime.compile_retimes(f.receipt, f.current, f.candidates, f.media, f.limits, self.requests)

    def test_half_speed_preserves_record_bounds_origin_and_parent(self):
        f = self.fixture
        before = copy.deepcopy((f.receipt, f.current, f.candidates, f.media, f.limits, self.requests))
        row = self.compile()[0]
        self.assertEqual((row["record_start_frame"], row["record_end_frame"]), (100, 124))
        self.assertEqual((row["source_start_frame"], row["source_end_frame"]), (48, 60))
        self.assertEqual(row["keyframes"], [{"recordSec": 1.0, "sourceSec": 0.5}])
        self.assertEqual([retime.mapped_source_frame(row, frame) for frame in (100, 112, 123)], [48, 54, 59])
        self.assertFalse(row["native_import_verified"])
        self.assertFalse(row["native_source_origin_verified"])
        self.assertFalse(row["visual_speed_verified"])
        self.assertEqual(before, (f.receipt, f.current, f.candidates, f.media, f.limits, self.requests))

    def test_piecewise_curve_retains_each_segment_and_boundary(self):
        self.requests = [{"cut": 1, "points": [{"record_frame": 0, "source_offset_frame": 0},
            {"record_frame": 12, "source_offset_frame": 6}, {"record_frame": 24, "source_offset_frame": 30}]}]
        row = self.compile()[0]
        self.assertEqual(row["segment_speeds"], [0.5, 2.0])
        self.assertEqual(row["source_end_frame"], 78)
        self.assertEqual([retime.mapped_source_frame(row, frame) for frame in (111, 112, 123)], [53, 54, 76])
        self.assertEqual(len(row["keyframes"]), 2)

    def test_mixed_ntsc_rates_use_exact_rationals_and_fractional_endpoint(self):
        self.fixture.receipt["timeline_fps"] = 23.976
        self.fixture.media[0]["fps"] = "29.97"
        row = self.compile()[0]
        self.assertEqual(row["timeline_rate"], {"numerator": 24000, "denominator": 1001})
        self.assertEqual(row["source_rate"], {"numerator": 30000, "denominator": 1001})
        self.assertEqual(row["source_end_frame"], 63)
        self.requests[0]["speed"] = 0.51
        row = self.compile()[0]
        self.assertEqual(row["source_endpoint_frame"], {"numerator": 633, "denominator": 10})
        self.assertEqual(row["source_end_frame"], 64)

    def test_fast_curve_cannot_escape_index_to_use_whole_media(self):
        self.requests[0]["speed"] = 3
        with self.assertRaisesRegex(ValueError, "indexed source range"):
            self.compile()
        self.requests[0]["speed"] = 2
        row = self.compile()[0]
        self.assertEqual(row["source_end_frame"], row["allowed_end_frame"])
        self.assertLess(retime.mapped_source_frame(row, 123), row["allowed_end_frame"])

    def test_requests_reject_nonfinite_zero_reverse_boolean_noop_extra_or_duplicate(self):
        cases = [[], *[[{"cut": 1, "speed": v}] for v in (float('nan'), float('inf'), 0, -1, True, 1)],
            [{"cut": True, "speed": 0.5}], [{"cut": 4, "speed": 0.5}],
            [{"cut": 1, "speed": 0.5, "points": []}], [self.requests[0], self.requests[0]]]
        for requests in cases:
            with self.subTest(requests=requests), self.assertRaises(ValueError):
                self.requests = requests
                self.compile()

    def test_points_reject_missing_start_end_reverse_freeze_or_duplicate_record(self):
        for pairs in ([(1, 0), (24, 12)], [(0, 0), (23, 12)], [(0, 1), (24, 12)],
                      [(0, 0), (12, 0), (24, 12)], [(0, 0), (12, 6), (12, 8), (24, 12)],
                      [(0, 0), (12, 12), (24, 6)]):
            self.requests = [{"cut": 1, "points": [{"record_frame": r, "source_offset_frame": s} for r, s in pairs]}]
            with self.subTest(points=pairs), self.assertRaises(ValueError):
                self.compile()

    def test_source_identity_cut_gap_and_ending_changes_reject(self):
        f = self.fixture
        for row, key, value in ((f.media[0], "file_path", "/other.mov"),
            (f.candidates[0], "timeline_item_id", "other"), (f.current, "end_frame", 173),
            (f.items[1], "start", 125), (f.limits['clip:attempt:0'], "source_sha256", "changed"),
            (f.media[0], "fps", "nan")):
            original = row[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                row[key] = value
                self.compile()
            row[key] = original

    def test_unselected_out_of_range_source_is_not_hidden_by_valid_request(self):
        self.fixture.candidates[2]["source_end_frame"] = 200
        with self.assertRaisesRegex(ValueError, "indexed range"):
            self.compile()

    def test_record_endpoint_is_exclusive_and_existing_effects_are_not_silently_removed(self):
        row = self.compile()[0]
        for frame in (99, 124, True):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                retime.mapped_source_frame(row, frame)
        self.fixture.receipt['effects_variant'] = {'effects': ['keep']}
        with self.assertRaisesRegex(ValueError, "existing effects"):
            self.compile()
