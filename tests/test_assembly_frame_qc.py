import copy
import unittest
from scripts.direct_v2_resolve import DirectResolveError, verify_assembly_frames


class AssemblyFrameQCTests(unittest.TestCase):
    def setUp(self):
        self.shots = [{"source_path": "/clip.mp4", "source_in_seconds": 0.5, "source_out_seconds": 4.5}]
        self.media = {"/clip.mp4": {"id": "media1", "fps": 59.94}}
        self.structure = {"start_frame": 216000, "end_frame": 216240,
            "tracks": {"video": {"track_count": 1, "tracks": [{"items": [{
                "timeline_item_id": "item1", "media_pool_item_id": "media1", "source_start": 30,
                "source_end": 270, "start": 216000, "end": 216240, "duration": 240}]}]}}}

    def test_vendor_nested_tracks_and_nonzero_timeline_start(self):
        result = verify_assembly_frames(self.shots, self.media, self.structure, 59.94)
        self.assertEqual(result[0]["source_end"], 270)

    def test_wrong_source_and_missing_final_frame_rejected(self):
        for key, value in (("media_pool_item_id", "other"), ("source_start", 31), ("source_end", 269)):
            structure = copy.deepcopy(self.structure)
            structure["tracks"]["video"]["tracks"][0]["items"][0][key] = value
            with self.assertRaises(DirectResolveError):
                verify_assembly_frames(self.shots, self.media, structure, 59.94)

    def test_unexpected_video_layer_and_wrong_ending_rejected(self):
        structure = copy.deepcopy(self.structure)
        structure["end_frame"] += 1
        with self.assertRaisesRegex(DirectResolveError, "ending"):
            verify_assembly_frames(self.shots, self.media, structure, 59.94)
        structure = copy.deepcopy(self.structure)
        structure["tracks"]["video"]["tracks"].append(copy.deepcopy(structure["tracks"]["video"]["tracks"][0]))
        with self.assertRaisesRegex(DirectResolveError, "unexpected"):
            verify_assembly_frames(self.shots, self.media, structure, 59.94)

    def test_mixed_fps_uses_native_half_open_end_not_derived_timeline_end(self):
        structure = copy.deepcopy(self.structure)
        structure["end_frame"] = 216096
        item = structure["tracks"]["video"]["tracks"][0]["items"][0]
        item.update(end=216096, duration=96, source_end=126)
        with self.assertRaisesRegex(DirectResolveError, "native source"):
            verify_assembly_frames(self.shots, self.media, structure, 23.976)
        native = [{"timeline_item_id": "item1", "source_start": 30, "source_end": 270}]
        self.assertEqual(verify_assembly_frames(self.shots, self.media, structure, 23.976, native)[0]["source_end"], 270)
        native[0]["source_end"] = 269
        with self.assertRaisesRegex(DirectResolveError, "native assembled"):
            verify_assembly_frames(self.shots, self.media, structure, 23.976, native)

    def test_native_eof_clamp_requires_exact_length_and_zero_right_handle(self):
        self.media["/clip.mp4"]["frames"] = "270"
        native = [{"timeline_item_id": "item1", "source_start": 30,
                   "source_end": 269, "right_offset": 0}]
        self.assertEqual(verify_assembly_frames(self.shots, self.media, self.structure, 59.94, native)[0]["source_end"], 270)
        for change in ({"right_offset": 1}, {"source_end": 268},
                       {"source_start": 31}, {"timeline_item_id": "other"}):
            with self.subTest(change=change):
                wrong = [{**native[0], **change}]
                with self.assertRaisesRegex(DirectResolveError, "native assembled"):
                    verify_assembly_frames(self.shots, self.media, self.structure, 59.94, wrong)
        without_handle = [{k: v for k, v in native[0].items() if k != "right_offset"}]
        with self.assertRaisesRegex(DirectResolveError, "native assembled"):
            verify_assembly_frames(self.shots, self.media, self.structure, 59.94, without_handle)

    def test_eof_clamp_is_not_a_generic_missing_frame_tolerance(self):
        native = [{"timeline_item_id": "item1", "source_start": 30,
                   "source_end": 269, "right_offset": 0}]
        for frames in (None, "271", "269"):
            media = copy.deepcopy(self.media)
            if frames is not None:
                media["/clip.mp4"]["frames"] = frames
            with self.subTest(frames=frames), self.assertRaisesRegex(DirectResolveError, "native assembled"):
                verify_assembly_frames(self.shots, media, self.structure, 59.94, native)
        media = copy.deepcopy(self.media)
        media["/clip.mp4"]["frames"] = "270"
        for delta in (-1, 1):
            structure = copy.deepcopy(self.structure)
            structure["end_frame"] += delta
            item = structure["tracks"]["video"]["tracks"][0]["items"][0]
            item["end"] += delta
            item["duration"] += delta
            with self.subTest(duration_delta=delta), self.assertRaisesRegex(DirectResolveError, "native assembled"):
                verify_assembly_frames(self.shots, media, structure, 59.94, native)

    def test_real_ninety_second_native_probe_preserves_exact_all_shot_qc(self):
        import json
        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "work/mac-long-route-20261006/native-range-probe.json"
        if not path.exists():
            self.skipTest("actual Resolve acceptance evidence unavailable")
        probe = json.loads(path.read_text())
        media = {r["file_path"]: r for r in probe["media"]["clips"] if r["file_path"]}
        native = [{"timeline_item_id": r["native"]["id"]["id"],
                   "source_start": r["native"]["start"]["frame"],
                   "source_end": r["native"]["end"]["frame"],
                   "right_offset": r["native"]["right"]["offset"]} for r in probe["ranges"]]
        result = verify_assembly_frames([r["shot"] for r in probe["ranges"]], media, probe["structure"], 59.94, native)
        self.assertEqual(len(result), 19)
        self.assertEqual(result[14]["source_end"], 846)
        self.assertEqual(result[18]["source_end"], 1187)
