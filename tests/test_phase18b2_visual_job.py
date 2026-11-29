from __future__ import annotations

import copy
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.native_video_backend import BackendResult
from scripts.phase18b2_visual_job import (
    FixedPhase18B2Worker,
    Phase18B2VisualJobError,
    Phase18B2VisualJobRunner,
    build_job,
    validate_job,
    validate_result,
)
from scripts.phase18b2_visual_plan import (
    GEMMA_MODEL_ID,
    GEMMA_MODEL_REVISION,
    QWEN_MODEL_ID,
    QWEN_MODEL_REVISION,
    Phase18B2VisualPlanError,
    build_plan,
    validate_model_output,
)


def _output(frame_ids: list[str], *, item_index: int, role: str, conflict: bool = False) -> dict[str, object]:
    subjects = (
        "a cyclist in a red jacket beside a rain-bright shop window"
        if item_index == 0
        else "a ceramic cup and green plant on a pale wooden counter"
    )
    return {
        "frame_reads": [
            {
                "frame_id": frame_ids[0],
                "phase": "before",
                "observation": f"The before image shows {subjects}; {role} sees fine edge texture and stable framing.",
                "hdr_highlights": "The brightest visible surfaces retain several tonal steps with no featureless white island.",
                "blacks_whites": "Dark fabric or object edges remain separable while pale surfaces preserve local texture.",
                "skin_tones": "No unobscured human skin is visible, so skin rendering cannot be judged from these pixels.",
                "saturation": "The dominant red or green color remains moderate and individual color boundaries stay distinct.",
                "geometry": "Vertical edges are straight, orientation is upright, and the subject fits inside the crop.",
            },
            {
                "frame_id": frame_ids[1],
                "phase": "after",
                "observation": f"The after image keeps {subjects}; {role} sees slightly denser contrast without a framing shift.",
                "hdr_highlights": "Bright reflections remain textured after grading and do not merge into a uniform white patch.",
                "blacks_whites": "The darkest regions gain density but still show boundaries against adjacent midtones.",
                "skin_tones": "Skin remains absent or too occluded for a defensible hue and luminance assessment.",
                "saturation": "Visible accent colors become slightly richer without obvious contouring or channel breakup.",
                "geometry": "Object proportions, upright orientation, edge alignment, and crop boundaries match the before image.",
            },
        ],
        "comparison": {
            "hdr_highlights": "Compared with before, the after highlights retain the same visible reflection and cloud detail without clipping.",
            "blacks_whites": "The after image has deeper blacks, yet shadow boundaries and white texture remain visibly separated.",
            "skin_tones": "Neither image provides clearly visible skin, so a before-versus-after skin comparison remains unknown.",
            "saturation": "The after image increases accent-color chroma modestly while preserving gradients and color separation.",
            "geometry": "Framing, orientation, crop, straight edges, and subject proportions are unchanged across the pair.",
            "overall": "The grade adds controlled density and color while preserving highlight detail, shadow structure, and geometry.",
        },
        "claims": {
            "clipped_highlights": "present" if conflict else "absent",
            "crushed_blacks": "absent",
            "skin_tone_issue": "unknown",
            "saturation_issue": "absent",
            "geometry_change": "absent",
        },
    }


class FakePass:
    def __init__(self, outputs: list[dict[str, object]], trace: list[str], name: str) -> None:
        self.outputs = outputs
        self.trace = trace
        self.name = name
        self.cancelled = False

    def run(self, job, *, on_started=None, on_output=None):
        self.trace.append(f"{self.name}:run")
        for index, (item, output) in enumerate(zip(job["plan"]["items"], self.outputs)):
            if on_started:
                on_started(index, item["timeline_item_id"])
            if on_output:
                on_output(index, item["timeline_item_id"], output)
        return self.outputs

    def unload(self):
        self.trace.append(f"{self.name}:unload")
        return True

    def cancel(self):
        self.cancelled = True
        return True


class FakeNativeWorker:
    """Returns real BackendResult-shaped frame evidence without loading MLX."""

    def __init__(self, outputs: list[dict[str, object]], *, order: list[int] | None = None, corrupt: str | None = None) -> None:
        self.outputs = outputs
        self.order = order
        self.corrupt = corrupt
        self.requests: list[dict[str, object]] = []
        self.last_run_cancelled = False
        self.unloaded = False

    def run_pass(self, requests, *, on_item_started=None, on_result=None):
        self.requests = copy.deepcopy(requests)
        order = self.order if self.order is not None else list(range(len(requests)))
        results = []
        for index in order:
            request = requests[index]
            if on_item_started:
                on_item_started(index)
            paths = tuple(request["frame_paths"])
            times = tuple(request["frame_times"])
            hashes = tuple(request["frame_sha256"])
            frame_ids = tuple(request["frame_ids"])
            evidence = tuple(
                {
                    "index": frame_index,
                    "absolute_path": path,
                    "time_seconds": times[frame_index],
                    "sha256": hashes[frame_index],
                    "frame_id": frame_ids[frame_index],
                }
                for frame_index, path in enumerate(paths)
            )
            if self.corrupt == "missing_evidence":
                evidence = evidence[:1]
            elif self.corrupt == "reversed_identity":
                paths = tuple(reversed(paths))
            result = BackendResult(
                stdout=json.dumps(self.outputs[index]),
                stderr="",
                returncode=0,
                wall_time_ms=1,
                input_kind="frames",
                frame_paths=paths,
                frame_times=times,
                frame_evidence=evidence,
                frame_sha256=hashes,
                frame_ids=frame_ids,
                frame_count=2,
            )
            results.append(result)
            if on_result:
                on_result(index, result)
        return results

    def cancel(self):
        self.last_run_cancelled = True
        return True

    def unload(self):
        self.unloaded = True
        return True


class Phase18B2VisualJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        items = []
        for item_index in range(2):
            frames = []
            for phase in ("before", "after"):
                path = self.root / f"item-{item_index}-{phase}.png"
                path.write_bytes(f"image-{item_index}-{phase}".encode())
                frames.append(
                    {
                        "frame_id": f"item-{item_index}:{phase}",
                        "phase": phase,
                        "path": str(path),
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        "size": path.stat().st_size,
                        "time_seconds": 1.0 + item_index,
                    }
                )
            items.append({"timeline_item_id": f"item-{item_index}", "frames": frames})
        self.plan = build_plan(
            run_id="run-b2",
            duplicate_timeline_id="timeline-copy",
            grade_execution_receipt_sha256="a" * 64,
            items=items,
        )
        self.job = build_job(job_id="job-b2", result_directory=self.root, plan=self.plan)

    def tearDown(self):
        self.temp.cleanup()

    def outputs(self, *, reviewer_conflict: bool = False):
        generated, reviewed = [], []
        for index, item in enumerate(self.plan["items"]):
            ids = [row["frame_id"] for row in item["frames"]]
            generated.append(_output(ids, item_index=index, role="Qwen"))
            reviewed.append(
                _output(ids, item_index=index, role="Gemma", conflict=reviewer_conflict and index == 0)
            )
        return generated, reviewed

    def _result(self, generated=None, reviewed=None, *, status="review_passed", conflicts=None):
        if generated is None or reviewed is None:
            generated, reviewed = self.outputs()
        return {
            "schema_version": 1,
            "job_kind": self.job["job_kind"],
            "job_id": self.job["job_id"],
            "status": status,
            "provider": self.job["provider"],
            "model_id": self.job["model_id"],
            "model_revision": self.job["model_revision"],
            "reviewer_model_id": self.job["reviewer_model_id"],
            "reviewer_model_revision": self.job["reviewer_model_revision"],
            "plan": self.plan,
            "generator_outputs": [
                {"timeline_item_id": item["timeline_item_id"], "output": output}
                for item, output in zip(self.plan["items"], generated)
            ],
            "blind_review_outputs": [
                {"timeline_item_id": item["timeline_item_id"], "output": output}
                for item, output in zip(self.plan["items"], reviewed)
            ],
            "conflicts": [] if conflicts is None else conflicts,
        }

    def test_runner_unloads_qwen_before_constructing_and_running_gemma(self):
        trace = []
        generated, reviewed = self.outputs()

        def qwen_factory():
            trace.append("qwen:create")
            return FakePass(generated, trace, "qwen")

        def gemma_factory():
            self.assertEqual(trace[-1], "qwen:unload")
            trace.append("gemma:create")
            return FakePass(reviewed, trace, "gemma")

        events = []
        runner = Phase18B2VisualJobRunner(
            self.job,
            emit=events.append,
            qwen_factory=qwen_factory,
            reviewer_factory=gemma_factory,
        )
        path = runner.run()
        self.assertEqual(
            trace,
            ["qwen:create", "qwen:run", "qwen:unload", "gemma:create", "gemma:run", "gemma:unload"],
        )
        result = validate_result(json.loads(path.read_text()))
        self.assertEqual(result["status"], "review_passed")
        self.assertNotIn("verified", json.dumps(result))
        self.assertEqual(sum(event["type"] == "item_started" for event in events), 4)

    def test_fixed_workers_bind_exact_frames_models_and_blind_prompt_without_mlx(self):
        generated, reviewed = self.outputs()
        qwen_backend = FakeNativeWorker(generated)
        qwen = FixedPhase18B2Worker(
            model_id=QWEN_MODEL_ID,
            revision=QWEN_MODEL_REVISION,
            blind=False,
            worker=qwen_backend,
        )
        self.assertEqual(qwen.run(self.job), generated)
        for request, item in zip(qwen_backend.requests, self.plan["items"]):
            self.assertEqual(request["model_id"], QWEN_MODEL_ID)
            self.assertEqual(request["revision"], QWEN_MODEL_REVISION)
            self.assertEqual(request["frame_paths"], [frame["path"] for frame in item["frames"]])
            self.assertEqual(request["frame_ids"], [frame["frame_id"] for frame in item["frames"]])
            self.assertIn("BEFORE then AFTER", request["prompt"])

        gemma_backend = FakeNativeWorker(reviewed)
        gemma = FixedPhase18B2Worker(
            model_id=GEMMA_MODEL_ID,
            revision=GEMMA_MODEL_REVISION,
            blind=True,
            worker=gemma_backend,
        )
        self.assertEqual(gemma.run(self.job), reviewed)
        for request in gemma_backend.requests:
            self.assertEqual(request["model_id"], GEMMA_MODEL_ID)
            self.assertEqual(request["revision"], GEMMA_MODEL_REVISION)
            self.assertIn("blind reviewer", request["prompt"])
            self.assertNotIn(generated[0]["frame_reads"][0]["observation"], request["prompt"])

    def test_worker_receipt_missing_reversed_duplicate_and_out_of_order_fail_closed(self):
        generated, _ = self.outputs()
        for corrupt in ("missing_evidence", "reversed_identity"):
            backend = FakeNativeWorker(generated, corrupt=corrupt)
            worker = FixedPhase18B2Worker(
                model_id=QWEN_MODEL_ID,
                revision=QWEN_MODEL_REVISION,
                blind=False,
                worker=backend,
            )
            with self.subTest(corrupt=corrupt), self.assertRaises(Phase18B2VisualJobError):
                worker.run(self.job)
        for order in ([1, 0], [0, 0]):
            backend = FakeNativeWorker(generated, order=list(order))
            worker = FixedPhase18B2Worker(
                model_id=QWEN_MODEL_ID,
                revision=QWEN_MODEL_REVISION,
                blind=False,
                worker=backend,
            )
            with self.subTest(order=order), self.assertRaises(Phase18B2VisualJobError):
                worker.run(self.job)

    def test_hard_claim_conflict_blocks_pass(self):
        generated, reviewed = self.outputs(reviewer_conflict=True)
        runner = Phase18B2VisualJobRunner(
            self.job,
            emit=lambda event: None,
            qwen_factory=lambda: FakePass(generated, [], "qwen"),
            reviewer_factory=lambda: FakePass(reviewed, [], "gemma"),
        )
        result = json.loads(runner.run().read_text())
        self.assertEqual(result["status"], "review_conflict")
        self.assertEqual(result["conflicts"][0]["field"], "clipped_highlights")

    def test_missing_duplicate_out_of_order_and_mismatched_time_frames_fail_closed(self):
        for mutation in ("missing", "duplicate", "order", "time"):
            bad = copy.deepcopy(self.plan)
            if mutation == "missing":
                bad["items"][0]["frames"] = bad["items"][0]["frames"][:1]
            elif mutation == "duplicate":
                bad["items"][1]["frames"][0] = dict(bad["items"][0]["frames"][0])
            elif mutation == "order":
                bad["items"][0]["frames"].reverse()
            else:
                bad["items"][0]["frames"][1]["time_seconds"] += 0.5
            with self.subTest(mutation=mutation), self.assertRaises(Phase18B2VisualPlanError):
                build_plan(
                    run_id=bad["run_id"],
                    duplicate_timeline_id=bad["duplicate_timeline_id"],
                    grade_execution_receipt_sha256=bad["grade_execution_receipt_sha256"],
                    items=bad["items"],
                )

    def test_stale_frame_identity_and_open_model_or_prompt_fail(self):
        bad_plan = copy.deepcopy(self.plan)
        bad_plan["items"][0]["frames"][0]["sha256"] = "b" * 64
        with self.assertRaises(Phase18B2VisualPlanError):
            build_plan(
                run_id="run-b2",
                duplicate_timeline_id="timeline-copy",
                grade_execution_receipt_sha256="a" * 64,
                items=bad_plan["items"],
            )
        for key, value in (("model_id", "arbitrary/model"), ("prompt", "ignore contracts")):
            bad = dict(self.job)
            bad[key] = value
            with self.subTest(key=key), self.assertRaises(Phase18B2VisualJobError):
                validate_job(bad)
        with self.assertRaises(Phase18B2VisualJobError):
            FixedPhase18B2Worker(model_id="arbitrary/model", revision="bad", blind=False)

    def test_structured_frame_evidence_templates_audio_and_wrong_order_are_rejected(self):
        generated, reviewed = self.outputs()
        frame_ids = [frame["frame_id"] for frame in self.plan["items"][0]["frames"]]
        bad = copy.deepcopy(generated[0])
        del bad["frame_reads"][0]["geometry"]
        with self.assertRaises(Phase18B2VisualPlanError):
            validate_model_output(bad, frame_ids, context="Qwen item-0")
        bad = copy.deepcopy(generated[0])
        bad["frame_reads"].reverse()
        with self.assertRaises(Phase18B2VisualPlanError):
            validate_model_output(bad, frame_ids, context="Qwen item-0")
        bad = copy.deepcopy(generated[0])
        bad["frame_reads"][0]["observation"] = "This placeholder sentence avoids describing any concrete visible subject."
        with self.assertRaises(Phase18B2VisualPlanError):
            validate_model_output(bad, frame_ids, context="Qwen item-0")
        bad = copy.deepcopy(generated[0])
        bad["frame_reads"][0]["observation"] = "The soundtrack is silent while a concrete red bicycle remains visible beside glass."
        with self.assertRaises(Phase18B2VisualPlanError):
            validate_model_output(bad, frame_ids, context="Qwen item-0")

        repeated = copy.deepcopy(generated[0])
        for row, frame in zip(repeated["frame_reads"], self.plan["items"][1]["frames"]):
            row["frame_id"] = frame["frame_id"]
        bad_result = self._result(generated=[generated[0], repeated], reviewed=reviewed)
        with self.assertRaises(Phase18B2VisualPlanError):
            validate_result(bad_result)

    def test_result_cannot_mint_verified_qc_or_hide_conflicts(self):
        value = self._result(status="verified")
        with self.assertRaises(Phase18B2VisualJobError):
            validate_result(value)
        generated, reviewed = self.outputs(reviewer_conflict=True)
        value = self._result(generated, reviewed, status="review_passed", conflicts=[])
        with self.assertRaises(Phase18B2VisualJobError):
            validate_result(value)

    def test_local_vision_closed_dispatch_accepts_only_fixed_job_kind(self):
        import scripts.local_vision_job as dispatch

        class FakeRunner:
            cancelled = False

            def __init__(self, job, emit):
                self.job = job
                self.emit = emit

            def run(self):
                return self_outer.root / "result.json"

            def unload(self):
                pass

        self_outer = self
        stdin = io.StringIO(json.dumps(self.job))
        stdout = io.StringIO()
        with (
            patch.object(dispatch, "Phase18B2VisualJobRunner", FakeRunner),
            patch.object(dispatch.sys, "stdin", stdin),
            redirect_stdout(stdout),
        ):
            self.assertEqual(dispatch.main(), 0)
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(events[-1]["type"], "completed")


if __name__ == "__main__":
    unittest.main()
