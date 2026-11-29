from __future__ import annotations

import json
import os
import unittest
from io import BytesIO
from pathlib import Path

from scripts.direct_v2_cut import DirectCutError, build_cut_plan, choose_sequence, review_cut, rough_select
from scripts.native_video_retrieval_v2 import sha256_file
from scripts.direct_v2_resolve import DirectResolveError, source_frames, validate_cut_plan


ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "vendor/davinci-resolve-mcp/docs/images/control-panel/01-overview.png"


class DirectV2CutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.candidate = {
            "candidate_id": "clip:0", "clip_id": "clip", "segment_index": 0,
            "source_path": "/media/clip.mp4", "source_sha256": "a" * 64,
            "database_sha256": "b" * 64, "start_seconds": 0.0,
            "end_seconds": 5.0, "stable_facts": [], "candidate_facts": [],
            "disputed_facts": [], "tags": ["coast"],
        }
        self.frames = [
            {"frame_id": f"clip-{i}", "time_seconds": float(i),
             "path": str(IMAGE), "sha256": sha256_file(IMAGE)}
            for i in (1, 2, 3)
        ]
        self.output = {
            "decision": "accept", "source_in_seconds": 1.0,
            "source_out_seconds": 4.0, "score": 8, "beat": "opening",
            "description": "A wide view of snow along a sea coast.",
            "cut_reason": "The coastline moves steadily through the frame.",
            "quality_issue": "none visible", "orientation": "normal",
            "frame_reads": [
                {"frame_id": row["frame_id"], "observation": "Visible snowy coastline and moving camera."}
                for row in self.frames
            ],
        }

    def _review(self, output=None, model="deepseek-flash"):
        payload = output or self.output
        sent = []

        def opener(request, timeout):
            sent.append(json.loads(request.data))
            return BytesIO(json.dumps({
                "type": "message", "model": model,
                "content": [{"type": "text", "text": json.dumps(payload)}],
            }).encode())

        result = review_cut(self.candidate, self.frames, token="test-token",
                            idea="Snowy coast", opener=opener)
        return result, sent[0]

    def test_flash_reads_exact_three_frames_and_returns_source_bound_subrange(self):
        result, request = self._review()
        self.assertEqual(request["model"], "deepseek-flash")
        self.assertEqual(sum(block["type"] == "image" for block in request["messages"][0]["content"]), 3)
        self.assertEqual(result["cut"]["source_in_seconds"], 1.0)
        self.assertEqual(result["database_sha256"], self.candidate["database_sha256"])

    def test_flash_cannot_extend_source_range_or_skip_frame(self):
        with self.assertRaisesRegex(DirectCutError, "exceeds"):
            self._review({**self.output, "source_out_seconds": 5.5})
        with self.assertRaisesRegex(DirectCutError, "each supplied frame"):
            self._review({**self.output, "frame_reads": self.output["frame_reads"][:2]})
        with self.assertRaisesRegex(DirectCutError, "model identity"):
            self._review(model="deepseek-v4-pro")

    def test_plan_keeps_distinct_sources_contiguous_and_skips_bad_orientation(self):
        one, _ = self._review()
        two = {**one, "candidate_id": "clip2:0", "source_path": "/media/clip2.mp4",
               "source_sha256": "c" * 64, "cut": {**one["cut"], "beat": "ending"}}
        bad = {**one, "candidate_id": "clip3:0", "source_path": "/media/clip3.mp4",
               "source_sha256": "d" * 64, "cut": {**one["cut"], "orientation": "needs_repair"}}
        plan = build_cut_plan([one, two, bad])
        self.assertEqual([row["beat"] for row in plan["shots"]], ["opening", "ending"])
        self.assertEqual(plan["shots"][1]["record_in_seconds"], 3.0)
        self.assertEqual(plan["duration_seconds"], 6.0)

    def test_sequence_reads_representative_images_and_rejects_duplicate_ids(self):
        one, _ = self._review()
        two = {**one, "candidate_id": "clip2:0", "source_sha256": "c" * 64}
        calls = []

        def opener(request, timeout):
            calls.append(json.loads(request.data))
            return BytesIO(json.dumps({
                "type": "message", "model": "deepseek-flash",
                "content": [{"type": "text", "text": json.dumps({
                    "candidate_ids": ["clip2:0", "clip:0"],
                    "rationale": "Two visibly different shots form a short sequence.",
                })}],
            }).encode())

        sequence = choose_sequence([one, two], token="test-token", idea="Snowy coast", opener=opener)
        self.assertEqual(sequence["candidate_ids"], ["clip2:0", "clip:0"])
        self.assertEqual(sum(block["type"] == "image" for block in calls[0]["messages"][0]["content"]), 2)
        plan = build_cut_plan([one, two], selected_ids=sequence["candidate_ids"])
        self.assertEqual(plan["shots"][0]["candidate_id"], "clip2:0")

    def test_real_accepted_v2_shortlist_is_read_only(self):
        pointer = ROOT / "semantic_databases/native-video-retrieval-v2-active.json"
        selected_root = os.environ.get("MONTAGE_TEST_V2_MEDIA_ROOT")
        if not selected_root or not pointer.is_file():
            self.skipTest("set MONTAGE_TEST_V2_MEDIA_ROOT and provide an installed test index")
        source = Path(selected_root)
        if not source.is_dir():
            self.skipTest("the selected test media directory is unavailable")
        rows = rough_select(pointer, source, limit=8)
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({row["source_sha256"] for row in rows}), 8)
        self.assertTrue(all(row["source_path"].startswith(str(source)) for row in rows))

    def test_source_frame_conversion_uses_half_open_end(self):
        self.assertEqual(source_frames({"source_in_seconds": 0.9, "source_out_seconds": 4.1}, 60), (54, 246))
        with self.assertRaises(DirectResolveError):
            source_frames({"source_in_seconds": 1, "source_out_seconds": 2}, 0)

    def test_real_cut_plan_matches_current_v2_and_source_bytes(self):
        plan_path = ROOT / "work/direct-v2-edit-20260930/cut-plan.json"
        if not plan_path.is_file():
            self.skipTest("real reviewed cut is unavailable")
        plan = json.loads(plan_path.read_text())
        pointer = ROOT / "semantic_databases/native-video-retrieval-v2-active.json"
        self.assertEqual(len(validate_cut_plan(plan, pointer)), 4)
        bad = {**plan, "shots": [dict(row) for row in plan["shots"]]}
        bad["shots"][1]["record_in_seconds"] += 1
        with self.assertRaisesRegex(DirectResolveError, "record gap"):
            validate_cut_plan(bad, pointer)
        forged = {**plan, "shots": [dict(row) for row in plan["shots"]]}
        forged["shots"][0]["candidate_id"] = "not-in-windows:0"
        with self.assertRaisesRegex(DirectResolveError, "current Windows segment"):
            validate_cut_plan(forged, pointer)


if __name__ == "__main__":
    unittest.main()
