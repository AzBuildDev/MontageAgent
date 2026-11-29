from __future__ import annotations

import importlib.util
import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "local_semantic_pipeline.py"
SEARCH_PATH = PROJECT_ROOT / "scripts" / "semantic_search.py"

SPEC = importlib.util.spec_from_file_location("local_semantic_pipeline", SCRIPT_PATH)
assert SPEC and SPEC.loader
pipeline = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pipeline)

SEARCH_SPEC = importlib.util.spec_from_file_location("semantic_search", SEARCH_PATH)
assert SEARCH_SPEC and SEARCH_SPEC.loader
semantic_search = importlib.util.module_from_spec(SEARCH_SPEC)
SEARCH_SPEC.loader.exec_module(semantic_search)


def fake_probe(duration: float = 10.0) -> dict:
    return {
        "success": True,
        "raw": {},
        "summary": {
            "format": {"duration_seconds": duration, "size_bytes": 10},
            "video": [{"width": 3840, "height": 2160, "duration_seconds": duration}],
            "audio": [],
            "chapters": [],
        },
    }


def fake_extract(_source: Path, output: Path, *, time_seconds: float | None, media_type: str) -> dict:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(f"frame {media_type} {time_seconds}".encode("utf-8"))
    return {"success": True, "output": str(output)}


def fake_review(source: Path, output: Path, max_edge: int = 1920) -> dict:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(source.read_bytes() + b" review")
    return {"success": True, "output": str(output), "max_edge": max_edge}


class FakeVisionUnavailable:
    DEFAULT_VISION_MODEL = "qwen3-vl:8b-instruct"

    @staticmethod
    def status(model: str | None = None) -> dict:
        return {"success": False, "error": "not running"}


class FakeVisionAvailable:
    DEFAULT_VISION_MODEL = "qwen3-vl:8b-instruct"
    SYSTEM_PROMPT = "fake grounded frame prompt"
    FRAME_OBSERVATION_SCHEMA = {"type": "object", "version": 1}
    INFERENCE_OPTIONS = {"temperature": 0, "num_ctx": 8192}
    KEEP_ALIVE = "15m"
    THINK = False
    MAX_BATCH_FRAMES = 15
    unload_calls: list[str] = []

    @staticmethod
    def status(model: str | None = None) -> dict:
        return {"success": True, "model": model or FakeVisionAvailable.DEFAULT_VISION_MODEL}

    @classmethod
    def unload_model(cls, *, model: str | None = None, **_: object) -> dict:
        selected = model or cls.DEFAULT_VISION_MODEL
        cls.unload_calls.append(selected)
        return {"success": True, "local_only": True, "model": selected, "done": True}

    @staticmethod
    def inspect_frames(
        frame_paths: list[str],
        *,
        timestamps: list[float | None],
        frame_indices: list[int],
        model: str | None = None,
        timeout_per_frame: int = 300,
        parallelism: int = 1,
    ) -> dict:
        frames = []
        for path, timestamp, index in zip(frame_paths, timestamps, frame_indices):
            frames.append(
                {
                    "success": True,
                    "frame_index": index,
                    "time_seconds": timestamp,
                    "image_path": path,
                    "image_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                    "observation": {
                        "summary": f"snow street walking frame {index}",
                        "time_of_day": "day",
                        "setting": "outdoor",
                        "facts": ["snow", "street", "person walking"],
                        "people_count": 1,
                        "visible_subjects": ["snow street", "person"],
                        "actions": ["walking"],
                        "scene": "winter street",
                        "composition": "wide exterior",
                        "camera_view": "eye-level",
                        "lighting": "overcast daylight",
                        "quality_issues": ["none"],
                        "visible_text": [{"text": "STOP", "location": "road sign", "confidence": "medium"}],
                        "uncertainties": [],
                    },
                }
            )
        return {"success": True, "frames": frames, "frame_count": len(frames)}


class TrackingVision(FakeVisionAvailable):
    calls: list[dict] = []

    @classmethod
    def reset(cls) -> None:
        cls.calls = []
        cls.unload_calls = []

    @staticmethod
    def status(model: str | None = None) -> dict:
        selected = model or TrackingVision.DEFAULT_VISION_MODEL
        return {
            "success": True,
            "model": selected,
            "resolved_model": selected,
            "model_digest": f"digest-{selected}",
        }

    @classmethod
    def inspect_frames(
        cls,
        frame_paths: list[str],
        *,
        timestamps: list[float | None],
        frame_indices: list[int],
        model: str | None = None,
        timeout_per_frame: int = 300,
        parallelism: int = 1,
    ) -> dict:
        cls.calls.append({"frame_paths": list(frame_paths), "model": model})
        result = super().inspect_frames(
            frame_paths,
            timestamps=timestamps,
            frame_indices=frame_indices,
            model=model,
            timeout_per_frame=timeout_per_frame,
            parallelism=parallelism,
        )
        selected = model or cls.DEFAULT_VISION_MODEL
        for frame in result["frames"]:
            frame["model"] = selected
            frame["observation"]["summary"] = f"{selected} frame {frame['frame_index']}"
        return result


class DifferentPromptVision(TrackingVision):
    SYSTEM_PROMPT = "different fake grounded frame prompt"


class DifferentInferenceVision(TrackingVision):
    INFERENCE_OPTIONS = {"temperature": 0, "num_ctx": 4096}


class FlappingVision(TrackingVision):
    available = False

    @classmethod
    def status(cls, model: str | None = None) -> dict:
        selected = model or cls.DEFAULT_VISION_MODEL
        if not cls.available:
            return {"success": False, "model": selected, "error": "temporarily unavailable"}
        return {
            "success": True,
            "model": selected,
            "resolved_model": selected,
            "model_digest": f"digest-{selected}",
        }


class UnloadFailVision(TrackingVision):
    @classmethod
    def unload_model(cls, *, model: str | None = None, **_: object) -> dict:
        selected = model or cls.DEFAULT_VISION_MODEL
        cls.unload_calls.append(selected)
        return {
            "success": False,
            "local_only": True,
            "model": selected,
            "error": "simulated unload failure",
        }


class FakeMachineReviewer:
    DEFAULT_REVIEW_MODEL = "gemma4:12b"

    @staticmethod
    def review_runtime_configuration(_local_vision: object, model: str | None = None) -> tuple[dict, dict]:
        selected = model or FakeMachineReviewer.DEFAULT_REVIEW_MODEL
        runtime = {
            "model_tag": selected,
            "model_digest": f"digest-{selected}",
            "model_family": "gemma4",
            "prompt_sha256": "review-prompt-sha",
            "schema_sha256": "review-schema-sha",
            "available": True,
            "local_only": True,
        }
        return runtime, {"success": True, "local_only": True}

    @staticmethod
    def independent_model_error(generator_runtime: dict, reviewer_runtime: dict) -> str | None:
        if generator_runtime.get("model_tag") == reviewer_runtime.get("model_tag"):
            return "review model must differ from the generator model"
        if generator_runtime.get("model_digest") == reviewer_runtime.get("model_digest"):
            return "review model digest must differ from the generator digest"
        return None

    @classmethod
    def review_frames(
        cls,
        _local_vision: object,
        frame_rows: list[dict],
        *,
        generator_runtime: dict,
        review_model: str | None = None,
        frame_policy: str = "all",
        escalation_policy: str = "original",
        **_: object,
    ) -> dict:
        candidates = [row for row in frame_rows if isinstance((row.get("vision") or {}).get("observation"), dict)]
        selected = candidates
        if frame_policy != "all" and len(candidates) > 3:
            selected = [candidates[0], candidates[len(candidates) // 2], candidates[-1]]
        selected_model = review_model or cls.DEFAULT_REVIEW_MODEL
        frame_results = []
        for row in selected:
            observation = row["vision"]["observation"]
            frame_results.append(
                {
                    "frame_index": row["index"],
                    "status": "pass",
                    "generator_observation": observation,
                    "reviewer_observation": observation,
                    "comparison": {"verdict": "pass", "conflicts": [], "unconfirmed": []},
                    "explanation": None,
                }
            )
        coverage = len(selected) / len(candidates) if candidates else 0.0
        status = "machine_reviewed" if frame_policy == "all" and coverage == 1.0 else "needs_review"
        manifest_sha256, manifest_error = pipeline.semantic_frame_contract.frame_manifest_sha256(candidates)
        if manifest_error:
            raise AssertionError(manifest_error)
        return {
            "success": True,
            "status": status,
            "started_at": "2026-07-22T00:00:00Z",
            "completed_at": "2026-07-22T00:00:01Z",
            "review_model": selected_model,
            "review_model_digest": f"digest-{selected_model}",
            "review_model_family": "gemma4",
            "reviewer_runtime": cls.review_runtime_configuration(_local_vision, selected_model)[0],
            "frame_policy": frame_policy,
            "escalation_policy": escalation_policy,
            "required_frame_count": len(candidates),
            "reviewed_frame_count": len(selected),
            "escalated_frame_count": 0,
            "coverage_rate": coverage,
            "required_frame_manifest_sha256": manifest_sha256,
            "generator_frame_manifest_sha256": manifest_sha256,
            "reviewer_frame_manifest_sha256": manifest_sha256,
            "same_frame_identity_verified": True,
            "hard_conflict_count": 0,
            "mild_conflict_count": 0,
            "frame_results": frame_results,
            "wall_time_ms": 1.0,
        }


class FakeConflictReviewer(FakeMachineReviewer):
    @classmethod
    def review_frames(cls, *args: object, **kwargs: object) -> dict:
        result = super().review_frames(*args, **kwargs)
        conflict = {
            "field": "people_presence",
            "frame_index": result["frame_results"][0]["frame_index"],
            "generator_value": 1,
            "reviewer_value": 0,
            "severity": "hard",
            "reason": "visible-person presence disagreement",
        }
        result["status"] = "rejected_machine_conflict"
        result["hard_conflict_count"] = 1
        result["frame_results"][0]["status"] = "fail"
        result["frame_results"][0]["comparison"] = {
            "verdict": "fail",
            "conflicts": [conflict],
            "unconfirmed": [],
        }
        result["frame_results"][0]["explanation"] = {
            "success": True,
            "explanation": {"conflict_explanations": [], "uncertainties": []},
        }
        return result


class FakeFailedReviewer(FakeMachineReviewer):
    @classmethod
    def review_frames(cls, *args: object, **kwargs: object) -> dict:
        result = super().review_frames(*args, **kwargs)
        result.update({"success": False, "status": "unverified", "error": "review failed"})
        return result


class FakeUnavailableReviewer(FakeMachineReviewer):
    @staticmethod
    def review_runtime_configuration(_local_vision: object, model: str | None = None) -> tuple[dict, dict]:
        selected = model or FakeUnavailableReviewer.DEFAULT_REVIEW_MODEL
        return (
            {
                "model_tag": selected,
                "model_digest": None,
                "model_family": "gemma4",
                "available": False,
                "local_only": True,
            },
            {"success": False, "local_only": True, "error": "model missing"},
        )


class LocalSemanticPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="local-semantic-pipeline-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.input_dir = self.temp / "input"
        self.output_dir = self.temp / "index"
        self.input_dir.mkdir()
        self.source = self.input_dir / "clip one.mp4"
        self.source.write_bytes(b"fake video bytes")
        # Fake media/model tests must not depend on the developer's real disk.
        # Keep the production capacity guard active with a controlled device
        # reading; the low-capacity regressions override it explicitly.
        capacity = mock.patch.object(pipeline, "free_disk_gib", return_value=64.0)
        capacity.start()
        self.addCleanup(capacity.stop)

    def build(
        self,
        *,
        vision: object,
        profile: str = "standard",
        vision_mode: str = "auto",
        model: str | None = None,
        include_images: bool = True,
        machine_review_mode: str = "off",
        review_model: str | None = None,
        review_frame_policy: str = "all",
        machine_reviewer: object = FakeMachineReviewer,
        sampling_intensity: str | None = None,
        duration: float = 10.0,
        scene_cut_times: list[float] | None = None,
    ) -> dict:
        with (
            mock.patch.object(pipeline, "ffprobe", return_value=fake_probe(duration)),
            mock.patch.object(
                pipeline,
                "detect_scene_changes",
                return_value={"success": True, "cut_times": scene_cut_times or [], "threshold": 0.3},
            ),
            mock.patch.object(pipeline, "extract_frame", side_effect=fake_extract),
            mock.patch.object(pipeline, "create_review_frame", side_effect=fake_review),
            mock.patch.object(pipeline, "local_vision", vision),
            mock.patch.object(pipeline, "local_machine_review", machine_reviewer),
        ):
            return pipeline.build_index(
                input_dir=self.input_dir,
                output_root=self.output_dir,
                profile=profile,
                sampling_intensity=sampling_intensity,
                vision_mode=vision_mode,
                model=model,
                include_images=include_images,
                machine_review_mode=machine_review_mode,
                review_model=review_model,
                review_frame_policy=review_frame_policy,
            )

    def test_standard_without_vision_indexes_but_stays_unverified(self) -> None:
        manifest = self.build(vision=FakeVisionUnavailable)

        self.assertTrue(manifest["success"], manifest)
        self.assertEqual(manifest["verification_counts"]["unverified"], 1)
        clip_dir = Path(manifest["clips"][0]["clip_dir"])
        quality = json.loads((clip_dir / "quality_verification.json").read_text(encoding="utf-8"))
        self.assertEqual(quality["status"], "unverified")
        self.assertIn("local vision unavailable", quality["notes"])

        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            row = conn.execute("SELECT verification_status FROM media_files").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "unverified")

    def test_vision_observations_are_written_to_sqlite_and_searchable(self) -> None:
        manifest = self.build(vision=FakeVisionAvailable)
        self.assertTrue(manifest["success"], manifest)

        result = semantic_search.search(
            self.output_dir / "semantic-index.sqlite",
            "snow walking",
            limit=5,
            status="any",
        )
        self.assertEqual(result["count"], 1, result)
        self.assertIn("snow street walking", result["results"][0]["summary"])
        self.assertEqual(result["results"][0]["verification_status"], "unverified")

        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            frame_count = conn.execute("SELECT COUNT(*) FROM frame_observations").fetchone()[0]
            text_count = conn.execute("SELECT COUNT(*) FROM visible_text WHERE text = 'STOP'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(frame_count, 9)
        self.assertEqual(text_count, 9)

    def test_sampling_intensities_are_bounded_and_content_aware(self) -> None:
        source = self.source
        with mock.patch.object(
            pipeline,
            "detect_scene_changes",
            return_value={"success": True, "cut_times": [10.0, 20.0, 30.0, 40.0, 50.0], "threshold": 0.27},
        ):
            economy, economy_report = pipeline.content_aware_sample_times(source, 60.0, "video", "economy")
            standard, standard_report = pipeline.content_aware_sample_times(source, 60.0, "video", "standard")
            deep, deep_report = pipeline.content_aware_sample_times(source, 60.0, "video", "deep")
        self.assertEqual(len(economy), 9)
        self.assertGreater(len(standard), len(economy))
        self.assertLessEqual(len(standard), 48)
        self.assertGreaterEqual(len(deep), len(standard))
        self.assertLessEqual(len(deep), 80)
        self.assertEqual(standard_report["detected_cut_count"], 5)
        self.assertEqual(deep_report["strategy"], "adaptive_capped")

    def test_standard_sampling_without_cuts_stays_base_and_deterministic(self) -> None:
        with mock.patch.object(
            pipeline,
            "detect_scene_changes",
            return_value={"success": True, "cut_times": [], "threshold": 0.3},
        ):
            first, first_report = pipeline.content_aware_sample_times(self.source, 10.0, "video", "standard")
            second, second_report = pipeline.content_aware_sample_times(self.source, 10.0, "video", "standard")

        first_times = [row["time_seconds"] for row in first]
        self.assertEqual(len(first), 9)
        self.assertEqual(first, second)
        self.assertEqual(first_report, second_report)
        self.assertEqual(first_times, sorted(set(first_times)))
        self.assertTrue(all(0.0 <= value < 10.0 for value in first_times))
        self.assertEqual(first_report["detected_cut_count"], 0)

    def test_sampling_records_scene_detection_failure_without_claiming_success(self) -> None:
        with mock.patch.object(
            pipeline,
            "detect_scene_changes",
            return_value={"success": False, "error": "ffmpeg scene detection failed", "cut_times": []},
        ):
            rows, report = pipeline.content_aware_sample_times(self.source, 30.0, "video", "standard")

        self.assertEqual(len(rows), 9)
        self.assertFalse(report["scene_detection"]["success"])
        self.assertIn("ffmpeg scene detection failed", report["scene_detection"]["error"])
        self.assertEqual(report["detected_cut_count"], 0)

    @unittest.skipIf(shutil.which("ffmpeg") is None, "ffmpeg not available")
    def test_real_ffmpeg_scene_detection_finds_abrupt_cuts(self) -> None:
        video = self.temp / "scene-test.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:size=160x90:rate=5:duration=1",
                "-f",
                "lavfi",
                "-i",
                "color=c=white:size=160x90:rate=5:duration=1",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:size=160x90:rate=5:duration=1",
                "-filter_complex",
                "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p",
                str(video),
            ],
            check=True,
        )

        detection = pipeline.detect_scene_changes(video, 3.0)

        self.assertTrue(detection["success"], detection)
        self.assertEqual([round(value, 1) for value in detection["cut_times"]], [1.0, 2.0])
        self.assertEqual(detection["source"], "ffmpeg_scene_score")

    def test_dynamic_dual_model_run_uses_identical_batched_frames(self) -> None:
        TrackingVision.reset()
        manifest = self.build(
            vision=TrackingVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
            machine_reviewer=pipeline.local_machine_review,
            sampling_intensity="deep",
            duration=60.0,
            scene_cut_times=[10.0, 20.0, 30.0, 40.0, 50.0],
        )
        self.assertTrue(manifest["success"], manifest)
        clip_dir = Path(manifest["clips"][0]["clip_dir"])
        receipt = json.loads((clip_dir / "machine_review.json").read_text(encoding="utf-8"))
        self.assertTrue(receipt["same_frame_identity_verified"])
        self.assertGreater(receipt["required_frame_count"], 15)
        qwen_paths = [
            path
            for call in TrackingVision.calls
            if call["model"] == "qwen3-vl:8b-instruct"
            for path in call["frame_paths"]
        ]
        gemma_paths = [
            path
            for call in TrackingVision.calls
            if call["model"] == "gemma4:12b"
            for path in call["frame_paths"]
        ]
        self.assertEqual(qwen_paths, gemma_paths)
        self.assertEqual(len(qwen_paths), receipt["required_frame_count"])

    def test_second_run_reuses_current_clip_without_extracting_frames(self) -> None:
        first = self.build(vision=FakeVisionAvailable)
        self.assertTrue(first["success"], first)

        with (
            mock.patch.object(pipeline, "ffprobe", return_value=fake_probe()),
            mock.patch.object(pipeline, "extract_frame", side_effect=AssertionError("should not extract")),
            mock.patch.object(pipeline, "create_review_frame", side_effect=AssertionError("should not review")),
            mock.patch.object(pipeline, "local_vision", FakeVisionAvailable),
        ):
            second = pipeline.build_index(
                input_dir=self.input_dir,
                output_root=self.output_dir,
                profile="standard",
                vision_mode="auto",
                model=None,
                include_images=True,
            )

        self.assertTrue(second["success"], second)
        self.assertEqual(second["processed_count"], 1)
        clip_json = json.loads(
            (Path(second["clips"][0]["clip_dir"]) / "clip.json").read_text(encoding="utf-8")
        )
        self.assertEqual(clip_json["source_sha256"], pipeline.sha256_file(self.source))

    def test_switching_models_invalidates_cache_and_records_provenance(self) -> None:
        TrackingVision.reset()
        first = self.build(vision=TrackingVision, model="model-a:8b")
        second = self.build(vision=TrackingVision, model="model-b:8b")

        self.assertTrue(first["success"], first)
        self.assertTrue(second["success"], second)
        self.assertEqual([call["model"] for call in TrackingVision.calls], ["model-a:8b", "model-b:8b"])
        clip_json = json.loads(
            (Path(second["clips"][0]["clip_dir"]) / "clip.json").read_text(encoding="utf-8")
        )
        self.assertEqual(clip_json["analysis_fingerprint"]["model_tag"], "model-b:8b")
        self.assertEqual(clip_json["analysis_fingerprint"]["model_digest"], "digest-model-b:8b")
        self.assertRegex(clip_json["analysis_fingerprint"]["prompt_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(clip_json["analysis_fingerprint"]["schema_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(clip_json["analysis_fingerprint"]["frame_set_sha256"], r"^[0-9a-f]{64}$")

        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            rows = conn.execute(
                "SELECT model_tag, model_digest, cache_fingerprint, frame_set_sha256 FROM analysis_runs ORDER BY started_at"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual({row[0] for row in rows}, {"model-a:8b", "model-b:8b"})
        self.assertTrue(all(row[1] and row[2] and row[3] for row in rows))

    def test_prompt_and_inference_changes_each_invalidate_cache(self) -> None:
        TrackingVision.reset()
        first = self.build(vision=TrackingVision, model="model-a:8b")
        second = self.build(vision=DifferentPromptVision, model="model-a:8b")
        third = self.build(vision=DifferentInferenceVision, model="model-a:8b")

        self.assertTrue(first["success"], first)
        self.assertTrue(second["success"], second)
        self.assertTrue(third["success"], third)
        self.assertEqual(len(TrackingVision.calls), 3)

    def test_review_frame_tamper_invalidates_cache(self) -> None:
        TrackingVision.reset()
        first = self.build(vision=TrackingVision, model="model-a:8b")
        self.assertTrue(first["success"], first)
        clip_json = json.loads(
            (Path(first["clips"][0]["clip_dir"]) / "clip.json").read_text(encoding="utf-8")
        )
        Path(clip_json["frames"][0]["review_path"]).write_bytes(b"tampered review frame")

        second = self.build(vision=TrackingVision, model="model-a:8b")
        self.assertTrue(second["success"], second)
        self.assertEqual(len(TrackingVision.calls), 2)
        self.assertFalse(second["analysis_configuration"]["configuration_sha256"] == "")

    def test_model_becoming_available_invalidates_unavailable_cache(self) -> None:
        TrackingVision.reset()
        FlappingVision.available = False
        first = self.build(vision=FlappingVision, model="model-a:8b")
        FlappingVision.available = True
        second = self.build(vision=FlappingVision, model="model-a:8b")

        self.assertTrue(first["success"], first)
        self.assertTrue(second["success"], second)
        self.assertEqual(len(TrackingVision.calls), 1)
        clip_json = json.loads(
            (Path(second["clips"][0]["clip_dir"]) / "clip.json").read_text(encoding="utf-8")
        )
        self.assertIn("local vision complete", clip_json["verification_notes"])
        self.assertTrue(clip_json["vision_receipt"]["success"])

    def test_init_db_migrates_legacy_analysis_runs_schema(self) -> None:
        db_path = self.temp / "legacy" / "semantic-index.sqlite"
        db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                """
                CREATE TABLE analysis_runs (
                  run_id TEXT PRIMARY KEY,
                  clip_id TEXT NOT NULL,
                  pipeline_version TEXT NOT NULL,
                  profile TEXT NOT NULL,
                  started_at TEXT NOT NULL,
                  completed_at TEXT,
                  status TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        pipeline.init_db(db_path)
        conn = sqlite3.connect(db_path)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(analysis_runs)")}
            schema_version = conn.execute(
                "SELECT value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertTrue(
            {
                "model_tag",
                "model_digest",
                "prompt_sha256",
                "schema_sha256",
                "frame_set_sha256",
                "inference_json",
                "vision_mode",
                "cache_fingerprint",
                "wall_time_ms",
                "reused",
            }.issubset(columns)
        )
        self.assertEqual(schema_version, pipeline.SCHEMA_VERSION)

    def test_inventory_profile_does_not_generate_frames(self) -> None:
        manifest = self.build(vision=FakeVisionAvailable, profile="inventory")
        self.assertTrue(manifest["success"], manifest)
        clip_dir = Path(manifest["clips"][0]["clip_dir"])
        self.assertFalse((clip_dir / "frames").exists())
        self.assertEqual(manifest["verification_counts"]["unverified"], 1)

    def test_default_output_uses_project_semantic_databases_folder(self) -> None:
        temporary_database_root = self.temp / "semantic_databases"
        with (
            mock.patch.object(pipeline, "DEFAULT_DATABASE_ROOT", temporary_database_root),
            mock.patch.object(pipeline, "ffprobe", return_value=fake_probe()),
            mock.patch.object(pipeline, "extract_frame", side_effect=fake_extract),
            mock.patch.object(pipeline, "create_review_frame", side_effect=fake_review),
            mock.patch.object(pipeline, "local_vision", FakeVisionUnavailable),
        ):
            expected = pipeline.default_output_root(self.input_dir)
            manifest = pipeline.build_index(
                input_dir=self.input_dir,
                output_root=None,
                profile="inventory",
                vision_mode="auto",
                model=None,
                include_images=True,
            )

        self.assertTrue(manifest["success"], manifest)
        self.assertTrue(manifest["default_output"])
        self.assertEqual(Path(manifest["output_root"]), expected)
        self.assertTrue((expected / "semantic-index.sqlite").is_file())
        shutil.rmtree(expected, ignore_errors=True)

    def test_legacy_resolve_analysis_output_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "disabled legacy Resolve/MCP"):
            pipeline.build_index(
                input_dir=self.input_dir,
                output_root=pipeline.LEGACY_RESOLVE_ANALYSIS_ROOT / "legacy",
                profile="inventory",
                vision_mode="off",
                model=None,
                include_images=True,
            )

    def test_search_rejects_legacy_resolve_analysis_index(self) -> None:
        legacy = pipeline.LEGACY_RESOLVE_ANALYSIS_ROOT / "2026-248ed1cd3d" / "index.sqlite"
        with self.assertRaisesRegex(ValueError, "Legacy Resolve/MCP"):
            semantic_search.validate_semantic_index_path(legacy)

    def test_exclude_images_skips_still_files(self) -> None:
        still = self.input_dir / "still.jpg"
        still.write_bytes(b"fake image bytes")
        with (
            mock.patch.object(pipeline, "ffprobe", return_value=fake_probe()),
            mock.patch.object(pipeline, "extract_frame", side_effect=fake_extract),
            mock.patch.object(pipeline, "create_review_frame", side_effect=fake_review),
            mock.patch.object(pipeline, "local_vision", FakeVisionUnavailable),
        ):
            manifest = pipeline.build_index(
                input_dir=self.input_dir,
                output_root=self.output_dir,
                profile="inventory",
                vision_mode="off",
                model=None,
                include_images=False,
            )

        self.assertTrue(manifest["success"], manifest)
        self.assertFalse(manifest["include_images"])
        self.assertEqual(manifest["discovered_media_counts"]["image"], 1)
        self.assertEqual(manifest["skipped_image_count"], 1)
        self.assertEqual(manifest["processed_count"], 1)
        self.assertEqual(manifest["clips"][0]["file_name"], "clip one.mp4")

    def test_include_then_exclude_images_removes_stale_image_artifacts(self) -> None:
        still = self.input_dir / "still.jpg"
        still.write_bytes(b"fake image bytes")
        included = self.build(vision=FakeVisionAvailable, include_images=True)
        self.assertTrue(included["success"], included)
        image_clip = next(row for row in included["clips"] if row["media_type"] == "image")
        image_clip_dir = Path(image_clip["clip_dir"])
        self.assertTrue((image_clip_dir / "local_vision_receipt.json").is_file())

        excluded = self.build(vision=TrackingVision, include_images=False)
        self.assertTrue(excluded["success"], excluded)
        self.assertFalse(image_clip_dir.exists())
        self.assertGreaterEqual(excluded["excluded_image_count"], 1)

        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            image_count = conn.execute("SELECT COUNT(*) FROM media_files WHERE media_type = 'image'").fetchone()[0]
            image_frames = conn.execute(
                "SELECT COUNT(*) FROM frame_observations WHERE clip_id = ?", (image_clip["clip_id"],)
            ).fetchone()[0]
            image_fts = conn.execute(
                "SELECT COUNT(*) FROM shots_fts WHERE clip_id = ?", (image_clip["clip_id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((image_count, image_frames, image_fts), (0, 0, 0))
        self.assertEqual(
            semantic_search.search(
                self.output_dir / "semantic-index.sqlite", "snow walking", limit=20, status="any"
            )["count"],
            1,
        )

    def test_exclude_then_include_images_reindexes_image(self) -> None:
        still = self.input_dir / "still.jpg"
        still.write_bytes(b"fake image bytes")
        TrackingVision.reset()
        excluded = self.build(vision=TrackingVision, include_images=False)
        included = self.build(vision=TrackingVision, include_images=True)

        self.assertTrue(excluded["success"], excluded)
        self.assertTrue(included["success"], included)
        self.assertEqual(sum(row["media_type"] == "image" for row in included["clips"]), 1)
        image_calls = [path for call in TrackingVision.calls for path in call["frame_paths"] if "still-" in path]
        self.assertEqual(len(image_calls), 1)

    def test_exclude_images_never_sends_image_path_to_vision(self) -> None:
        (self.input_dir / "still.jpg").write_bytes(b"fake image bytes")
        TrackingVision.reset()
        manifest = self.build(vision=TrackingVision, include_images=False)

        self.assertTrue(manifest["success"], manifest)
        sent_paths = [path for call in TrackingVision.calls for path in call["frame_paths"]]
        self.assertTrue(sent_paths)
        self.assertFalse(any("still-" in path for path in sent_paths), sent_paths)

    def test_search_ignores_inactive_media_rows(self) -> None:
        manifest = self.build(vision=FakeVisionAvailable)
        self.assertTrue(manifest["success"], manifest)
        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            conn.execute("UPDATE media_files SET source_status = 'missing'")
            conn.commit()
        finally:
            conn.close()

        result = semantic_search.search(
            self.output_dir / "semantic-index.sqlite", "snow walking", limit=5, status="any"
        )
        self.assertEqual(result["count"], 0, result)

    def test_search_supports_machine_review_statuses(self) -> None:
        manifest = self.build(
            vision=TrackingVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
        )
        self.assertTrue(manifest["success"], manifest)
        result = semantic_search.search(
            self.output_dir / "semantic-index.sqlite",
            "qwen3-vl",
            limit=5,
            status="machine_reviewed",
        )
        self.assertEqual(result["count"], 1, result)

    def test_chinese_search_terms_expand_to_local_english_observations(self) -> None:
        manifest = self.build(vision=FakeVisionAvailable)
        self.assertTrue(manifest["success"], manifest)
        result = semantic_search.search(
            self.output_dir / "semantic-index.sqlite",
            "雪地 行走",
            limit=5,
            status="any",
        )
        self.assertEqual(result["count"], 1, result)
        self.assertIn("snow", result["expanded_query_terms"])
        self.assertIn("walking", result["expanded_query_terms"])

    def test_contiguous_chinese_scene_phrase_out_ranks_vehicle_only_match(self) -> None:
        index_dir = self.output_dir / "bilingual-ranking"
        index_dir.mkdir(parents=True)
        index = index_dir / "semantic-index.sqlite"
        conn = sqlite3.connect(index)
        try:
            conn.executescript(
                """
                CREATE TABLE media_files (
                  clip_id TEXT PRIMARY KEY,
                  file_path TEXT NOT NULL,
                  file_name TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  source_status TEXT NOT NULL
                );
                CREATE TABLE shots (
                  shot_id TEXT PRIMARY KEY,
                  clip_id TEXT NOT NULL,
                  source_in REAL,
                  source_out REAL,
                  summary TEXT NOT NULL,
                  camera TEXT,
                  editorial_uses TEXT,
                  verification_status TEXT NOT NULL,
                  searchable_text TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE shots_fts USING fts5(
                  shot_id UNINDEXED, clip_id UNINDEXED, summary, searchable_text
                );
                """
            )
            rows = [
                (
                    "fog-road",
                    "Aerial view of moving vehicles on a winding road across foggy green hills.",
                    "aerial fog mist green hills hillside slope winding curved road highway car vehicle",
                ),
                (
                    "car-only",
                    "A car is parked beside a building.",
                    "car vehicle parked building",
                ),
            ]
            for clip_id, summary, searchable_text in rows:
                shot_id = f"{clip_id}:shot-0001"
                conn.execute(
                    "INSERT INTO media_files VALUES (?,?,?,?,?)",
                    (clip_id, f"/library/{clip_id}.mp4", f"{clip_id}.mp4", "video", "active"),
                )
                conn.execute(
                    "INSERT INTO shots VALUES (?,?,?,?,?,?,?,?,?)",
                    (shot_id, clip_id, 0.0, 5.0, summary, "aerial", "candidate", "verified", searchable_text),
                )
                conn.execute(
                    "INSERT INTO shots_fts VALUES (?,?,?,?)",
                    (shot_id, clip_id, summary, searchable_text),
                )
            conn.commit()
        finally:
            conn.close()

        result = semantic_search.search(
            index,
            "雾中绿色山坡弯曲公路汽车",
            limit=2,
            status="verified",
        )
        self.assertEqual(result["count"], 2, result)
        self.assertEqual(result["results"][0]["file_name"], "fog-road.mp4", result)
        for term in ("fog", "green", "hills", "winding", "road", "car"):
            self.assertIn(term, result["expanded_query_terms"])

    def test_chinese_nature_and_aerial_terms_expand_without_species_overclaim(self) -> None:
        marine_terms = semantic_search.expanded_query_terms("海洋哺乳动物 游泳")
        for term in ("marine mammals", "pinnipeds", "ocean", "swimming"):
            self.assertIn(term, marine_terms)
        self.assertNotIn("dolphins", marine_terms)

        mountain_terms = semantic_search.expanded_query_terms("航拍 云层 山峰")
        for term in ("aerial", "drone", "clouds", "mountain peaks"):
            self.assertIn(term, mountain_terms)

    def test_chinese_travel_landmark_and_environment_terms_expand(self) -> None:
        coastal_terms = semantic_search.expanded_query_terms("雪地灯塔港湾海岸航拍")
        for term in ("snow", "lighthouse", "harbor", "coast", "aerial"):
            self.assertIn(term, coastal_terms)

        valley_terms = semantic_search.expanded_query_terms("绿色森林弯曲公路河流")
        for term in ("green", "forest", "winding", "road", "river"):
            self.assertIn(term, valley_terms)

        detail_terms = semantic_search.expanded_query_terms("环形建筑庭院 电话亭 铲雪")
        for term in ("circular", "building", "courtyard", "telephone booth", "shoveling snow"):
            self.assertIn(term, detail_terms)

    def test_machine_review_module_is_importable_when_pipeline_is_loaded_as_module(self) -> None:
        self.assertIsNotNone(pipeline.local_machine_review)

    def test_full_machine_review_is_written_to_sidecars_and_sqlite(self) -> None:
        TrackingVision.reset()
        manifest = self.build(
            vision=TrackingVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
        )

        self.assertTrue(manifest["success"], manifest)
        self.assertEqual(manifest["verification_counts"]["machine_reviewed"], 1)
        clip_dir = Path(manifest["clips"][0]["clip_dir"])
        receipt = json.loads((clip_dir / "machine_review.json").read_text(encoding="utf-8"))
        quality = json.loads((clip_dir / "quality_verification.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["coverage_rate"], 1.0)
        self.assertTrue(receipt["same_frame_identity_verified"])
        self.assertEqual(quality["independent_semantic_audit"], "machine_complete")
        self.assertEqual(
            TrackingVision.unload_calls,
            ["qwen3-vl:8b-instruct", "gemma4:12b"],
        )
        self.assertEqual(
            [row["stage"] for row in receipt["model_residency"]["transitions"]],
            ["generator_before_reviewer", "reviewer_after_review"],
        )

        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            run = conn.execute(
                "SELECT status, model_tag, required_frame_count, reviewed_frame_count, escalation_policy, escalated_frame_count FROM machine_review_runs"
            ).fetchone()
            result_count = conn.execute("SELECT COUNT(*) FROM machine_review_results").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(run, ("machine_reviewed", "gemma4:12b", 9, 9, "original", 0))
        self.assertEqual(result_count, 9)

    def test_hard_machine_conflict_is_persisted(self) -> None:
        manifest = self.build(
            vision=TrackingVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
            machine_reviewer=FakeConflictReviewer,
        )

        self.assertTrue(manifest["success"], manifest)
        self.assertEqual(manifest["verification_counts"]["rejected_machine_conflict"], 1)
        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            row = conn.execute(
                "SELECT status, severity, field FROM machine_review_results WHERE severity = 'hard'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ("fail", "hard", "people_presence"))

    def test_sampled_machine_review_stays_needs_review(self) -> None:
        manifest = self.build(
            vision=TrackingVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
            review_frame_policy="keyframes",
        )
        self.assertTrue(manifest["success"], manifest)
        self.assertEqual(manifest["verification_counts"]["needs_review"], 1)

    def test_required_machine_review_failure_does_not_write_a_false_pass(self) -> None:
        manifest = self.build(
            vision=TrackingVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
            machine_reviewer=FakeFailedReviewer,
        )
        self.assertFalse(manifest["success"])
        self.assertEqual(manifest["failure_count"], 1)
        self.assertEqual(manifest["processed_count"], 0)

    def test_required_review_fails_closed_when_generator_cannot_be_released(self) -> None:
        UnloadFailVision.reset()
        manifest = self.build(
            vision=UnloadFailVision,
            model="qwen3-vl:8b-instruct",
            machine_review_mode="required",
            review_model="gemma4:12b",
        )
        self.assertFalse(manifest["success"])
        self.assertEqual(manifest["processed_count"], 0)
        self.assertIn("cannot safely release generator", manifest["failures"][0]["error"])

    def test_machine_review_rejects_disabled_vision_and_same_model(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires standard/deep"):
            self.build(
                vision=TrackingVision,
                vision_mode="off",
                machine_review_mode="required",
            )
        with self.assertRaisesRegex(ValueError, "must differ"):
            self.build(
                vision=TrackingVision,
                model="qwen3-vl:8b-instruct",
                machine_review_mode="required",
                review_model="qwen3-vl:8b-instruct",
            )

    def test_schema_contains_machine_review_escalation_columns(self) -> None:
        pipeline.init_db(self.output_dir / "semantic-index.sqlite")
        conn = sqlite3.connect(self.output_dir / "semantic-index.sqlite")
        try:
            run_columns = {row[1] for row in conn.execute("PRAGMA table_info(machine_review_runs)")}
            result_columns = {row[1] for row in conn.execute("PRAGMA table_info(machine_review_results)")}
        finally:
            conn.close()
        self.assertTrue(
            {
                "escalation_policy",
                "escalated_frame_count",
                "frame_manifest_sha256",
                "same_frame_identity_verified",
            }.issubset(run_columns)
        )
        self.assertIn("escalation_json", result_columns)

    def test_required_generator_or_reviewer_model_cannot_fail_open(self) -> None:
        generator_manifest = self.build(
            vision=FakeVisionUnavailable,
            vision_mode="required",
        )
        self.assertFalse(generator_manifest["success"])
        self.assertEqual(generator_manifest["failure_count"], 1)

        with self.assertRaisesRegex(RuntimeError, "review model is unavailable"):
            self.build(
                vision=TrackingVision,
                model="qwen3-vl:8b-instruct",
                machine_review_mode="required",
                review_model="gemma4:12b",
                machine_reviewer=FakeUnavailableReviewer,
            )

    def test_low_disk_floor_stops_before_output_is_created(self) -> None:
        low = {"minimum_free_gib": 30.0, "system_free_gib": 29.0, "output_free_gib": 29.0}
        with mock.patch.object(pipeline, "disk_capacity_snapshot", return_value=low):
            with self.assertRaisesRegex(RuntimeError, "below the 30.000 GiB safety floor"):
                self.build(vision=FakeVisionUnavailable, profile="inventory")
        self.assertFalse(self.output_dir.exists())

    def test_each_device_must_meet_the_unchanged_thirty_gib_floor(self) -> None:
        for system_free, output_free in ((29.0, 64.0), (64.0, 29.0)):
            with self.subTest(system_free=system_free, output_free=output_free):
                with mock.patch.object(pipeline, "free_disk_gib", side_effect=[system_free, output_free]):
                    with self.assertRaisesRegex(RuntimeError, "below the 30.000 GiB safety floor"):
                        self.build(vision=FakeVisionUnavailable, profile="inventory")
                self.assertFalse(self.output_dir.exists())

    def test_custom_output_inside_input_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "outside the input media directory"):
            pipeline.build_index(
                input_dir=self.input_dir,
                output_root=self.input_dir / "semantic-output",
                profile="inventory",
                vision_mode="off",
                model=None,
                include_images=False,
            )

    def test_corrupt_media_is_recorded_as_rejected(self) -> None:
        failed_probe = {"success": False, "error": "invalid container"}

        def failed_extract(*_: object, **__: object) -> dict:
            return {"success": False, "error": "decode failed"}

        with (
            mock.patch.object(pipeline, "ffprobe", return_value=failed_probe),
            mock.patch.object(pipeline, "extract_frame", side_effect=failed_extract),
            mock.patch.object(pipeline, "local_vision", FakeVisionUnavailable),
            mock.patch.object(pipeline, "local_machine_review", FakeMachineReviewer),
        ):
            manifest = pipeline.build_index(
                input_dir=self.input_dir,
                output_root=self.output_dir,
                profile="standard",
                vision_mode="off",
                model=None,
                include_images=False,
            )
        self.assertTrue(manifest["success"], manifest)
        self.assertEqual(manifest["verification_counts"]["rejected"], 1)
        clip = json.loads(
            (Path(manifest["clips"][0]["clip_dir"]) / "clip.json").read_text(encoding="utf-8")
        )
        self.assertGreaterEqual(len(clip["frame_extraction_errors"]), 1)
        self.assertEqual(clip["frame_extraction_errors"][0]["error"], "decode failed")


if __name__ == "__main__":
    unittest.main()
