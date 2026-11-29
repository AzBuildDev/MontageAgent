import argparse
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "visual_analysis_quality.py"
SPEC = importlib.util.spec_from_file_location("visual_analysis_quality", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class VisualAnalysisQualityTests(unittest.TestCase):
    def _write_clip(self, root: Path, name: str, summary: str, *, verified: bool = False, with_frames: bool = True) -> None:
        clip_dir = root / "clips" / name.lower().replace(".", "-")
        frames_dir = clip_dir / "frames"
        frames_dir.mkdir(parents=True)
        if with_frames:
            for index in range(1, 4):
                (frames_dir / f"sampled_{index:04d}.jpg").write_bytes(b"frame")
        analysis = {
            "clip": {
                "clip_id": name,
                "clip_name": name,
                "file_path": f"/Volumes/Media/{name}",
                "duration_seconds": 5.0,
            }
        }
        (clip_dir / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
        if verified:
            visual = {
                "clip_summary": summary,
                "verification": {"status": "verified", "passed": True},
                "evidence": {
                    "reviewed_frame_indices": [1, 2, 3],
                    "frame_observations": [
                        {"frame_index": 1, "observation": "A red tram enters the left side of the frame."},
                        {"frame_index": 2, "observation": "The tram crosses a wet intersection behind pedestrians."},
                        {"frame_index": 3, "observation": "The tram exits right while reflections remain on the road."},
                    ],
                },
                "shot_descriptions": [{
                    "shot_index": 1,
                    "time_seconds_start": 0.0,
                    "time_seconds_end": 5.0,
                    "description": "A red tram crosses a wet city intersection from left to right behind two waiting pedestrians.",
                    "visual": {"shot_size": "wide", "camera_motion": "locked", "lighting": "natural", "composition_notes": "The rails form diagonal lines toward the tram."},
                    "content": {"primary_subject": {"description": "Red street tram."}, "action": "The tram crosses the intersection.", "location": "Wet urban intersection."},
                    "editorial": {"editorial_role": "b_roll", "select_potential": "high"},
                    "qc_flags": [],
                }],
            }
        else:
            visual = {
                "clip_summary": summary,
                "shot_descriptions": [{
                    "shot_index": 1,
                    "description": "Winter atmosphere suitable for travel montage.",
                    "visual": {"shot_size": "wide", "camera_motion": "handheld", "lighting": "natural", "composition_notes": "Winter scene."},
                    "content": {"primary_subject": {"description": "Winter scenery."}, "action": "Winter atmosphere.", "location": "Hokkaido."},
                }],
            }
        (clip_dir / "visual.json").write_text(json.dumps(visual), encoding="utf-8")

    def test_audit_rejects_duplicate_templates_and_reports_verified_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            output = Path(tmp) / "output"
            for index in range(1, 4):
                self._write_clip(root, f"T{index:03d}.mov", f"Camera - {index + 10}s b_roll shot at winter location. Winter atmosphere suitable for travel montage.")
            self._write_clip(root, "V001.mov", "A red tram crosses a wet intersection while two pedestrians wait near the curb.", verified=True)
            self._write_clip(root, "R001.mov", "A detailed old summary with no reusable review frames in this analysis root.", with_frames=False)
            args = argparse.Namespace(
                analysis_root=str(root),
                output_dir=str(output),
                duplicate_threshold=3,
                write_sidecars=True,
                build_batches=True,
                batch_size=2,
                batch_path_contains=[],
            )
            result = MODULE.run(args)
            self.assertTrue(result["success"])
            self.assertEqual(result["counts"]["rejected_template"], 3)
            self.assertEqual(result["counts"]["verified"], 1)
            self.assertEqual(result["counts"]["requires_resample"], 1)
            self.assertEqual(result["resample_required_count"], 1)
            self.assertEqual(result["batch_count"], 2)
            first_batch = json.loads(Path(result["batches"][0]).read_text(encoding="utf-8"))
            self.assertNotIn("file_path", first_batch["clips"][0])
            self.assertIn("restage_visual_review.py --apply", first_batch["instructions"])
            self.assertIn("review_1920", first_batch["instructions"])
            report = (output / "verified_visual_report.md").read_text(encoding="utf-8")
            self.assertIn("A red tram crosses a wet city intersection", report)
            sidecars = list((root / "clips").glob("*/quality_verification.json"))
            self.assertEqual(len(sidecars), 5)

    def test_audit_downgrades_verified_result_with_incomplete_frame_observations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            output = Path(tmp) / "output"
            self._write_clip(
                root,
                "V002.mov",
                "A red tram crosses a wet intersection while two pedestrians wait near the curb.",
                verified=True,
            )
            clip_dir = root / "clips" / "v002-mov"
            (clip_dir / "frames" / "sampled_0004.jpg").write_bytes(b"frame")
            visual_path = clip_dir / "visual.json"
            visual = json.loads(visual_path.read_text(encoding="utf-8"))
            visual["verification"]["metrics"] = {"frame_count": 4}
            visual_path.write_text(json.dumps(visual), encoding="utf-8")
            args = argparse.Namespace(
                analysis_root=str(root),
                output_dir=str(output),
                duplicate_threshold=3,
                write_sidecars=False,
                build_batches=False,
                batch_size=12,
                batch_path_contains=[],
            )

            result = MODULE.run(args)

            self.assertEqual(result["counts"], {"unverified": 1})
            audit = json.loads(Path(result["audit_json"]).read_text(encoding="utf-8"))
            codes = {row["code"] for row in audit["clips"][0]["quality"]["reasons"]}
            self.assertIn("INCOMPLETE_FRAME_REVIEW", codes)
            self.assertIn("INCOMPLETE_FRAME_OBSERVATIONS", codes)

    def test_audit_rejects_fractional_frame_indices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            output = Path(tmp) / "output"
            self._write_clip(
                root,
                "V003.mov",
                "A red tram crosses a wet intersection while two pedestrians wait near the curb.",
                verified=True,
            )
            visual_path = root / "clips" / "v003-mov" / "visual.json"
            visual = json.loads(visual_path.read_text(encoding="utf-8"))
            visual["evidence"]["reviewed_frame_indices"][2] = 3.5
            visual["evidence"]["frame_observations"][2]["frame_index"] = 3.5
            visual_path.write_text(json.dumps(visual), encoding="utf-8")
            args = argparse.Namespace(
                analysis_root=str(root),
                output_dir=str(output),
                duplicate_threshold=3,
                write_sidecars=False,
                build_batches=False,
                batch_size=2,
                batch_path_contains=[],
            )
            result = MODULE.run(args)
            self.assertEqual(result["counts"], {"unverified": 1})
            audit = json.loads(Path(result["audit_json"]).read_text(encoding="utf-8"))
            codes = {row["code"] for row in audit["clips"][0]["quality"]["reasons"]}
            self.assertIn("INCOMPLETE_FRAME_REVIEW", codes)
            self.assertIn("INCOMPLETE_FRAME_OBSERVATIONS", codes)

    def test_run_rejects_review_batches_larger_than_fifteen_clips(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                analysis_root=str(Path(tmp) / "analysis"),
                output_dir=str(Path(tmp) / "output"),
                duplicate_threshold=3,
                write_sidecars=False,
                build_batches=True,
                batch_size=16,
                batch_path_contains=[],
            )
            with self.assertRaisesRegex(ValueError, "between 1 and 15"):
                MODULE.run(args)

    def test_audit_rejects_malformed_required_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            clip_dir = root / "clips" / "broken"
            clip_dir.mkdir(parents=True)
            (clip_dir / "analysis.json").write_text("{broken", encoding="utf-8")
            args = argparse.Namespace(
                analysis_root=str(root),
                output_dir=str(Path(tmp) / "output"),
                duplicate_threshold=3,
                write_sidecars=False,
                build_batches=False,
                batch_size=12,
                batch_path_contains=[],
            )
            with self.assertRaisesRegex(ValueError, "Malformed required JSON"):
                MODULE.run(args)

    def test_audit_rejects_output_inside_clips_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "analysis"
            (root / "clips").mkdir(parents=True)
            args = argparse.Namespace(
                analysis_root=str(root),
                output_dir=str(root / "clips" / "audit-output"),
                duplicate_threshold=3,
                write_sidecars=False,
                build_batches=False,
                batch_size=12,
                batch_path_contains=[],
            )
            with self.assertRaisesRegex(ValueError, "must not be inside"):
                MODULE.run(args)
            self.assertFalse((root / "clips" / "audit-output").exists())


if __name__ == "__main__":
    unittest.main()
