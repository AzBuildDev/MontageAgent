import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import src.server as server
from src.utils.destructive_hook import is_destructive


class FakeMediaPoolItem:
    def GetClipProperty(self, key):
        return {"Frames": "60", "FPS": "24"}[key]

    def GetUniqueId(self):
        return "media-1"

    def GetName(self):
        return "Source.mov"


class FakeTimelineItem:
    def __init__(self):
        self.properties = {
            "Pan": 0.0,
            "Tilt": 0.0,
            "ZoomX": 1.0,
            "ZoomY": 1.0,
            "ZoomGang": 1.0,
            "RotationAngle": 0.0,
            "AnchorPointX": 0.0,
            "AnchorPointY": 0.0,
            "Pitch": 0.0,
            "Yaw": 0.0,
            "FlipX": False,
            "FlipY": False,
            "CropLeft": 0.0,
            "CropRight": 0.0,
            "CropTop": 0.0,
            "CropBottom": 0.0,
            "CropSoftness": 0.0,
            "CropRetain": False,
        }
        self.markers = {}

    def GetUniqueId(self):
        return "item-1"

    def GetName(self):
        return "Candidate"

    def GetStart(self):
        return 100

    def GetEnd(self):
        return 110

    def GetDuration(self):
        return 10

    def GetSourceStartFrame(self):
        return 50

    def GetSourceEndFrame(self):
        return 60

    def GetRightOffset(self):
        return 0

    def GetTrackTypeAndIndex(self):
        return ("video", 2)

    def GetMediaPoolItem(self):
        return FakeMediaPoolItem()

    def GetProperty(self, key):
        return self.properties[key]

    def SetProperty(self, key, value):
        self.properties[key] = value
        return True

    def AddMarker(self, frame, color, name, note, duration, custom_data=""):
        self.markers[frame] = {
            "color": color,
            "name": name,
            "note": note,
            "duration": duration,
            "customData": custom_data,
        }
        return True

    def GetMarkers(self):
        return dict(self.markers)


class FakeTimeline:
    def __init__(self, item):
        self.item = item
        self.current_timecode = "00:00:00:00"
        self.set_timecodes = []

    def GetUniqueId(self):
        return "timeline-review"

    def GetName(self):
        return "Montage Candidate Review"

    def GetItemListInTrack(self, track_type, track_index):
        return [self.item] if track_type == "video" and track_index == 2 else []

    def GetSetting(self, name):
        return "24" if name == "timelineFrameRate" else None

    def GetCurrentTimecode(self):
        return self.current_timecode

    def SetCurrentTimecode(self, timecode):
        self.current_timecode = timecode
        self.set_timecodes.append(timecode)
        return True

    def GetCurrentVideoItem(self):
        return self.item


class FakeProject:
    def __init__(self, timeline):
        self.timeline = timeline
        self.exports = []
        self.stale_first_export = False

    def GetCurrentTimeline(self):
        return self.timeline

    def ExportCurrentFrameAsStill(self, path):
        item = self.timeline.item
        picture = (
            item.properties["RotationAngle"],
            item.properties["FlipX"],
            item.properties["FlipY"],
        )
        value = "stale-viewer-cache" if self.stale_first_export and not self.exports else f"still:{self.timeline.current_timecode}:{picture}"
        Path(path).write_bytes(value.encode("utf-8"))
        self.exports.append(path)
        return True


class CandidateReviewActionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.item = FakeTimelineItem()
        self.timeline = FakeTimeline(self.item)
        self.project = FakeProject(self.timeline)
        self.original_check = server._check
        self.original_is_destructive = server._destructive_hook.is_destructive
        server._check = lambda: (None, self.project, None)
        server._destructive_hook.is_destructive = lambda *args, **kwargs: False

    def tearDown(self):
        server._check = self.original_check
        server._destructive_hook.is_destructive = self.original_is_destructive
        self.temp.cleanup()

    def request(self):
        return {
            "timeline_id": "timeline-review",
            "output_directory": self.temp.name,
            "candidates": [
                {
                    "candidate_id": "candidate-1",
                    "timeline_item_id": "item-1",
                    "track_index": 2,
                    "item_index": 0,
                    "media_pool_item_id": "media-1",
                    "record_start_frame": 100,
                    "record_end_frame": 110,
                    "source_start_frame": 50,
                    "source_end_frame": 60,
                    "frames": [
                        {"index": 1, "record_frame": 101, "expected_source_frame": 51, "source_time_seconds": 2.125},
                        {"index": 2, "record_frame": 108, "expected_source_frame": 58, "source_time_seconds": 2.4166666667},
                    ],
                }
            ],
        }

    def test_capture_binds_item_source_frames_and_restores_playhead(self):
        result = server.timeline("candidate_review_capture", self.request())

        self.assertTrue(result["success"])
        self.assertEqual(result["kind"], "candidate_review_capture_receipt")
        self.assertEqual(result["candidate_count"], 1)
        row = result["candidates"][0]
        self.assertEqual(row["timeline_item_id"], "item-1")
        self.assertEqual([frame["expected_source_frame"] for frame in row["frames"]], [51, 58])
        self.assertEqual(self.timeline.current_timecode, "00:00:00:00")
        for frame in row["frames"]:
            path = Path(frame["absolute_path"])
            self.assertTrue(path.is_file())
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), frame["bytes_sha256"])

    def test_capture_discards_stale_first_viewer_export_before_evidence(self):
        self.project.stale_first_export = True

        result = server.timeline("candidate_review_capture", self.request())

        self.assertTrue(result["success"], result)
        frames = result["candidates"][0]["frames"]
        self.assertEqual(len(self.project.exports), len(frames) + 1)
        self.assertFalse(Path(self.project.exports[0]).exists())
        self.assertTrue(all(Path(frame["absolute_path"]).read_bytes().startswith(b"still:") for frame in frames))
        self.assertEqual(self.timeline.set_timecodes[:2], ["00:00:04:05", "00:00:04:05"])

    def test_capture_rejects_wrong_item_and_wrong_source_binding(self):
        wrong_item = self.request()
        wrong_item["candidates"][0]["timeline_item_id"] = "item-other"
        self.assertFalse(server.timeline("candidate_review_capture", wrong_item).get("success", False))
        self.assertEqual(self.project.exports, [])

        wrong_source = self.request()
        wrong_source["candidates"][0]["frames"][0]["expected_source_frame"] = 52
        self.assertFalse(server.timeline("candidate_review_capture", wrong_source).get("success", False))
        self.assertEqual(self.project.exports, [])

    def test_eof_capture_verifies_exclusive_end_and_actual_last_frame(self):
        request = self.request()
        request["candidates"][0]["frames"][-1].update(
            record_frame=109, expected_source_frame=59, source_time_seconds=59 / 24)
        with patch.object(self.item, "GetSourceEndFrame", return_value=59):
            result = server.timeline("candidate_review_capture", request)
        self.assertTrue(result["success"], result)
        row = result["candidates"][0]
        self.assertEqual(row["source_end_frame"], 60)
        self.assertEqual(row["frames"][-1]["expected_source_frame"], 59)
        self.assertEqual(self.timeline.current_timecode, "00:00:00:00")

    def test_eof_capture_does_not_tolerate_unproven_missing_frame(self):
        for total, right, fps, duration in ((61, 0, 24, 10), (60, 1, 24, 10),
                                           (60, 0, 30, 10), (60, 0, 24, 9)):
            with (self.subTest(total=total, right=right, fps=fps, duration=duration),
                  patch.object(self.item, "GetSourceEndFrame", return_value=59),
                  patch.object(self.item, "GetRightOffset", return_value=right),
                  patch.object(self.item, "GetDuration", return_value=duration),
                  patch.object(FakeMediaPoolItem, "GetClipProperty",
                               side_effect=lambda key: str(total if key == "Frames" else fps))):
                result = server.timeline("candidate_review_capture", self.request())
                self.assertFalse(result.get("success", False), result)
                self.assertEqual(self.project.exports, [])

    def test_apply_repairs_sets_geometry_marks_item_and_renders_final_frames(self):
        capture = server.timeline("candidate_review_capture", self.request())
        candidate = self.request()["candidates"][0]
        candidate.update({
            "repair_status": "repaired",
            "transform_before": capture["candidates"][0]["transform_before"],
            "crop_before": capture["candidates"][0]["crop_before"],
            "transform_updates": {"RotationAngle": 90.0},
            "crop_updates": {},
            "marker_id": "picture-repair-candidate-1",
            "rationale": "Both local visual reviewers agree the image needs a clockwise quarter turn.",
        })
        request = {
            "timeline_id": "timeline-review",
            "output_directory": self.temp.name,
            "candidates": [candidate],
        }

        result = server.timeline("candidate_review_apply_repairs", request)

        self.assertTrue(result["success"])
        self.assertEqual(self.item.properties["RotationAngle"], 90.0)
        repair = result["candidates"][0]["picture_repair"]
        unsigned = {key: value for key, value in repair.items() if key != "receipt_sha256"}
        blob = json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        self.assertEqual(hashlib.sha256(blob.encode("utf-8")).hexdigest(), repair["receipt_sha256"])
        self.assertEqual(repair["status"], "repaired")
        self.assertTrue(any(marker["customData"] == "picture-repair-candidate-1" for marker in self.item.markers.values()))
        self.assertTrue(all(Path(frame["absolute_path"]).is_file() for frame in result["candidates"][0]["frames"]))

    def test_apply_repairs_rejects_stale_geometry_before_mutation(self):
        capture = server.timeline("candidate_review_capture", self.request())
        candidate = self.request()["candidates"][0]
        candidate.update({
            "repair_status": "repaired",
            "transform_before": capture["candidates"][0]["transform_before"],
            "crop_before": capture["candidates"][0]["crop_before"],
            "transform_updates": {"RotationAngle": 90.0},
            "crop_updates": {},
            "marker_id": "picture-repair-candidate-1",
            "rationale": "Rotate after visual review.",
        })
        self.item.properties["Pan"] = 12.0
        result = server.timeline(
            "candidate_review_apply_repairs",
            {"timeline_id": "timeline-review", "output_directory": self.temp.name, "candidates": [candidate]},
        )
        self.assertFalse(result.get("success", False))
        self.assertEqual(self.item.properties["RotationAngle"], 0.0)

    def test_destructive_registry_archives_only_the_repair_action(self):
        self.assertFalse(is_destructive("timeline", "candidate_review_capture", {}))
        self.assertTrue(is_destructive("timeline", "candidate_review_apply_repairs", {}))

    def phase18a_request(self):
        candidate = self.request()["candidates"][0]
        return {
            "timeline_id": "timeline-review",
            "output_directory": self.temp.name,
            "items": [{
                "execution_placement_id": "placement-1",
                **{key: value for key, value in candidate.items() if key != "candidate_id"},
            }],
        }

    def test_phase18a_capture_and_confirmed_no_change_emit_live_receipt(self):
        capture = server.timeline("phase18a_picture_capture", self.phase18a_request())
        self.assertTrue(capture["success"], capture)
        self.assertEqual(capture["kind"], "phase18a_picture_capture_receipt")
        captured = capture["items"][0]
        request = self.phase18a_request()["items"][0]
        request.update({
            "item_index": captured["item_index"],
            "record_start_frame_relative": 0,
            "repair_action": "confirmed_no_change",
            "transform_before": captured["transform_before"],
            "crop_before": captured["crop_before"],
            "transform_updates": {},
            "crop_updates": {},
            "marker_custom_data": "phase18a.picture-repair:no-change",
            "rationale": "Both local visual checks confirm the rendered frames are upright and not mirrored.",
            "frames": [
                {
                    "index": frame["index"],
                    "record_frame": frame["record_frame"],
                    "expected_source_frame": frame["expected_source_frame"],
                    "source_time_seconds": frame["time_seconds"],
                    "before_path": frame["absolute_path"],
                    "before_sha256": frame["bytes_sha256"],
                }
                for frame in captured["frames"]
            ],
        })
        repaired = server.timeline(
            "phase18a_apply_picture_repairs",
            {"timeline_id": "timeline-review", "output_directory": self.temp.name, "items": [request]},
        )
        self.assertTrue(repaired["success"], repaired)
        self.assertEqual(repaired["status"], "repaired_frames_verified")
        receipt = repaired["items"][0]["picture_repair_receipt"]
        self.assertEqual(receipt["repair_action"], "confirmed_no_change")
        self.assertEqual(receipt["before_frame_sha256"], receipt["after_frame_sha256"])
        self.assertIn(0, self.item.markers)

    def test_phase18a_capture_normalizes_resolve_boolean_and_negative_cardinal_angle(self):
        self.item.properties["ZoomGang"] = True
        self.item.properties["RotationAngle"] = -90.0
        capture = server.timeline("phase18a_picture_capture", self.phase18a_request())
        self.assertTrue(capture["success"], capture)
        transform = capture["items"][0]["transform_before"]
        self.assertEqual(transform["ZoomGang"], 1.0)
        self.assertEqual(transform["RotationAngle"], 270.0)

    def test_phase18a_rotation_requires_changed_rendered_evidence(self):
        capture = server.timeline("phase18a_picture_capture", self.phase18a_request())
        captured = capture["items"][0]
        request = self.phase18a_request()["items"][0]
        request.update({
            "item_index": captured["item_index"],
            "record_start_frame_relative": 0,
            "repair_action": "rotation",
            "transform_before": captured["transform_before"],
            "crop_before": captured["crop_before"],
            "transform_updates": {"RotationAngle": 90.0},
            "crop_updates": {},
            "marker_custom_data": "phase18a.picture-repair:rotation",
            "rationale": "Both local visual checks confirm a clockwise quarter-turn is required.",
            "frames": [
                {
                    "index": frame["index"],
                    "record_frame": frame["record_frame"],
                    "expected_source_frame": frame["expected_source_frame"],
                    "source_time_seconds": frame["time_seconds"],
                    "before_path": frame["absolute_path"],
                    "before_sha256": frame["bytes_sha256"],
                }
                for frame in captured["frames"]
            ],
        })
        repaired = server.timeline(
            "phase18a_apply_picture_repairs",
            {"timeline_id": "timeline-review", "output_directory": self.temp.name, "items": [request]},
        )
        self.assertTrue(repaired["success"], repaired)
        receipt = repaired["items"][0]["picture_repair_receipt"]
        self.assertTrue(receipt["rotation_confirmed"])
        self.assertNotEqual(receipt["before_frame_sha256"], receipt["after_frame_sha256"])
        self.assertEqual(self.item.properties["RotationAngle"], 90.0)

    def test_phase18a_destructive_registry_archives_only_repair(self):
        self.assertFalse(is_destructive("timeline", "phase18a_picture_capture", {}))
        self.assertTrue(is_destructive("timeline", "phase18a_apply_picture_repairs", {}))


if __name__ == "__main__":
    unittest.main()
