"""A stable exact source clock must not inherit volatile getter projections."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from fractions import Fraction
from unittest.mock import AsyncMock, patch

from scripts import openmontage_preview as preview
from scripts.openmontage_preview import same_picture_candidates, require_exact_capture_clock


def candidate(start, end, raw_start, raw_end, right, duration):
    clock = {"format": "openmontage-local-source-clock-1", "source_rate": "60000/1001",
             "timeline_rate": "60000/1001", "source_start": str(start), "source_end": str(end),
             "requested_source_end": end,
             "native_getter_projection": {"timeline_item_id": "item", "source_start": raw_start,
                                          "source_end": raw_end, "right_offset": right}}
    projected_end = raw_end + int(raw_end == raw_start + duration - 1 and right == 0 and raw_end + 1 == end)
    return {"candidate_id": "preview-cut-1", "timeline_item_id": "item", "track_index": 1,
            "item_index": 0, "media_pool_item_id": "media", "record_start_frame": 100,
            "record_end_frame": 100 + duration, "source_start_frame": raw_start,
            "source_end_frame": projected_end, "source_clock": clock,
            "frames": [{"index": i, "record_frame": 100 + offset,
                        "expected_source_frame": raw_start + (2 * offset * (projected_end - raw_start) + duration) // (2 * duration),
                        "source_time_seconds": (raw_start + (2 * offset * (projected_end - raw_start) + duration) // (2 * duration)) / 59.94}
                       for i, offset in enumerate((0, duration // 2, duration - 1), 1)]}


class PictureClockStabilityTests(unittest.TestCase):
    def test_single_endpoint_and_eof_projection_changes_preserve_exact_basis(self):
        for before, after in [(candidate(600, 900, 599, 900, 780, 300), candidate(600, 900, 600, 900, 780, 300)),
                              (candidate(0, 270, 0, 269, 0, 270), candidate(0, 270, 0, 268, 0, 270))]:
            with self.subTest(start=before["source_clock"]["source_start"]):
                self.assertNotEqual(before, after)
                frozen = copy.deepcopy((before, after))
                self.assertTrue(same_picture_candidates([before], [after]))
                self.assertEqual((before, after), frozen)

    def test_exact_range_rate_layout_identity_and_sample_changes_are_not_ignored(self):
        before = candidate(600, 900, 599, 900, 780, 300)
        after = candidate(600, 900, 600, 900, 780, 300)
        mutations = [lambda x: x["source_clock"].update(source_start="601", source_end="901"),
                     lambda x: x["source_clock"].update(source_rate="60"),
                     lambda x: x.update(record_end_frame=399),
                     lambda x: x.update(media_pool_item_id="other"),
                     lambda x: x["frames"][1].update(record_frame=251),
                     lambda x: x["frames"][1].update(expected_source_frame=749),
                     lambda x: x["source_clock"]["native_getter_projection"].update(timeline_item_id="other")]
        for mutate in mutations:
            changed = copy.deepcopy(after); mutate(changed)
            self.assertFalse(same_picture_candidates([before], [changed]))
        missing = copy.deepcopy(after); missing.pop("source_clock")
        self.assertFalse(same_picture_candidates([before], [missing]))

    def test_legacy_integer_capture_stays_strict(self):
        before = candidate(0, 270, 0, 269, 0, 270); before.pop("source_clock")
        after = copy.deepcopy(before); after["source_end_frame"] -= 1
        self.assertFalse(same_picture_candidates([before], [after]))

    def test_capture_requires_every_exact_record_to_source_binding(self):
        row = candidate(600, 900, 599, 900, 780, 300)
        frames = []
        for sample in row["frames"]:
            position = Fraction(600 + sample["record_frame"] - 100)
            frames.append({"cut_index": 1, "record_frame": sample["record_frame"],
                           "source_position_frames": str(position),
                           "source_time_seconds": float(position / Fraction(60000, 1001)),
                           "source_time_basis": "live_fcpxml_resolve_source_clock"})
        capture = {"review_candidates": [row], "frames": frames}
        require_exact_capture_clock(capture)
        for key, wrong in [("source_position_frames", "599"), ("record_frame", 101),
                           ("source_time_basis", "guessed"), ("source_time_seconds", 0)]:
            changed = copy.deepcopy(capture); changed["frames"][0][key] = wrong
            with self.assertRaises(ValueError):
                require_exact_capture_clock(changed)
        with self.assertRaises(ValueError):
            require_exact_capture_clock({**capture, "frames": frames[:-1]})


class PictureClockCommitTests(unittest.IsolatedAsyncioTestCase):
    async def test_commit_allows_only_exactly_bound_sampling_and_never_writes_rejected_review(self):
        before = candidate(600, 900, 599, 900, 780, 300)
        after = candidate(600, 900, 600, 900, 780, 300)
        current, geometry = {"id": "timeline"}, [{"transform": {}, "crop": {}}]
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            frames = []
            for sample in before["frames"]:
                position = Fraction(600 + sample["record_frame"] - 100)
                frames.append({"cut_index": 1, "record_frame": sample["record_frame"],
                    "path": str(job / (str(sample["index"]) + ".png")),
                    "source_position_frames": str(position),
                    "source_time_seconds": float(position / Fraction(60000, 1001)),
                    "source_time_basis": "live_fcpxml_resolve_source_clock"})
            capture = {"review_timeline": current, "review_candidates": [before],
                       "review_geometry": geometry, "frames": frames}
            reviews = [{"path": f["path"], "observation": "temporary test observation"} for f in frames]
            async def commit(live, value):
                with patch.object(preview, "inspect_live", AsyncMock(return_value=(current, [live], geometry))), \
                     patch.object(preview, "load_picture_review", return_value=(value, {})):
                    return await preview._commit_picture_review_with_inputs(None, job, "plan", "a" * 64,
                        reviews, (job, {}, value), None)
            changed = copy.deepcopy(after); changed["source_clock"].update(source_start="601", source_end="901")
            with self.assertRaisesRegex(ValueError, "picture changed"):
                await commit(changed, capture)
            unbound = copy.deepcopy(capture); unbound["frames"][0].pop("source_time_basis")
            with self.assertRaisesRegex(ValueError, "exact source clock"):
                await commit(after, unbound)
            self.assertEqual(list(job.iterdir()), [])
            result = await commit(after, capture)
            self.assertEqual(result["status"], "picture_checked")
            checked = json.loads(Path(result["receipt_path"]).read_text())
            self.assertEqual(checked["candidates"][0]["frame_observations"], reviews)
            self.assertEqual(checked["candidates"][0]["frames"][0]["record_frame"], 100)
