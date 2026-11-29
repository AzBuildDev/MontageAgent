import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import native_video_mlx_runner as runner
from scripts.candidate_geometry_plan import geometry_frame_id
from scripts.candidate_vision_plan import candidate_frame_id
from scripts.local_qwen_vision_provider import (
    DEFAULT_MODEL_ID,
    DEFAULT_MODEL_REVISION,
    LocalQwenVisionProvider,
    VisionTask,
    VisionTaskBatch,
    VisionTaskPlan,
)
from scripts.native_video_backend import BackendResult
from scripts.reference_vision_plan import reference_frame_id


def report_for(duration: float) -> dict:
    return {
        "summary": "a visible test scene",
        "subjects": ["a subject"],
        "actions": ["moves"],
        "scene": {
            "setting": "test scene",
            "indoor_outdoor": "unknown",
            "day_night": "unknown",
            "weather": "unknown",
        },
        "temporal_segments": [
            {
                "start_seconds": 0.0,
                "end_seconds": duration,
                "visible_event": "a subject is visible",
                "subjects": ["a subject"],
                "actions": ["moves"],
                "confidence": 0.8,
            }
        ],
        "composition": {
            "shot_scale": "wide",
            "camera_angle": "eye-level",
            "framing": "full frame",
            "depth": "deep",
        },
        "camera_movement": [],
        "lighting": [],
        "visible_text": [],
        "quality_issues": [],
        "best_moments": [],
        "editorial_uses": [],
        "audio_status": "audio_not_reviewed",
        "uncertainties": [],
    }


def reference_report_for(request: dict) -> dict:
    seed = str(request.get("request_id") or "reference")
    return {
        "frame_reads": [
            {
                "frame_id": frame_id,
                "observation": f"{seed} visibly shows concrete content in {frame_id}",
            }
            for frame_id in request["frame_ids"]
        ],
        "claims": {
            "indoor_outdoor": "outdoor",
            "day_night": "day",
            "people_presence": "present",
            "camera_motion": "moving",
            "subject_motion": "moving",
            "canvas_layout": "full_frame",
            "burned_in_text": "absent",
            "severe_quality_issue": "absent",
        },
        "subject": f"{seed} visible subject",
        "action": f"{seed} visible action",
        "timing": f"{seed} visible timing",
        "composition": "medium_wide",
        "movement": f"{seed} visible movement",
        "lighting": f"{seed} visible lighting",
        "quality_control": f"{seed} usable image quality",
        "editorial_use": "establishing_shot",
    }


def candidate_report_for(request: dict) -> dict:
    seed = str(request.get("request_id") or "candidate")
    return {
        "frame_reads": [
            {"frame_id": frame_id, "observation": f"{seed} visibly shows a person crossing a wet street in {frame_id}"}
            for frame_id in request["frame_ids"]
        ],
        "claims": {
            "indoor_outdoor": "outdoor",
            "day_night": "day",
            "people_presence": "present",
            "camera_motion": "moving",
            "severe_quality_issue": "absent",
            "orientation": "normal",
            "mirror": "none",
            "border_fit": "ok",
        },
        "decision": "accepted",
        "decision_reason": f"{seed} is sharp and visually complete",
        "slot_reasoning": f"{seed} matches the opening street slot",
        "transition_notes": f"{seed} can cut after the crossing action",
        "subject": f"{seed} shows one person on the street",
        "action": f"{seed} shows the person crossing left to right",
        "timing": f"{seed} progresses across the ordered frames",
        "composition": f"{seed} uses a wide layered street frame",
        "movement": f"{seed} has steady lateral motion",
        "lighting": f"{seed} has soft daylight reflections",
        "quality_control": f"{seed} is sharp with normal geometry",
        "editorial_use": f"{seed} is useful as an opening establishment",
    }


def geometry_report_for(request: dict) -> dict:
    seed = str(request.get("request_id") or "geometry")
    return {
        "frame_reads": [
            {"frame_id": frame_id, "observation": f"{seed} sees upright edges, normal text, and no empty border in {frame_id}"}
            for frame_id in request["frame_ids"]
        ],
        "orientation_correction": "none",
        "mirror_correction": "none",
        "border_status": "ok",
        "confidence": "high",
        "rationale": f"{seed} checked vertical lines, text direction, faces, and all four image edges.",
    }


class FakeWorker:
    def __init__(self, *, reorder_frames: bool = False):
        self.requests: list[dict[str, object]] = []
        self.reorder_frames = reorder_frames
        self.unloaded = False

    def run_pass(self, requests, *, on_item_started=None, on_result=None):
        self.requests = requests
        results = []
        for index, request in enumerate(requests):
            if on_item_started is not None:
                on_item_started(index)
            if request["input_kind"] == "native_video":
                result = BackendResult(
                        json.dumps(report_for(2.0)),
                        "",
                        0,
                        2,
                        sample_count=2,
                        sample_times=(0.0, 1.0),
                        sample_fps=1.0,
                        sample_plan_sha256="existing-sample-plan",
                    )
                results.append(result)
                if on_result is not None:
                    on_result(index, result)
                continue
            paths = tuple(request["frame_paths"])
            times = tuple(request["frame_times"] or ())
            shas = tuple(request["frame_sha256"] or ())
            ids = tuple(request["frame_ids"] or ())
            evidence = [
                {
                    "index": index,
                    "absolute_path": path,
                    "time_seconds": times[index] if times else None,
                    "sha256": shas[index] if shas else None,
                    "frame_id": ids[index] if ids else None,
                }
                for index, path in enumerate(paths)
            ]
            if self.reorder_frames:
                paths = tuple(reversed(paths))
                evidence = list(reversed(evidence))
                shas = tuple(reversed(shas))
                ids = tuple(reversed(ids))
            purpose = (request.get("runtime_config") or {}).get("purpose")
            if purpose == "reference_frame_review":
                output = reference_report_for(request)
            elif purpose == "candidate_frame_review":
                output = candidate_report_for(request)
            elif purpose == "candidate_geometry_review":
                output = geometry_report_for(request)
            else:
                output = report_for(1.0)
            result = BackendResult(
                    json.dumps(output),
                    "",
                    0,
                    2,
                    input_kind="frames",
                    frame_paths=paths,
                    frame_times=times,
                    frame_evidence=tuple(evidence),
                    frame_sha256=shas,
                    frame_ids=ids,
                )
            results.append(result)
            if on_result is not None:
                on_result(index, result)
        return results

    def unload(self):
        self.unloaded = True
        return True


class BlockingWorker(FakeWorker):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.cancelled = threading.Event()
        self.last_run_cancelled = False

    def run_pass(self, requests, *, on_item_started=None, on_result=None):
        if on_item_started is not None:
            on_item_started(0)
        self.started.set()
        self.cancelled.wait(timeout=5)
        self.last_run_cancelled = True
        return []

    def cancel(self):
        self.cancelled.set()
        return True


class LocalQwenVisionProviderTests(unittest.TestCase):
    def test_capability_status_does_not_import_the_visual_runtime(self):
        from scripts.local_vision_job import local_vision_status
        with patch("scripts.local_qwen_vision_provider.importlib.util.find_spec", return_value=object()), \
             patch("scripts.local_qwen_vision_provider.importlib.metadata.version", return_value="test-installed"), \
             patch("scripts.local_qwen_vision_provider.model_cache_ready", return_value=True), \
             patch("scripts.local_vision_job.model_cache_ready", return_value=True), \
             patch("scripts.local_qwen_vision_provider.importlib.import_module", side_effect=AssertionError("runtime must not load")) as imports:
            status = local_vision_status()
        self.assertTrue(status["available"])
        self.assertEqual(status["runtime_probe"], "not_run")
        self.assertEqual(status["mlx_vlm_version"], "test-installed")
        imports.assert_not_called()

    def test_metadata_only_status_still_rejects_missing_module(self):
        with patch("scripts.local_qwen_vision_provider.importlib.util.find_spec", return_value=None), \
             patch("scripts.local_qwen_vision_provider.model_cache_ready", return_value=True):
            status = LocalQwenVisionProvider(worker=FakeWorker()).status(probe_runtime=False)
        self.assertFalse(status.available)
        self.assertIn("not installed", status.error)

    def make_frames(self, root: Path) -> tuple[str, str]:
        first = root / "first.png"
        second = root / "second.png"
        first.write_bytes(b"frame-one")
        second.write_bytes(b"frame-two")
        return str(first), str(second)

    def test_fixed_model_and_one_worker_can_process_video_then_frames(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            worker = FakeWorker()
            plan = VisionTaskPlan(
                purpose="mixed-observation",
                batches=(
                    VisionTaskBatch(
                        "video-batch",
                        (
                            VisionTask(
                                "video-item",
                                "native_video",
                                video_path=str(root / "clip.mp4"),
                                start_seconds=0.0,
                                end_seconds=2.0,
                                fps=1.0,
                            ),
                        ),
                    ),
                    VisionTaskBatch(
                        "frame-batch",
                        (
                            VisionTask(
                                "frame-item",
                                "frames",
                                frame_paths=(first, second),
                                frame_times=(10.0, 11.5),
                                frame_sha256=("sha-first", "sha-second"),
                                frame_ids=("caller-first", "caller-second"),
                            ),
                        ),
                    ),
                ),
            )
            provider = LocalQwenVisionProvider(worker=worker)
            receipt = provider.run_plan(plan)

            self.assertEqual(provider.model_id, DEFAULT_MODEL_ID)
            self.assertEqual(plan.input_kind, "mixed")
            self.assertEqual(receipt.status, "completed")
            self.assertEqual(receipt.processed_item_ids, ("video-item", "frame-item"))
            self.assertEqual(len(worker.requests), 2)
            self.assertEqual(
                [request["input_kind"] for request in worker.requests],
                ["native_video", "frames"],
            )
            frame_request = worker.requests[1]
            self.assertEqual(frame_request["frame_paths"], [first, second])
            self.assertEqual(frame_request["frame_times"], [10.0, 11.5])
            self.assertEqual(frame_request["frame_sha256"], ["sha-first", "sha-second"])
            self.assertEqual(frame_request["frame_ids"], ["caller-first", "caller-second"])
            self.assertEqual(
                [(item["absolute_path"], item["time_seconds"], item["sha256"], item["frame_id"])
                 for item in receipt.frame_evidence],
                [(first, 10.0, "sha-first", "caller-first"),
                 (second, 11.5, "sha-second", "caller-second")],
            )
            self.assertEqual(frame_request["model_id"], DEFAULT_MODEL_ID)
            self.assertEqual(frame_request["model_revision"], DEFAULT_MODEL_REVISION)
            self.assertEqual(frame_request["json_schema"]["type"], "object")

            with self.assertRaisesRegex(ValueError, "fixed"):
                VisionTaskPlan(
                    purpose="frames",
                    input_kind="frames",
                    model_id="some/arbitrary-model",
                    frame_paths=(first,),
                )
            with self.assertRaisesRegex(ValueError, "revision is fixed"):
                LocalQwenVisionProvider(worker=worker, model_revision="some-other-revision")

    def test_swapped_frame_evidence_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            worker = FakeWorker(reorder_frames=True)
            provider = LocalQwenVisionProvider(worker=worker)
            plan = VisionTaskPlan.for_frames(
                purpose="frame-batch-observation",
                frame_paths=(first, second),
                frame_times=(0.0, 1.0),
                frame_sha256=("sha-first", "sha-second"),
            )
            receipt = provider.run_plan(plan)
            self.assertEqual(receipt.status, "failed")
            self.assertEqual(receipt.processed_item_ids, ())
            self.assertEqual(receipt.failed_item_ids, ("item-0",))
            self.assertIn("preserve", receipt.error or "")

    def test_cancel_terminates_lifecycle_seam_and_returns_cancelled_receipt(self):
        worker = BlockingWorker()
        provider = LocalQwenVisionProvider(worker=worker)
        plan = VisionTaskPlan.for_frames(purpose="frames", frame_paths=("/tmp/frame.png",))
        result: list[object] = []

        thread = threading.Thread(target=lambda: result.append(provider.run_plan(plan)))
        thread.start()
        self.assertTrue(worker.started.wait(timeout=2))
        self.assertTrue(provider.cancel())
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0].status, "cancelled")

        self.assertTrue(provider.unload())
        self.assertTrue(worker.unloaded)
        self.assertFalse(provider.status().available)

    def test_frame_generation_reads_every_path_and_uses_structured_schema_when_available(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            loaded: list[str] = []
            generated: dict[str, object] = {}

            def fake_load(path):
                loaded.append(path)
                return {"path": path}

            def fake_template(processor, config, prompt, **kwargs):
                generated["num_images"] = kwargs["num_images"]
                return "rendered"

            def fake_generate(model, processor, prompt, **kwargs):
                generated["image"] = kwargs["image"]
                generated["logits_processors"] = kwargs.get("logits_processors")
                return types.SimpleNamespace(text="{}")

            fake_mlx = types.ModuleType("mlx_vlm")
            fake_mlx.generate = fake_generate
            fake_prompt = types.ModuleType("mlx_vlm.prompt_utils")
            fake_prompt.apply_chat_template = fake_template
            fake_structured = types.ModuleType("mlx_vlm.structured")
            fake_structured.build_json_schema_logits_processor = lambda tokenizer, schema: (tokenizer, schema)
            model = types.SimpleNamespace(config={"model_type": "qwen3_5"})
            processor = types.SimpleNamespace(tokenizer="tokenizer")
            schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
            with patch.dict(
                sys.modules,
                {
                    "mlx_vlm": fake_mlx,
                    "mlx_vlm.prompt_utils": fake_prompt,
                    "mlx_vlm.structured": fake_structured,
                },
            ), patch.object(runner, "_load_frame_image", side_effect=fake_load):
                text = runner.generate_frame_images(
                    model,
                    processor,
                    prompt="observe",
                    frame_paths=(first, second),
                    max_tokens=12,
                    temperature=0.0,
                    thinking_mode="disabled",
                    json_schema=schema,
                )
            self.assertEqual(text, "{}")
            self.assertEqual(loaded, [first, second])
            self.assertEqual(generated["num_images"], 2)
            self.assertEqual(generated["image"], [{"path": first}, {"path": second}])
            self.assertEqual(generated["logits_processors"], [("tokenizer", schema)])

    def test_frame_worker_wire_echoes_path_time_sha_and_caller_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            request = {
                "input_kind": "frames",
                "frame_paths": [first, second],
                "frame_times": [4.0, 9.5],
                "frame_sha256": ["sha-first", "sha-second"],
                "frame_ids": ["caller-first", "caller-second"],
                "prompt": "ignored by the seam",
                "max_tokens": 8,
            }
            with patch.object(runner, "generate_frame_images", return_value="{}"):
                response = runner._request(None, None, request)
            self.assertEqual(response["frame_paths"], [first, second])
            self.assertEqual(response["frame_times"], [4.0, 9.5])
            self.assertEqual(response["frame_sha256"], ["sha-first", "sha-second"])
            self.assertEqual(response["frame_ids"], ["caller-first", "caller-second"])
            self.assertEqual(
                response["frame_evidence"],
                [
                    {
                        "index": 0,
                        "absolute_path": first,
                        "time_seconds": 4.0,
                        "sha256": "sha-first",
                        "frame_id": "caller-first",
                    },
                    {
                        "index": 1,
                        "absolute_path": second,
                        "time_seconds": 9.5,
                        "sha256": "sha-second",
                        "frame_id": "caller-second",
                    },
                ],
            )

    def test_reference_plan_uses_closed_model_schema_and_streams_real_item_progress(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            tasks = (
                VisionTask(
                    "shot-1",
                    "frames",
                    frame_paths=(first,),
                    frame_times=(0.25,),
                    frame_sha256=("sha-first",),
                    frame_ids=(reference_frame_id("shot-1", 1),),
                    canvas_layout_hint="full_frame",
                ),
                VisionTask(
                    "shot-2",
                    "frames",
                    frame_paths=(second,),
                    frame_times=(1.25,),
                    frame_sha256=("sha-second",),
                    frame_ids=(reference_frame_id("shot-2", 1),),
                    canvas_layout_hint="full_frame",
                ),
            )
            plan = VisionTaskPlan(
                purpose="reference_frame_review",
                batches=(VisionTaskBatch("batch-1", tasks),),
            )
            worker = FakeWorker()
            provider = LocalQwenVisionProvider(worker=worker)
            events: list[tuple[str, int, str]] = []
            receipt = provider.run_plan(
                plan,
                on_item_started=lambda index, task: events.append(("started", index, task.item_id)),
                on_observation=lambda index, observation: events.append(("completed", index, observation.item_id)),
            )

            self.assertEqual(receipt.status, "completed")
            self.assertEqual(events, [
                ("started", 0, "shot-1"),
                ("completed", 0, "shot-1"),
                ("started", 1, "shot-2"),
                ("completed", 1, "shot-2"),
            ])
            self.assertEqual(worker.requests[0]["json_schema"]["properties"]["frame_reads"]["minItems"], 1)
            self.assertIn("sparse ordered observations", worker.requests[0]["prompt"])
            self.assertIn("not established from the supplied frames", worker.requests[0]["prompt"])
            self.assertIn("never discuss licensing", worker.requests[0]["prompt"])
            self.assertIn("binding layer adds this geometry", worker.requests[0]["prompt"])
            self.assertIn("never copy one sentence across fields", worker.requests[0]["prompt"])
            self.assertIn("canvas_layout=full_frame", worker.requests[0]["prompt"])
            self.assertEqual(receipt.observations[0].report["claims"]["people_presence"], "present")

    def test_reference_layout_hint_rejects_model_geometry_contradiction(self):
        with tempfile.TemporaryDirectory() as temp:
            frame, _ = self.make_frames(Path(temp))
            task = VisionTask(
                "shot-1",
                "frames",
                frame_paths=(frame,),
                frame_times=(0.25,),
                frame_sha256=("sha-first",),
                frame_ids=(reference_frame_id("shot-1", 1),),
                canvas_layout_hint="other_matted",
            )
            worker = FakeWorker()
            receipt = LocalQwenVisionProvider(worker=worker).run_plan(
                VisionTaskPlan(
                    purpose="reference_frame_review",
                    batches=(VisionTaskBatch("batch-1", (task,)),),
                )
            )
            self.assertEqual(receipt.status, "failed")
            self.assertIn("contradicts deterministic outer-edge pixels", receipt.error)

    def test_candidate_plan_uses_fixed_repaired_frame_schema_without_arbitrary_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            candidate_id = "candidate-1"
            task = VisionTask(
                candidate_id,
                "frames",
                frame_paths=(first, second),
                frame_times=(2.25, 2.75),
                frame_sha256=("sha-first", "sha-second"),
                frame_ids=(candidate_frame_id(candidate_id, 1), candidate_frame_id(candidate_id, 2)),
                role="editorial slot opening",
            )
            plan = VisionTaskPlan(
                purpose="candidate_frame_review",
                batches=(VisionTaskBatch("batch-1", (task,)),),
            )
            worker = FakeWorker()
            receipt = LocalQwenVisionProvider(worker=worker).run_plan(plan)

            self.assertEqual(receipt.status, "completed")
            request = worker.requests[0]
            self.assertEqual(request["json_schema"]["properties"]["claims"]["properties"]["orientation"]["enum"], [
                "normal", "rotate_180", "rotate_90_ccw", "rotate_90_cw", "unknown"
            ])
            self.assertNotIn("caller_prompt", request)
            self.assertEqual(receipt.observations[0].report["decision"], "accepted")

    def test_geometry_plan_uses_correction_schema_and_pixel_only_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = self.make_frames(root)
            candidate_id = "candidate-geometry-1"
            task = VisionTask(
                candidate_id,
                "frames",
                frame_paths=(first, second),
                frame_times=(2.25, 2.75),
                frame_sha256=("sha-first", "sha-second"),
                frame_ids=(geometry_frame_id(candidate_id, 1), geometry_frame_id(candidate_id, 2)),
            )
            worker = FakeWorker()
            receipt = LocalQwenVisionProvider(worker=worker).run_plan(
                VisionTaskPlan(
                    purpose="candidate_geometry_review",
                    batches=(VisionTaskBatch("batch-1", (task,)),),
                )
            )

            self.assertEqual(receipt.status, "completed")
            request = worker.requests[0]
            self.assertEqual(
                request["json_schema"]["properties"]["orientation_correction"]["enum"],
                ["none", "rotate_180", "rotate_90_ccw", "rotate_90_cw", "unknown"],
            )
            self.assertIn("raw Resolve-rendered", request["prompt"])
            self.assertNotIn("caller_prompt", request)
            self.assertEqual(receipt.observations[0].report["confidence"], "high")


if __name__ == "__main__":
    unittest.main()
