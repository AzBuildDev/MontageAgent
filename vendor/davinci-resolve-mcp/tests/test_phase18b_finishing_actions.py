import os
import tempfile
import unittest
from pathlib import Path

import src.server as server
from src.utils.destructive_hook import is_destructive


class MediaPoolItem:
    def __init__(self, item_id="media-1"):
        self.item_id = item_id

    def GetUniqueId(self):
        return self.item_id

    def GetName(self):
        return "Source.mov"


class SubtitleItem:
    def GetName(self):
        return "你好，世界"

    def GetStart(self):
        return 100

    def GetEnd(self):
        return 124


class Graph:
    def __init__(self):
        self.labels = ["technical_balance", "creative_look", "hdr_highlight_protection"]

    def GetNumNodes(self):
        return len(self.labels)

    def GetNodeLabel(self, index):
        return self.labels[index - 1]

    def GetLUT(self, index):
        return None

    def GetNodeCacheMode(self, index):
        return 0

    def GetToolsInNode(self, index):
        return []


class TimelineItem:
    def __init__(self, *, track_type="video", item_id="item-1", media_id="media-1"):
        self.track_type = track_type
        self.item_id = item_id
        self.media = MediaPoolItem(media_id)
        self.versions = ["Version 1"]
        self.current_version = "Version 1"
        self.graph = Graph()

    def GetUniqueId(self):
        return self.item_id

    def GetName(self):
        return "Timeline item"

    def GetStart(self):
        return 100

    def GetEnd(self):
        return 140

    def GetDuration(self):
        return 40

    def GetSourceStartFrame(self):
        return 10

    def GetTrackTypeAndIndex(self):
        return (self.track_type, 1)

    def GetMediaPoolItem(self):
        return self.media

    def GetProperty(self, key):
        return 0.0

    def GetCurrentVersion(self):
        return {"versionName": self.current_version, "versionType": 0}

    def GetVersionNameList(self, version_type):
        return list(self.versions) if version_type == 0 else []

    def AddVersion(self, name, version_type):
        if name in self.versions:
            return False
        self.versions.append(name)
        self.current_version = name
        return True

    def LoadVersionByName(self, name, version_type):
        if name not in self.versions:
            return False
        self.current_version = name
        return True

    def GetNodeGraph(self):
        return self.graph


class Timeline:
    def __init__(self):
        self.audio = TimelineItem(track_type="audio", item_id="audio-1", media_id="audio-media-1")
        self.video = TimelineItem(track_type="video", item_id="video-1", media_id="video-media-1")
        self.subtitle = SubtitleItem()
        self.current_timecode = "00:00:00:00"

    def GetUniqueId(self):
        return "timeline-final"

    def GetName(self):
        return "Montage Agent Final"

    def GetStartFrame(self):
        return 100

    def GetEndFrame(self):
        return 200

    def GetSetting(self, key):
        return "24" if key == "timelineFrameRate" else None

    def GetTrackCount(self, track_type):
        return 1 if track_type in {"audio", "video", "subtitle"} else 0

    def GetItemListInTrack(self, track_type, track_index):
        if track_index != 1:
            return []
        if track_type == "audio":
            return [self.audio]
        if track_type == "video":
            return [self.video]
        if track_type == "subtitle":
            return [self.subtitle]
        return []

    def GetCurrentTimecode(self):
        return self.current_timecode

    def SetCurrentTimecode(self, timecode):
        self.current_timecode = timecode
        return True

    def GetCurrentVideoItem(self):
        return self.video


class Project:
    def __init__(self, timeline):
        self.timeline = timeline

    def ExportCurrentFrameAsStill(self, path):
        Path(path).write_bytes(f"still:{self.timeline.current_timecode}:{self.timeline.video.current_version}".encode())
        return True


class Phase18BFinishingActionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.timeline = Timeline()
        self.project = Project(self.timeline)

    def tearDown(self):
        self.temp.cleanup()

    def test_b1_capture_binds_transcript_and_audio_locator(self):
        original = server._audio_mix_capability_report
        server._audio_mix_capability_report = lambda proj, mp, tl, p: {
            "item": {"summary": {}},
            "capabilities": {"supported": {"item_state": ["timeline item audio property readback"]}},
        }
        try:
            result = server._timeline_phase18b1_review_capture(
                self.project,
                object(),
                self.timeline,
                {"timeline_id": "timeline-final"},
            )
        finally:
            server._audio_mix_capability_report = original
        self.assertTrue(result["success"], result)
        self.assertEqual(result["transcript"]["text"], "你好，世界")
        self.assertEqual(result["audio_items"][0]["locator"]["timeline_item_id"], "audio-1")
        summary = result["audio_items"][0]["capability_report"]["item"]["summary"]
        self.assertEqual(summary["track_type"], "audio")
        self.assertEqual(summary["track_index"], 1)

    def grade_request(self, output_directory):
        return {
            "timeline_id": "timeline-final",
            "output_directory": output_directory,
            "recovery_version_name": "Montage Agent recovery run-test",
            "items": [{
                "timeline_item_id": "video-1",
                "media_pool_item_id": "video-media-1",
                "track_index": 1,
                "item_index": 0,
                "record_frame": 120,
                "camera_group": "camera-a",
                "lighting_group": "day-interior",
            }],
        }

    def test_b2_prepare_creates_recovery_and_exports_before_then_after(self):
        before_dir = os.path.join(self.temp.name, "before")
        after_dir = os.path.join(self.temp.name, "after")
        os.mkdir(before_dir)
        os.mkdir(after_dir)
        before_request = self.grade_request(before_dir)
        before = server._timeline_phase18b2_prepare_grade_review(self.project, self.timeline, before_request)
        self.assertTrue(before["success"], before)
        self.assertIn("Montage Agent recovery run-test", self.timeline.video.versions)
        self.assertEqual(self.timeline.video.current_version, "Version 1")
        self.assertTrue(Path(before["items"][0]["frame"]["absolute_path"]).is_file())

        after_request = self.grade_request(after_dir)
        after = server._timeline_phase18b2_capture_grade_review(self.project, self.timeline, after_request)
        self.assertTrue(after["success"], after)
        self.assertEqual([node["label"] for node in after["items"][0]["node_graph"]["nodes"]], self.timeline.video.graph.labels)
        self.assertTrue(Path(after["items"][0]["frame"]["absolute_path"]).is_file())

    def test_b2_prepare_refuses_stale_recovery_name(self):
        self.timeline.video.versions.append("Montage Agent recovery run-test")
        result = server._timeline_phase18b2_prepare_grade_review(
            self.project,
            self.timeline,
            self.grade_request(self.temp.name),
        )
        self.assertIn("error", result)

    def test_destructive_registry_only_archives_version_creation(self):
        self.assertFalse(is_destructive("timeline", "phase18b1_review_capture", {}))
        self.assertTrue(is_destructive("timeline", "phase18b2_prepare_grade_review", {}))
        self.assertFalse(is_destructive("timeline", "phase18b2_capture_grade_review", {}))


if __name__ == "__main__":
    unittest.main()
