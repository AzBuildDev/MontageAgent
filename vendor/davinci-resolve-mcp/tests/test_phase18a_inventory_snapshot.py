"""Read-only Phase 18A media-pool inventory contract tests."""

from __future__ import annotations

import unittest
from unittest import mock

import src.server as server


class FakeClip:
    def __init__(self, clip_id, name, properties):
        self.clip_id = clip_id
        self.name = name
        self.properties = properties
        self.calls = []

    def GetUniqueId(self):
        self.calls.append(("GetUniqueId",))
        return self.clip_id

    def GetName(self):
        self.calls.append(("GetName",))
        return self.name

    def GetClipProperty(self, key):
        self.calls.append(("GetClipProperty", key))
        return dict(self.properties)


class FakeFolder:
    def __init__(self, clips=(), children=()):
        self.clips = list(clips)
        self.children = list(children)

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return list(self.children)


class FakeMediaPool:
    def __init__(self, root):
        self.root = root
        self.calls = []

    def GetRootFolder(self):
        self.calls.append(("GetRootFolder",))
        return self.root

    def GetUniqueId(self):
        self.calls.append(("GetUniqueId",))
        return "pool-1"


class Phase18AInventorySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.clip_b = FakeClip(
            "clip-b",
            "B.mov",
            {"File Path": "/media/B.mov", "FPS": "29.97", "Frames": "300"},
        )
        self.clip_a = FakeClip(
            "clip-a",
            "A.mov",
            {"FilePath": "/media/A.mov", "FPS": "24", "Frames": "240"},
        )
        child = FakeFolder([self.clip_a])
        self.media_pool = FakeMediaPool(FakeFolder([self.clip_b], [child]))

    def test_snapshot_recurses_and_returns_the_closed_sorted_shape(self):
        result = server._phase18a_media_pool_inventory_snapshot(self.media_pool)

        self.assertEqual(
            result,
            {
                "media_pool_id": "pool-1",
                "clips": [
                    {
                        "id": "clip-a",
                        "name": "A.mov",
                        "file_path": "/media/A.mov",
                        "fps": "24",
                        "frames": "240",
                    },
                    {
                        "id": "clip-b",
                        "name": "B.mov",
                        "file_path": "/media/B.mov",
                        "fps": "29.97",
                        "frames": "300",
                    },
                ],
            },
        )
        for clip in (self.clip_a, self.clip_b):
            self.assertEqual(
                clip.calls,
                [("GetClipProperty", ""), ("GetUniqueId",), ("GetName",)],
            )

    def test_media_pool_action_accepts_no_params_and_only_reads(self):
        with mock.patch.object(
            server,
            "_get_mp",
            return_value=(None, object(), self.media_pool, None),
        ):
            result = server.media_pool("phase18a_inventory_snapshot")
            rejected = server.media_pool(
                "phase18a_inventory_snapshot", {"unexpected": True}
            )

        self.assertEqual(result["media_pool_id"], "pool-1")
        self.assertEqual([row["id"] for row in result["clips"]], ["clip-a", "clip-b"])
        self.assertIn("does not accept params", rejected["error"]["message"])


if __name__ == "__main__":
    unittest.main()
