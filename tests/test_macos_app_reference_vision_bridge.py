from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts import macos_app_bridge as bridge
from scripts.local_vision_job import (
    ADJUDICATOR_MODEL_ID,
    ADJUDICATOR_MODEL_REVISION,
    GEMMA_MODEL_ID,
    GEMMA_MODEL_REVISION,
    RESULT_FILENAME,
    RESULT_SCHEMA_VERSION,
)
from scripts.phase17_contracts import build_reference_mechanical_analysis
from scripts.reference_vision_plan import compare_reference_claims, reference_frame_id


class ReferenceVisionBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="montage-reference-vision-bridge-")
        self.workspace = Path(self.temp.name)
        self.run_root = self.workspace / "runs"
        self.container = self.run_root / ".reference-analysis" / "analysis-bridge-1"
        self.frames = self.container / "frames"
        self.frames.mkdir(parents=True)
        self.source = self.workspace / "reference.mov"
        self.source.write_bytes(b"reference-source")

        shots = []
        for number in range(1, 17):
            frame = self.frames / f"shot-{number}.png"
            frame.write_bytes(f"frame-{number}".encode("ascii"))
            shots.append(
                {
                    "id": f"shot-{number}",
                    "in_seconds": float(number - 1),
                    "out_seconds": float(number),
                    "frames": [
                        {
                            "time_seconds": number - 0.5,
                            "absolute_path": str(frame),
                        }
                    ],
                }
            )
        self.mechanical = build_reference_mechanical_analysis(
            self.source,
            detected_shots=shots,
            ffprobe_receipt={"tool": "synthetic", "version": "reference-vision-bridge-test"},
        )
        self.mechanical_path = self.container / "reference_mechanical_analysis.json"
        self.mechanical_path.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")

    def write_analyzer_receipt(self) -> Path:
        path = self.container / "reference_video_analyzer_receipt.json"
        receipt = {
            "schema_version": 1,
            "kind": "reference_video_analyzer_receipt",
            "adapter": "local-ffmpeg",
            "toolchain": "local ffmpeg/ffprobe",
            "audio_status": "not_analyzed",
            "reference_mechanical_analysis_path": str(self.mechanical_path),
            "reference_mechanical_analysis_sha256": self.mechanical["reference_mechanical_analysis_sha256"],
        }
        receipt["receipt_sha256"] = bridge.canonical_sha256(receipt)
        path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        return path

    def tearDown(self) -> None:
        self.temp.cleanup()

    def call(self, command: str, **params: object) -> dict:
        line = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        return json.loads(bridge.handle_line(line))

    def common(self) -> dict[str, str]:
        return {
            "workspace_root": str(self.workspace),
            "run_root": str(self.run_root),
        }

    def model_output(
        self,
        shot: dict,
        *,
        day_night: str = "day",
        people_presence: str = "present",
    ) -> dict:
        seed = shot["shot_id"]
        return {
            "frame_reads": [
                {
                    "frame_id": reference_frame_id(seed, frame["index"]),
                    "observation": f"{seed} visibly shows a concrete person and street action",
                }
                for frame in shot["frames"]
            ],
            "claims": {
                "indoor_outdoor": "outdoor",
                "day_night": day_night,
                "people_presence": people_presence,
                "camera_motion": "moving",
                "subject_motion": "moving",
                "canvas_layout": "full_frame",
                "burned_in_text": "absent",
                "severe_quality_issue": "absent",
            },
            "subject": f"{seed} visible subject",
            "action": f"{seed} visible action",
            "timing": f"{seed} visible timing progression",
            "composition": "medium_wide",
            "movement": f"{seed} visible camera movement",
            "lighting": f"{seed} visible daylight",
            "quality_control": f"{seed} visible image is usable",
            "editorial_use": "character_beat",
        }

    def write_result(self, *, conflict: bool = False, advisory: bool = False) -> Path:
        plan = bridge.build_reference_vision_plan(self.mechanical)
        shots = [shot for batch in plan["batches"] for shot in batch["shots"]]
        generator_rows = [
            {"shot_id": shot["shot_id"], "output": self.model_output(shot)}
            for shot in shots
        ]
        reviewer_rows = [
            {
                "shot_id": shot["shot_id"],
                "output": self.model_output(
                    shot,
                    day_night="night" if advisory and index == 0 else "day",
                    people_presence="absent" if conflict and index == 0 else "present",
                ),
            }
            for index, shot in enumerate(shots)
        ]
        adjudicated_rows = [
            {"shot_id": shot["shot_id"], "output": self.model_output(shot)}
            for shot in shots
        ]
        disagreements = []
        for generated, reviewed in zip(generator_rows, reviewer_rows):
            disagreements.extend(
                compare_reference_claims(
                    generated["shot_id"],
                    generated["output"]["claims"],
                    reviewed["output"]["claims"],
                )
            )
        conflicts = [row for row in disagreements if row["kind"] == "hard"]
        advisories = [row for row in disagreements if row["kind"] == "advisory"]
        result = {
            "schema_version": RESULT_SCHEMA_VERSION,
            "job_kind": "reference_frame_review",
            "job_id": "reference-analysis-bridge-1",
            "status": "review_conflict" if conflicts else "review_passed",
            "provider": "local_qwen",
            "model_id": bridge.LOCAL_QWEN_MODEL_ID,
            "model_revision": bridge.LOCAL_QWEN_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "adjudicator_model_id": ADJUDICATOR_MODEL_ID,
            "adjudicator_model_revision": ADJUDICATOR_MODEL_REVISION,
            "mechanical_analysis_path": str(self.mechanical_path.resolve()),
            "mechanical_analysis_sha256": plan["mechanical_analysis_sha256"],
            "reference_file_sha256": plan["reference_file_sha256"],
            "plan": plan,
            "generator_outputs": generator_rows,
            "blind_review_outputs": reviewer_rows,
            "adjudicated_outputs": adjudicated_rows,
            "conflicts": conflicts,
            "advisories": advisories,
        }
        path = self.container / RESULT_FILENAME
        path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return path

    def test_prepare_is_read_only_and_returns_fixed_ordered_job(self) -> None:
        before = {path: path.read_bytes() for path in self.container.rglob("*") if path.is_file()}
        response = self.call(
            "prepare_reference_vision_job",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
        )
        self.assertTrue(response["ok"], response)
        job = response["result"]
        self.assertEqual(job["job_kind"], "reference_frame_review")
        self.assertEqual(job["provider"], "local_qwen")
        self.assertEqual(job["model_id"], bridge.LOCAL_QWEN_MODEL_ID)
        self.assertEqual(job["model_revision"], bridge.LOCAL_QWEN_MODEL_REVISION)
        self.assertEqual(job["mechanical_analysis_sha256"], self.mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(job["reference_file_sha256"], self.mechanical["reference_file"]["bytes_sha256"])
        self.assertEqual(job["total_items"], 16)
        self.assertEqual([batch["batch_size"] for batch in job["plan"]["batches"]], [15, 1])
        self.assertEqual(
            [shot["shot_id"] for batch in job["plan"]["batches"] for shot in batch["shots"]],
            [shot["id"] for shot in self.mechanical["detected_shots"]],
        )
        after = {path: path.read_bytes() for path in self.container.rglob("*") if path.is_file()}
        self.assertEqual(after, before)

    def test_prepare_rejects_unknown_params_and_paths_outside_run_root(self) -> None:
        unknown = self.call(
            "prepare_reference_vision_job",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
            prompt="arbitrary prompt",
        )
        self.assertFalse(unknown["ok"], unknown)

        outside = self.workspace / "outside.json"
        outside.write_bytes(self.mechanical_path.read_bytes())
        escaped = self.call(
            "prepare_reference_vision_job",
            **self.common(),
            mechanical_analysis_path=str(outside),
        )
        self.assertFalse(escaped["ok"], escaped)

    def test_prepare_rejects_changed_frame_bytes(self) -> None:
        first_frame = Path(self.mechanical["detected_shots"][0]["frames"][0]["absolute_path"])
        first_frame.write_bytes(b"changed-after-mechanical-analysis")
        response = self.call(
            "prepare_reference_vision_job",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
        )
        self.assertFalse(response["ok"], response)
        self.assertIn("mechanical analysis", response["error"]["message"])

    def test_capabilities_advertises_prepare_command(self) -> None:
        response = self.call("capabilities")
        self.assertTrue(response["ok"], response)
        self.assertIn("inspect_reference_analysis", response["result"]["commands"])
        self.assertIn("prepare_reference_vision_job", response["result"]["commands"])
        self.assertIn("import_reference_vision_result", response["result"]["commands"])

    def test_inspect_reference_analysis_returns_canonical_source_bound_projection(self) -> None:
        receipt_path = self.write_analyzer_receipt()
        response = self.call(
            "inspect_reference_analysis",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
        )
        self.assertTrue(response["ok"], response)
        result = response["result"]
        self.assertEqual(result["analysis_id"], "analysis-bridge-1")
        self.assertEqual(result["reference_source_path"], str(self.source.resolve()))
        self.assertEqual(result["analyzer_receipt_path"], str(receipt_path))
        self.assertEqual(result["mechanical_analysis_sha256"], self.mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(len(result["shots"]), 16)
        self.assertEqual(result["understanding_status"], "mechanical_only")

    def test_inspect_reference_analysis_rejects_missing_or_tampered_receipt(self) -> None:
        missing = self.call(
            "inspect_reference_analysis",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
        )
        self.assertFalse(missing["ok"], missing)

        receipt_path = self.write_analyzer_receipt()
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["reference_mechanical_analysis_sha256"] = "0" * 64
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        tampered = self.call(
            "inspect_reference_analysis",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
        )
        self.assertFalse(tampered["ok"], tampered)

    def test_import_conflict_free_result_commits_canonical_review(self) -> None:
        result_path = self.write_result()
        response = self.call(
            "import_reference_vision_result",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
            result_path=str(result_path),
        )
        self.assertTrue(response["ok"], response)
        receipt = response["result"]
        self.assertEqual(receipt["status"], "verified")
        self.assertEqual(receipt["vision_status"], "review_passed")
        self.assertEqual(receipt["advisory_count"], 0)
        self.assertTrue(receipt["canonical_review_created"])
        self.assertTrue((self.container / "reference_frame_review.json").is_file())

    def test_import_hard_conflict_does_not_create_canonical_review(self) -> None:
        result_path = self.write_result(conflict=True)
        response = self.call(
            "import_reference_vision_result",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
            result_path=str(result_path),
        )
        self.assertTrue(response["ok"], response)
        result = response["result"]
        self.assertEqual(result["status"], "review_conflict")
        self.assertEqual(result["conflict_count"], 1)
        self.assertFalse(result["canonical_review_created"])
        self.assertFalse((self.container / "reference_frame_review.json").exists())

    def test_import_context_advisory_commits_and_reports_disagreement(self) -> None:
        result_path = self.write_result(advisory=True)
        response = self.call(
            "import_reference_vision_result",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
            result_path=str(result_path),
        )
        self.assertTrue(response["ok"], response)
        result = response["result"]
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["conflict_count"], 0)
        self.assertEqual(result["advisory_count"], 1)
        self.assertEqual(result["advisories"][0]["field"], "day_night")
        self.assertTrue(result["canonical_review_created"])

    def test_import_rejects_tampered_result_and_non_fixed_path(self) -> None:
        result_path = self.write_result()
        value = json.loads(result_path.read_text(encoding="utf-8"))
        value["generator_outputs"][0]["output"]["frame_reads"][0]["frame_id"] = "swapped"
        result_path.write_text(json.dumps(value), encoding="utf-8")
        tampered = self.call(
            "import_reference_vision_result",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
            result_path=str(result_path),
        )
        self.assertFalse(tampered["ok"], tampered)

        wrong = self.container / "another-result.json"
        wrong.write_bytes(result_path.read_bytes())
        misplaced = self.call(
            "import_reference_vision_result",
            **self.common(),
            mechanical_analysis_path=str(self.mechanical_path),
            result_path=str(wrong),
        )
        self.assertFalse(misplaced["ok"], misplaced)


if __name__ == "__main__":
    unittest.main()
