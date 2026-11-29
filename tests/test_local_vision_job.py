from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import types
import unittest
from dataclasses import replace
from pathlib import Path

from scripts.local_qwen_vision_provider import VisionObservation, VisionEvidence, VisionTask, VisionTaskBatch
from scripts.local_vision_job import (
    GEMMA_MODEL_ID,
    GEMMA_MODEL_REVISION,
    JOB_KIND,
    PROVIDER,
    RESULT_FILENAME,
    RESULT_SCHEMA_VERSION,
    LocalGemmaReferenceReviewer,
    LocalQwenReferenceAdjudicator,
    LocalVisionJobError,
    ReferenceVisionJobRunner,
    _adjudication_evidence_task,
    _paired_observation,
    _tasks_from_job,
    load_result,
    validate_job,
)
from scripts.local_qwen_vision_provider import DEFAULT_MODEL_ID, DEFAULT_MODEL_REVISION
from scripts.native_video_backend import BackendResult
from scripts.phase17_contracts import build_reference_mechanical_analysis
from scripts.reference_vision_plan import (
    build_reference_vision_plan,
    reference_frame_id,
)


def model_output(task, *, day_night: str = "day", people_presence: str = "present") -> dict:
    seed = task.item_id
    return {
        "frame_reads": [
            {
                "frame_id": frame_id,
                "observation": f"{seed} visibly contains concrete content for {frame_id}",
            }
            for frame_id in task.frame_ids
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
        "subject": f"{seed} visible person beside a street",
        "action": f"{seed} person walks through the frame",
        "timing": f"{seed} action advances from entrance to exit",
        "composition": "medium_wide",
        "movement": f"{seed} camera follows the visible person",
        "lighting": f"{seed} daylight creates soft directional contrast",
        "quality_control": f"{seed} frames are sharp and usable",
        "editorial_use": "connective_beat",
    }


class FakeQwen:
    def __init__(self):
        self.unloaded = False
        self.cancelled = False

    def run_plan(self, plan, *, on_item_started=None, on_observation=None):
        observations = []
        for index, task in enumerate(plan.tasks):
            if on_item_started:
                on_item_started(index, task)
            observation = VisionObservation(
                item_id=task.item_id,
                input_kind="frames",
                report=model_output(task),
                evidence=tuple(
                    VisionEvidence(
                        frame_index,
                        task.frame_paths[frame_index],
                        task.frame_times[frame_index],
                        "frame",
                        task.frame_sha256[frame_index],
                        task.frame_ids[frame_index],
                    )
                    for frame_index in range(len(task.frame_paths))
                ),
            )
            observations.append(observation)
            if on_observation:
                on_observation(index, observation)
        return types.SimpleNamespace(status="completed", error=None, observations=tuple(observations))

    def cancel(self):
        self.cancelled = True
        return True

    def unload(self):
        self.unloaded = True
        return True


class FakeReviewer:
    def __init__(self, *, conflict: bool = False, advisory: bool = False):
        self.conflict = conflict
        self.advisory = advisory
        self.unloaded = False

    def run_plan(self, plan, *, on_item_started=None, on_output=None):
        outputs = []
        for index, task in enumerate(plan.tasks):
            if on_item_started:
                on_item_started(index, task)
            output = model_output(
                task,
                day_night="night" if self.advisory and index == 0 else "day",
                people_presence="absent" if self.conflict and index == 0 else "present",
            )
            outputs.append(output)
            if on_output:
                on_output(index, task, output)
        return outputs

    def cancel(self):
        return True

    def unload(self):
        self.unloaded = True
        return True


class FakeAdjudicator:
    def __init__(self):
        self.unloaded = False

    def run_plan(
        self,
        plan,
        *,
        generator_outputs,
        reviewer_outputs,
        on_item_started=None,
        on_output=None,
    ):
        self.generator_outputs = generator_outputs
        self.reviewer_outputs = reviewer_outputs
        outputs = []
        for index, task in enumerate(plan.tasks):
            if on_item_started:
                on_item_started(index, task)
            output = model_output(task)
            output["subject"] = f"{task.item_id} final adjudicated visible subject"
            for read in output["frame_reads"]:
                read["observation"] = f"adjudicated {read['observation']}"
            outputs.append(output)
            if on_output:
                on_output(index, task, output)
        return outputs

    def cancel(self):
        return True

    def unload(self):
        self.unloaded = True
        return True


class FakeGemmaWorker:
    def __init__(self):
        self.requests = []

    def run_pass(self, requests, *, on_item_started=None, on_result=None):
        self.requests = requests
        results = []
        for index, request in enumerate(requests):
            if on_item_started:
                on_item_started(index)
            task = types.SimpleNamespace(item_id=request["clip_id"], frame_ids=tuple(request["frame_ids"]))
            paths = tuple(request["frame_paths"])
            times = tuple(request["frame_times"])
            shas = tuple(request["frame_sha256"])
            ids = tuple(request["frame_ids"])
            result = BackendResult(
                stdout=json.dumps(model_output(task)),
                stderr="",
                returncode=0,
                wall_time_ms=1,
                input_kind="frames",
                frame_paths=paths,
                frame_times=times,
                frame_sha256=shas,
                frame_ids=ids,
                frame_count=len(paths),
                frame_evidence=tuple(
                    {
                        "index": frame_index,
                        "absolute_path": path,
                        "time_seconds": times[frame_index],
                        "sha256": shas[frame_index],
                        "frame_id": ids[frame_index],
                    }
                    for frame_index, path in enumerate(paths)
                ),
            )
            results.append(result)
            if on_result:
                on_result(index, result)
        return results

    def cancel(self):
        return True

    def unload(self):
        return True


class LocalVisionJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="local-vision-job-")
        self.root = Path(self.temp.name)
        self.container = self.root / "runs" / ".reference-analysis" / "analysis-1"
        self.container.mkdir(parents=True)
        source = self.root / "reference.mov"
        source.write_bytes(b"reference")
        shots = []
        for shot_number in range(1, 3):
            frames = []
            for frame_number in range(1, 3):
                path = self.container / f"shot-{shot_number}-frame-{frame_number}.png"
                path.write_bytes(f"{shot_number}:{frame_number}".encode())
                frames.append(
                    {
                        "time_seconds": float(shot_number - 1) + frame_number / 3,
                        "absolute_path": str(path),
                    }
                )
            shots.append(
                {
                    "id": f"shot-{shot_number}",
                    "in_seconds": float(shot_number - 1),
                    "out_seconds": float(shot_number),
                    "frames": frames,
                }
            )
        self.mechanical = build_reference_mechanical_analysis(
            source,
            detected_shots=shots,
            ffprobe_receipt={"tool": "synthetic", "version": "local-vision-job-test"},
        )
        self.mechanical_path = self.container / "reference_mechanical_analysis.json"
        self.mechanical_path.write_text(json.dumps(self.mechanical), encoding="utf-8")
        plan = build_reference_vision_plan(self.mechanical)
        self.job = {
            "schema_version": 1,
            "job_kind": JOB_KIND,
            "job_id": "reference-analysis-1",
            "provider": PROVIDER,
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "input_kind": "frames",
            "mechanical_analysis_path": str(self.mechanical_path),
            "mechanical_analysis_sha256": plan["mechanical_analysis_sha256"],
            "reference_file_sha256": plan["reference_file_sha256"],
            "total_items": plan["total_shots"],
            "batch_count": plan["batch_count"],
            "plan": plan,
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_runner_streams_three_real_stages_and_writes_valid_passed_result(self):
        events = []
        qwen = FakeQwen()
        reviewer = FakeReviewer()
        adjudicator = FakeAdjudicator()
        runner = ReferenceVisionJobRunner(
            self.job,
            emit=events.append,
            qwen_factory=lambda: qwen,
            reviewer_factory=lambda: reviewer,
            adjudicator_factory=lambda: adjudicator,
        )
        path = runner.run()
        self.assertEqual(path, self.container.resolve() / RESULT_FILENAME)
        self.assertTrue(qwen.unloaded)
        self.assertTrue(reviewer.unloaded)
        self.assertTrue(adjudicator.unloaded)
        self.assertEqual(
            [event["review_kind"] for event in events if event["type"] == "review_started"],
            ["qwen_generation", "gemma_blind_review", "qwen_semantic_adjudication"],
        )
        self.assertEqual(len([event for event in events if event["type"] == "item_completed"]), 6)
        result, assembly = load_result(path, self.mechanical_path)
        self.assertEqual(result["status"], "review_passed")
        self.assertEqual(result["schema_version"], RESULT_SCHEMA_VERSION)
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["advisories"], [])
        self.assertEqual(len(assembly["interpretations"]), 2)
        self.assertEqual(assembly["interpretations"][0]["subject"], "shot-1 final adjudicated visible subject")
        self.assertEqual(assembly["interpretations"][0]["frame_indices"], [1, 2])
        self.assertIn("Final adjudicated read:", assembly["interpretations"][0]["frame_reads"][0]["observation"])
        self.assertIn("Primary visual read:", assembly["interpretations"][0]["frame_reads"][0]["observation"])
        self.assertIn("Independent blind read:", assembly["interpretations"][0]["frame_reads"][0]["observation"])

    def test_paired_reads_demote_unsupported_text_presence_but_keep_grounded_presence(self):
        plan = _tasks_from_job(self.job)
        task = plan.tasks[0]
        generated_output = model_output(task)
        reviewed_output = model_output(task)
        generated_output["claims"]["burned_in_text"] = "present"
        reviewed_output["claims"]["burned_in_text"] = "present"
        generated = {"shot_id": task.item_id, "output": generated_output}
        reviewed = {"shot_id": task.item_id, "output": reviewed_output}
        adjudicated = {"shot_id": task.item_id, "output": model_output(task)}
        _, generator_claims, reviewer_claims = _paired_observation(
            self.job["plan"], generated, reviewed, adjudicated
        )
        self.assertEqual(generator_claims["burned_in_text"], "unknown")
        self.assertEqual(reviewer_claims["burned_in_text"], "unknown")
        self.assertEqual(generated_output["claims"]["burned_in_text"], "unknown")
        self.assertEqual(reviewed_output["claims"]["burned_in_text"], "unknown")

        generated_output = model_output(task)
        reviewed_output = model_output(task)
        generated_output["claims"]["burned_in_text"] = "present"
        reviewed_output["claims"]["burned_in_text"] = "present"
        reviewed_output["frame_reads"][0]["observation"] += " A burned-in subtitle is visible at the bottom."
        observation, generator_claims, reviewer_claims = _paired_observation(
            self.job["plan"],
            {"shot_id": task.item_id, "output": generated_output},
            {"shot_id": task.item_id, "output": reviewed_output},
            {"shot_id": task.item_id, "output": model_output(task)},
        )
        self.assertIn("burned-in subtitle", observation["frame_reads"][0]["observation"])
        self.assertEqual(generator_claims["burned_in_text"], "present")
        self.assertEqual(reviewer_claims["burned_in_text"], "present")

    def test_production_runner_requires_outer_canvas_pixel_preflight(self):
        runner = ReferenceVisionJobRunner(
            self.job,
            emit=lambda event: None,
            qwen_factory=FakeQwen,
            reviewer_factory=FakeReviewer,
            adjudicator_factory=FakeAdjudicator,
            require_canvas_layout_hints=True,
        )
        with self.assertRaisesRegex(LocalVisionJobError, "outer-canvas pixel preflight"):
            runner.run()

    def test_hard_blind_conflict_is_persisted_but_not_marked_passed(self):
        runner = ReferenceVisionJobRunner(
            self.job,
            emit=lambda event: None,
            qwen_factory=FakeQwen,
            reviewer_factory=lambda: FakeReviewer(conflict=True),
            adjudicator_factory=FakeAdjudicator,
        )
        path = runner.run()
        result, _ = load_result(path, self.mechanical_path)
        self.assertEqual(result["status"], "review_conflict")
        self.assertEqual(result["conflicts"][0]["field"], "people_presence")
        self.assertEqual(result["advisories"], [])

    def test_context_disagreement_is_retained_without_blocking_pass(self):
        runner = ReferenceVisionJobRunner(
            self.job,
            emit=lambda event: None,
            qwen_factory=FakeQwen,
            reviewer_factory=lambda: FakeReviewer(advisory=True),
            adjudicator_factory=FakeAdjudicator,
        )
        path = runner.run()
        result, _ = load_result(path, self.mechanical_path)
        self.assertEqual(result["status"], "review_passed")
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["advisories"][0]["field"], "day_night")
        self.assertEqual(result["advisories"][0]["kind"], "advisory")

    def test_job_and_result_are_closed_and_frame_order_tamper_is_rejected(self):
        unknown = dict(self.job)
        unknown["prompt"] = "arbitrary"
        with self.assertRaises(LocalVisionJobError):
            validate_job(unknown)

        runner = ReferenceVisionJobRunner(
            self.job,
            emit=lambda event: None,
            qwen_factory=FakeQwen,
            reviewer_factory=FakeReviewer,
            adjudicator_factory=FakeAdjudicator,
        )
        path = runner.run()
        result = json.loads(path.read_text(encoding="utf-8"))
        tampered = copy.deepcopy(result)
        tampered["generator_outputs"][0]["output"]["frame_reads"].reverse()
        path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaises(LocalVisionJobError):
            load_result(path, self.mechanical_path)

    def test_fixed_gemma_reviewer_uses_exact_evidence_and_model_revision(self):
        validate_job(self.job)
        plan = _tasks_from_job(self.job)
        worker = FakeGemmaWorker()
        reviewer = LocalGemmaReferenceReviewer(worker=worker)
        progress = []
        outputs = reviewer.run_plan(
            plan,
            on_item_started=lambda index, task: progress.append(("start", index, task.item_id)),
            on_output=lambda index, task, output: progress.append(("done", index, task.item_id)),
        )
        self.assertEqual(len(outputs), 2)
        self.assertEqual(worker.requests[0]["model_id"], GEMMA_MODEL_ID)
        self.assertEqual(worker.requests[0]["revision"], GEMMA_MODEL_REVISION)
        self.assertEqual(worker.requests[0]["frame_ids"], [
            reference_frame_id("shot-1", 1),
            reference_frame_id("shot-1", 2),
        ])
        self.assertIn("sparse ordered observations", worker.requests[0]["prompt"])
        self.assertIn("not established from the supplied frames", worker.requests[0]["prompt"])
        self.assertIn("never discuss licensing", worker.requests[0]["prompt"])
        self.assertIn("For composition, return exactly one of wide", worker.requests[0]["prompt"])
        self.assertIn("never copy one sentence across fields", worker.requests[0]["prompt"])
        self.assertEqual(progress[:2], [("start", 0, "shot-1"), ("done", 0, "shot-1")])

    def test_qwen_adjudicator_rereads_exact_frames_and_receives_both_prior_outputs(self):
        base_plan = _tasks_from_job(self.job)
        batches = tuple(
            VisionTaskBatch(
                batch.batch_id,
                tuple(replace(task, canvas_layout_hint="full_frame") for task in batch.tasks),
            )
            for batch in base_plan.batches
        )
        plan = replace(base_plan, batches=batches)
        worker = FakeGemmaWorker()
        adjudicator = LocalQwenReferenceAdjudicator(
            worker=worker,
            detail_task_builder=lambda task, index: task,
        )
        prior_generator = [model_output(task) for task in plan.tasks]
        prior_reviewer = [model_output(task) for task in plan.tasks]
        outputs = adjudicator.run_plan(
            plan,
            generator_outputs=prior_generator,
            reviewer_outputs=prior_reviewer,
        )
        self.assertEqual(len(outputs), 2)
        request = worker.requests[0]
        self.assertEqual(request["model_id"], DEFAULT_MODEL_ID)
        self.assertEqual(request["revision"], DEFAULT_MODEL_REVISION)
        self.assertEqual(request["frame_ids"], list(plan.tasks[0].frame_ids))
        self.assertIn("foreground, middle ground, and background", request["prompt"])
        self.assertIn("scan all four edges and corners", request["prompt"])
        self.assertIn("Prior Qwen generator JSON", request["prompt"])
        self.assertIn("Prior Gemma blind-review JSON", request["prompt"])
        self.assertIn("Do not call a person seated", request["prompt"])

    def test_adjudication_detail_task_adds_four_magnified_middle_frame_quadrants(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is only installed in the native-video runtime")
        frames = self.container / "detail-source-frames"
        frames.mkdir()
        source = frames / "middle.png"
        image = Image.new("RGB", (100, 80), "black")
        image.paste((255, 0, 0), (0, 0, 50, 40))
        image.paste((0, 255, 0), (50, 0, 100, 40))
        image.paste((0, 0, 255), (0, 40, 50, 80))
        image.paste((255, 255, 0), (50, 40, 100, 80))
        image.save(source)
        task = VisionTask(
            item_id="detail-shot",
            input_kind="frames",
            frame_paths=(str(source),),
            frame_times=(0.5,),
            frame_sha256=(hashlib.sha256(source.read_bytes()).hexdigest(),),
            frame_ids=("detail-shot:frame-1",),
            canvas_layout_hint="full_frame",
        )
        evidence = _adjudication_evidence_task(task, 0)
        self.assertEqual(len(evidence.frame_paths), 5)
        self.assertEqual(
            evidence.frame_ids[1:],
            tuple(f"detail-shot:frame-1:detail-{label}" for label in ("top-left", "top-right", "bottom-left", "bottom-right")),
        )
        for path in evidence.frame_paths[1:]:
            with Image.open(path) as detail:
                self.assertEqual(detail.size, (100, 80))
        with Image.open(evidence.frame_paths[1]) as top_left:
            self.assertEqual(top_left.getpixel((50, 40)), (255, 0, 0))


if __name__ == "__main__":
    unittest.main()
