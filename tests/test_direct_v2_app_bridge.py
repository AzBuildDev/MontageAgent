from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.candidate_geometry_plan import write_json
from scripts.direct_v2_cut import build_cut_plan
from scripts import macos_app_bridge as bridge
from scripts.native_video_retrieval_v2 import sha256_file


class DirectV2AppBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        pointer = self.root / "semantic_databases/native-video-retrieval-v2-active.json"
        pointer.parent.mkdir()
        pointer.write_text("{}", encoding="utf-8")
        self.review = {
            "candidate_id": "clip:0", "source_path": str(self.media / "clip.mp4"),
            "source_sha256": "a" * 64, "database_sha256": "b" * 64,
            "segment_index": 0, "frames": [],
            "cut": {
                "decision": "accept", "orientation": "normal", "score": 8,
                "beat": "opening", "source_in_seconds": 1.0,
                "source_out_seconds": 3.0, "description": "A snowy coast",
                "frame_reads": [{"frame_id": "frame-1", "observation": "Snowy coastline"}],
            },
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _prepare(self) -> dict:
        def fake_review(pointer, source_root, output, *, idea, token, limit):
            self.assertEqual(source_root, self.media)
            self.assertEqual(idea, "winter coast")
            self.assertEqual(token, "test-token")
            plan = build_cut_plan([self.review], selected_ids=["clip:0"])
            write_json(output / "reviews.json", {"idea": idea, "reviews": [self.review]})
            write_json(output / "sequence.json", {"candidate_ids": ["clip:0"], "rationale": "one shot"})
            write_json(output / "cut-plan.json", plan)
            return plan

        with (
            patch.object(bridge, "run_review", side_effect=fake_review),
            patch.object(bridge, "rough_select", return_value=[{
                "candidate_id": "clip:0", "disputed_facts": [{"field": "camera_motion.model_state", "value": "moving"}],
            }]),
            patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "test-token"}),
        ):
            return bridge._prepare_direct_v2_edit_command({
                "workspace_root": str(self.root), "media_root": str(self.media),
                "idea": "winter coast", "candidate_limit": 8,
            }, self.root)

    def test_prepare_never_edits_and_execute_requires_exact_plan_approval(self):
        prepared = self._prepare()
        self.assertEqual(prepared["status"], "cut_plan_ready")
        self.assertFalse(prepared["editing_authorized"])
        self.assertTrue(prepared["human_confirmation_required"])
        self.assertEqual(prepared["shots"][0]["windows_disputed_facts"][0]["field"], "camera_motion.model_state")
        self.assertEqual(prepared["shots"][0]["deepseek_frame_reads"][0]["frame_id"], "frame-1")
        self.assertEqual(prepared["plan_sha256"], sha256_file(Path(prepared["plan_path"])))

        async def fake_execute(plan, *, pointer_path, config_path, project_name, output_root):
            self.assertEqual(plan["shots"][0]["candidate_id"], "clip:0")
            self.assertTrue(project_name.startswith("_mcp_Direct_V2_"))
            self.assertEqual(output_root, Path(prepared["plan_path"]).parent)
            return {
                "status": "assembled_verified", "project": {"name": project_name},
                "working_timeline": {"name": "Hokkaido Direct Cut"},
                "timeline_items": [{"id": "item"}],
                "project_export": str(output_root / (project_name + ".drp")),
            }

        with (
            patch("scripts.direct_v2_resolve.validate_cut_plan"),
            patch("scripts.direct_v2_resolve.execute_cut", side_effect=fake_execute),
        ):
            async def from_mcp_event_loop():
                return bridge._execute_direct_v2_edit_command({
                    "workspace_root": str(self.root), "plan_path": prepared["plan_path"],
                    "plan_sha256": prepared["plan_sha256"],
                }, self.root)

            result = asyncio.run(from_mcp_event_loop())
        self.assertEqual(result["status"], "assembled_verified")
        self.assertEqual(result["shot_count"], 1)
        self.assertFalse(result["editing_authorized"])
        self.assertTrue(result["human_confirmation_required"])

        with self.assertRaisesRegex(Exception, "changed after approval"):
            bridge._execute_direct_v2_edit_command({
                "workspace_root": str(self.root), "plan_path": prepared["plan_path"],
                "plan_sha256": "0" * 64,
            }, self.root)

    def test_edited_plan_with_matching_new_hash_still_fails_review_binding(self):
        prepared = self._prepare()
        plan_path = Path(prepared["plan_path"])
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        plan["shots"][0]["description"] = "forged scene"
        write_json(plan_path, plan)
        with self.assertRaisesRegex(Exception, "differs from reviewed"):
            bridge._execute_direct_v2_edit_command({
                "workspace_root": str(self.root), "plan_path": str(plan_path),
                "plan_sha256": sha256_file(plan_path),
            }, self.root)

    def test_no_token_or_missing_media_root_cannot_prepare(self):
        with patch.dict("os.environ", {"ANTHROPIC_AUTH_TOKEN": "", "DEEPSEEK_API_KEY": ""}):
            with self.assertRaisesRegex(Exception, "credential is missing"):
                bridge._prepare_direct_v2_edit_command({
                    "workspace_root": str(self.root), "media_root": str(self.media),
                    "idea": "winter coast", "candidate_limit": 8,
                }, self.root)
        with self.assertRaisesRegex(Exception, "existing absolute directory"):
            bridge._prepare_direct_v2_edit_command({
                "workspace_root": str(self.root), "media_root": "/missing/media",
                "idea": "winter coast", "candidate_limit": 8,
            }, self.root)


if __name__ == "__main__":
    unittest.main()
