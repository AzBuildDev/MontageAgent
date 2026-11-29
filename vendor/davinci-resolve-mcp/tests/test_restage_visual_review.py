import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "restage_visual_review.py"
SPEC = importlib.util.spec_from_file_location("restage_visual_review", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class RestageVisualReviewTests(unittest.TestCase):
    def test_dry_run_then_apply_backs_up_and_restages_existing_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip_dir = root / "analysis" / "clips" / "clip-a"
            frames_dir = clip_dir / "frames"
            frames_dir.mkdir(parents=True)
            frames = []
            for index, seconds in enumerate((0.5, 2.5, 4.5), 1):
                path = frames_dir / f"sampled_{index:04d}.jpg"
                path.write_bytes(b"frame")
                frames.append({"frame_path": str(path), "time_seconds": seconds, "selection_reason": "interval"})
            analysis = {
                "clip": {"clip_id": "clip-a", "clip_name": "A.mov", "file_path": "/Volumes/Media/A.mov", "duration_seconds": 5.0},
                "motion": {"analysis_keyframes": frames},
                "readthrough": {"cut_analysis": {"shot_ranges": [{"index": 1, "start": 0.0, "end": 5.0}]}},
                "visual": {"clip_summary": "Old template summary."},
                "vision_committed_at": "2026-07-11T00:00:00Z",
            }
            (clip_dir / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
            (clip_dir / "visual.json").write_text(json.dumps({"clip_summary": "Old template summary."}), encoding="utf-8")
            for name in (
                "candidate_visual.json",
                "clip_analysis_markers.json",
                "detail_crop_observations.json",
                "detail_frame_observations.json",
                "local_frame_observations.json",
            ):
                (clip_dir / name).write_text("{}", encoding="utf-8")
            MODULE.analysis_store.ingest_report(
                str(root / "analysis"), analysis, clip_dir=str(clip_dir)
            )
            MODULE.media_analysis.build_analysis_index(str(root / "analysis"))
            batch = root / "batch.json"
            batch.write_text(json.dumps({"clips": [{"clip_dir": str(clip_dir), "clip_name": "A.mov"}]}), encoding="utf-8")

            dry_output = root / "dry.json"
            dry = MODULE.run(batch, dry_output, apply=False)
            self.assertTrue(dry["success"])
            self.assertIsNone(dry["clips"][0]["vision_token"])
            self.assertTrue((clip_dir / "visual.json").exists())
            unchanged = json.loads((clip_dir / "analysis.json").read_text(encoding="utf-8"))
            self.assertNotEqual(unchanged.get("vision_status"), "pending_host_analysis")

            apply_output = root / "apply.json"
            applied = MODULE.run(batch, apply_output, apply=True)
            self.assertTrue(applied["success"])
            self.assertFalse((clip_dir / "visual.json").exists())
            self.assertTrue((clip_dir / "visual.unverified_pre_strict_restage.json").exists())
            self.assertTrue((clip_dir / "analysis.pre_strict_restage.json").exists())
            updated = json.loads((clip_dir / "analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["vision_status"], "pending_host_analysis")
            self.assertEqual(updated["visual"]["frame_count"], 3)
            self.assertEqual(updated["visual"]["shot_table"][0]["frame_indices"], [1, 2, 3])
            self.assertIn("local_vision_action", updated["visual"])
            self.assertIn("frame_detail_action", updated["visual"])
            self.assertNotIn("vision_committed_at", updated)
            sidecar = json.loads((clip_dir / "quality_verification.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar["status"], "pending_reanalysis")
            for name in (
                "candidate_visual.json",
                "clip_analysis_markers.json",
                "detail_crop_observations.json",
                "detail_frame_observations.json",
                "local_frame_observations.json",
                "visual.json",
            ):
                self.assertFalse((clip_dir / name).exists(), name)

            canonical = MODULE.analysis_store.export_report(
                str(root / "analysis"), "clip-a"
            )
            self.assertEqual(canonical["vision_status"], "pending_host_analysis")
            self.assertNotIn("clip_summary", canonical["visual"])
            conn = sqlite3.connect(root / "analysis" / "index.sqlite")
            try:
                self.assertEqual(
                    conn.execute(
                        "SELECT visual_available FROM clips WHERE clip_id='clip-a'"
                    ).fetchone()[0],
                    0,
                )
            finally:
                conn.close()

    def test_apply_db_failure_keeps_existing_completion_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip_dir = root / "analysis" / "clips" / "clip-a"
            frames_dir = clip_dir / "frames"
            frames_dir.mkdir(parents=True)
            (frames_dir / "sampled_0001.jpg").write_bytes(b"frame")
            analysis_path = clip_dir / "analysis.json"
            original = {
                "clip": {"clip_id": "clip-a", "clip_name": "A.mov"},
                "motion": {"analysis_keyframes": [{
                    "frame_path": str(frames_dir / "sampled_0001.jpg"),
                    "time_seconds": 0.5,
                }]},
                "visual": {"clip_summary": "Existing verified result."},
            }
            analysis_path.write_text(json.dumps(original), encoding="utf-8")
            visual_path = clip_dir / "visual.json"
            visual_path.write_text(json.dumps(original["visual"]), encoding="utf-8")

            with mock.patch.object(
                MODULE.analysis_store,
                "ingest_report",
                return_value={"success": False, "error": "read-only"},
            ):
                result = MODULE.restage_clip({"clip_dir": str(clip_dir)}, apply=True)

            self.assertFalse(result["success"])
            self.assertEqual(
                json.loads(analysis_path.read_text(encoding="utf-8")), original
            )
            self.assertTrue(visual_path.exists())

    def test_rejects_clip_directory_outside_analysis_clips_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip_dir = Path(tmp) / "arbitrary"
            clip_dir.mkdir()
            analysis_path = clip_dir / "analysis.json"
            analysis_path.write_text("{}", encoding="utf-8")

            result = MODULE.restage_clip({"clip_dir": str(clip_dir)}, apply=True)

            self.assertFalse(result["success"])
            self.assertIn("direct child", result["error"])
            self.assertEqual(analysis_path.read_text(encoding="utf-8"), "{}")

    def test_rejects_invalid_analysis_and_mismatched_clip_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            clip_dir = root / "clips" / "clip-a"
            frames_dir = clip_dir / "frames"
            frames_dir.mkdir(parents=True)
            (frames_dir / "sampled_0001.jpg").write_bytes(b"frame")
            analysis_path = clip_dir / "analysis.json"
            analysis_path.write_text("{not-json", encoding="utf-8")

            invalid = MODULE.restage_clip({"clip_dir": str(clip_dir)}, apply=True)
            self.assertFalse(invalid["success"])
            self.assertIn("invalid", invalid["error"])
            self.assertEqual(analysis_path.read_text(encoding="utf-8"), "{not-json")

            analysis_path.write_text(
                json.dumps({"clip": {"clip_id": "actual", "clip_name": "A.mov"}}),
                encoding="utf-8",
            )
            mismatch = MODULE.restage_clip(
                {"clip_dir": str(clip_dir), "clip_id": "different"},
                apply=True,
            )
            self.assertFalse(mismatch["success"])
            self.assertIn("does not match", mismatch["error"])

    def test_run_rejects_empty_bad_or_overwriting_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            batch = Path(tmp) / "batch.json"
            output = Path(tmp) / "output.json"
            batch.write_text(json.dumps({"clips": []}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "non-empty clips"):
                MODULE.run(batch, output, apply=True)
            self.assertFalse(output.exists())

            batch.write_text(json.dumps({"clips": ["bad"]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "clips\\[0\\]"):
                MODULE.run(batch, output, apply=True)

            batch.write_text(json.dumps({"clips": [{"clip_dir": "/tmp/clip"}]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must not overwrite"):
                MODULE.run(batch, batch, apply=True)

    def test_apply_preflights_every_clip_before_modifying_any(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            good_dir = root / "clips" / "good"
            good_frames = good_dir / "frames"
            good_frames.mkdir(parents=True)
            good_frame = good_frames / "sampled_0001.jpg"
            good_frame.write_bytes(b"frame")
            good_analysis = {
                "clip": {"clip_id": "good", "clip_name": "Good.mov"},
                "motion": {"analysis_keyframes": [{
                    "frame_path": str(good_frame),
                    "time_seconds": 0.5,
                }]},
                "visual": {"clip_summary": "Existing result."},
            }
            (good_dir / "analysis.json").write_text(
                json.dumps(good_analysis), encoding="utf-8"
            )
            (good_dir / "visual.json").write_text("{}", encoding="utf-8")

            bad_dir = root / "clips" / "bad"
            (bad_dir / "frames").mkdir(parents=True)
            (bad_dir / "frames" / "sampled_0001.jpg").write_bytes(b"frame")
            (bad_dir / "analysis.json").write_text("{bad", encoding="utf-8")
            batch = Path(tmp) / "batch.json"
            output = Path(tmp) / "output.json"
            batch.write_text(json.dumps({
                "clips": [
                    {"clip_dir": str(good_dir)},
                    {"clip_dir": str(bad_dir)},
                ]
            }), encoding="utf-8")

            result = MODULE.run(batch, output, apply=True)

            self.assertFalse(result["success"])
            self.assertEqual(result["clips"][0]["applied"], False)
            self.assertTrue((good_dir / "visual.json").exists())
            self.assertFalse((good_dir / "analysis.pre_strict_restage.json").exists())
            self.assertIsNone(MODULE.parse_float(float("nan")))


if __name__ == "__main__":
    unittest.main()
