from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "stage_local_vision_validation.py"
SPEC = importlib.util.spec_from_file_location("stage_local_vision_validation", SCRIPT_PATH)
assert SPEC and SPEC.loader
stage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stage)


def report_payload() -> dict:
    return {
        "success": True,
        "analysis_version": "0.2",
        "analysis_signature": {"signature_hash": "stage-test"},
        "analysis_profile": {"depth": "standard", "vision_enabled": True},
        "analyzed_at": "2026-07-15T00:00:00Z",
        "clip": {
            "clip_id": "stage-test-clip-id",
            "clip_name": "Stage Test.mov",
            "file_path": "/offline/Stage Test.mov",
            "fps": 24.0,
            "resolution": "3840x2160",
            "media_type": "Video",
        },
        "motion": {"analysis_keyframes": []},
        "visual": {
            "success": True,
            "clip_summary": "Stale verified summary.",
            "verification": {"status": "verified", "passed": True},
        },
        "vision_committed_at": "2026-07-14T00:00:00Z",
    }


def deferred_payload(frame_path: str) -> dict:
    return {
        "success": True,
        "status": "pending_host_analysis",
        "vision_token": "fresh-token",
        "frame_count": 1,
        "frame_paths": [frame_path],
        "frame_timestamps": [0.5],
        "frame_indices": [1],
        "review_frame_profile": {"max_edge": 1920},
        "commit_action": {"params": {}},
        "host_tool_choice_hint": {"params_template": {}},
        "frame_detail_action": {"params": {}},
    }


class StageLocalVisionValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="stage-local-vision-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.addCleanup(stage.analysis_store.timeline_brain_db.close_all)

    def test_restage_clears_stale_evidence_and_refreshes_db_index(self) -> None:
        source_clip = self.temp / "source" / "clips" / "stage-test.mov-abcdef123456"
        source_frames = source_clip / "frames"
        source_frames.mkdir(parents=True)
        source_frame = source_frames / "sampled_0001.jpg"
        source_frame.write_bytes(b"immutable-placeholder")
        source_report = source_clip / "analysis.json"
        source_report.write_text(json.dumps(report_payload()), encoding="utf-8")

        output_root = self.temp / "staged"
        stage_clip = output_root / "clips" / source_clip.name
        stage_clip.mkdir(parents=True)
        stale_report = report_payload()
        stage.write_json(stage_clip / "analysis.json", stale_report)
        stage.analysis_store.ingest_report(
            str(output_root), stale_report, clip_dir=str(stage_clip)
        )
        stage.media_analysis.build_analysis_index(str(output_root))
        for name in (
            "candidate_visual.json",
            "clip_analysis_markers.json",
            "detail_crop_observations.json",
            "detail_frame_observations.json",
            "local_frame_observations.json",
            "quality_verification.json",
            "visual.json",
            "vision_job.json",
        ):
            (stage_clip / name).write_text("{}", encoding="utf-8")

        payload = deferred_payload(str(source_frame))
        with mock.patch.object(
            stage.media_analysis,
            "build_host_chat_paths_payload",
            return_value=copy.deepcopy(payload),
        ):
            result = stage.stage_report(source_report, output_root)

        self.assertTrue(result["db_ingest"]["success"], result)
        self.assertTrue(result["index"]["success"], result)
        staged = stage.read_json(stage_clip / "analysis.json")
        self.assertEqual(staged["vision_status"], "pending_host_analysis")
        self.assertNotIn("vision_committed_at", staged)
        self.assertEqual((stage_clip / "frames").resolve(), source_frames.resolve())
        self.assertTrue((stage_clip / "vision_job.json").is_file())
        for name in (
            "candidate_visual.json",
            "clip_analysis_markers.json",
            "detail_crop_observations.json",
            "detail_frame_observations.json",
            "local_frame_observations.json",
            "quality_verification.json",
            "visual.json",
        ):
            self.assertFalse((stage_clip / name).exists(), name)

        canonical = stage.analysis_store.export_report(
            str(output_root), "stage-test-clip-id"
        )
        self.assertEqual(canonical["vision_status"], "pending_host_analysis")
        self.assertNotIn("clip_summary", canonical["visual"])
        conn = sqlite3.connect(output_root / "index.sqlite")
        try:
            visual_available = conn.execute(
                "SELECT visual_available FROM clips WHERE clip_id = ?",
                ("stage-test-clip-id",),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(visual_available, 0)

    def test_find_reports_rejects_duplicate_clip_names(self) -> None:
        root = self.temp / "analysis"
        for suffix in ("one", "two"):
            clip_dir = root / "clips" / suffix
            clip_dir.mkdir(parents=True)
            (clip_dir / "analysis.json").write_text(
                json.dumps({"clip": {"clip_name": "Duplicate.mov"}}),
                encoding="utf-8",
            )

        with self.assertRaisesRegex(ValueError, "ambiguous"):
            stage.find_reports(root, ["Duplicate.mov"])

        with self.assertRaisesRegex(ValueError, "must not be repeated"):
            stage.find_reports(root, ["Duplicate.mov", "Duplicate.mov"])


if __name__ == "__main__":
    unittest.main()
