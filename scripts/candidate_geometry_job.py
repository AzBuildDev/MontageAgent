"""Long-running fixed Qwen/Gemma job for pre-repair candidate geometry."""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

try:
    from .candidate_geometry_plan import (
        JOB_KIND,
        REPAIR_PLAN_FILENAME,
        RESULT_FILENAME,
        CandidateGeometryPlanError,
        assemble_candidate_repair_plan,
        build_candidate_geometry_plan,
        candidate_geometry_output_schema,
        geometry_frame_id,
        validate_candidate_capture_bundle,
        validate_candidate_geometry_output,
        validate_candidate_geometry_plan,
        validate_candidate_geometry_result_payload,
        write_json,
    )
    from .candidate_vision_job import GEMMA_MODEL_ID, GEMMA_MODEL_REVISION
    from .local_qwen_vision_provider import (
        DEFAULT_MODEL_ID,
        DEFAULT_MODEL_REVISION,
        LocalQwenVisionProvider,
        VisionTask,
        VisionTaskBatch,
        VisionTaskPlan,
        validate_frame_result_evidence,
    )
    from .native_video_backend import BackendResult, NativeVideoWorkerBackend
except ImportError:  # pragma: no cover - direct execution
    from candidate_geometry_plan import (
        JOB_KIND,
        REPAIR_PLAN_FILENAME,
        RESULT_FILENAME,
        CandidateGeometryPlanError,
        assemble_candidate_repair_plan,
        build_candidate_geometry_plan,
        candidate_geometry_output_schema,
        geometry_frame_id,
        validate_candidate_capture_bundle,
        validate_candidate_geometry_output,
        validate_candidate_geometry_plan,
        validate_candidate_geometry_result_payload,
        write_json,
    )
    from candidate_vision_job import GEMMA_MODEL_ID, GEMMA_MODEL_REVISION
    from local_qwen_vision_provider import (
        DEFAULT_MODEL_ID,
        DEFAULT_MODEL_REVISION,
        LocalQwenVisionProvider,
        VisionTask,
        VisionTaskBatch,
        VisionTaskPlan,
        validate_frame_result_evidence,
    )
    from native_video_backend import BackendResult, NativeVideoWorkerBackend


SCHEMA_VERSION = 1
PROVIDER = "local_qwen"
JOB_KEYS = frozenset(
    (
        "schema_version",
        "job_kind",
        "job_id",
        "provider",
        "model_id",
        "model_revision",
        "input_kind",
        "run_id",
        "manifest_sha256",
        "capture_bundle_path",
        "review_plan",
        "total_items",
        "batch_count",
        "plan",
    )
)
RESULT_KEYS = frozenset(
    (
        "schema_version",
        "job_kind",
        "job_id",
        "status",
        "provider",
        "model_id",
        "model_revision",
        "reviewer_model_id",
        "reviewer_model_revision",
        "run_id",
        "manifest_sha256",
        "capture_bundle_path",
        "review_plan",
        "plan",
        "generator_outputs",
        "blind_review_outputs",
        "conflicts",
        "repair_plan_path",
    )
)


class CandidateGeometryJobError(RuntimeError):
    pass


def _error(message: str) -> None:
    raise CandidateGeometryJobError(message)


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateGeometryJobError(f"{label} is not readable JSON") from exc
    if not isinstance(value, dict):
        _error(f"{label} must be an object")
    return value


def validate_job(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != JOB_KEYS:
        _error("candidate geometry job shape is not closed")
    fixed = {
        "schema_version": SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "provider": PROVIDER,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "input_kind": "frames",
    }
    for key, expected in fixed.items():
        if value.get(key) != expected:
            _error(f"candidate geometry job {key} is not supported")
    if not isinstance(value.get("job_id"), str) or not value["job_id"]:
        _error("candidate geometry job_id is required")
    path_value = value.get("capture_bundle_path")
    if not isinstance(path_value, str):
        _error("candidate geometry capture_bundle_path is required")
    capture_path = Path(path_value)
    if not capture_path.is_absolute() or not capture_path.is_file():
        _error("candidate geometry capture_bundle_path must be an absolute existing file")
    capture = _load_json(capture_path, "candidate capture bundle")
    review_plan = value.get("review_plan")
    if not isinstance(review_plan, dict):
        _error("candidate geometry review_plan is required")
    try:
        validate_candidate_capture_bundle(capture, review_plan)
        plan = validate_candidate_geometry_plan(value.get("plan"), review_plan, capture)
    except CandidateGeometryPlanError as exc:
        raise CandidateGeometryJobError(str(exc)) from exc
    expected = {
        "run_id": capture["run_id"],
        "manifest_sha256": capture["manifest_sha256"],
        "total_items": plan["total_candidates"],
        "batch_count": plan["batch_count"],
    }
    for key, expected_value in expected.items():
        if value.get(key) != expected_value:
            _error(f"candidate geometry job {key} is stale")
    return dict(value)


def _tasks_from_job(job: dict[str, Any]) -> VisionTaskPlan:
    batches = []
    for batch in job["plan"]["batches"]:
        tasks = []
        for candidate in batch["candidates"]:
            frames = candidate["frames"]
            candidate_id = candidate["candidate_id"]
            tasks.append(
                VisionTask(
                    item_id=candidate_id,
                    input_kind="frames",
                    frame_paths=tuple(frame["absolute_path"] for frame in frames),
                    frame_times=tuple(frame["time_seconds"] for frame in frames),
                    frame_sha256=tuple(frame["bytes_sha256"] for frame in frames),
                    frame_ids=tuple(geometry_frame_id(candidate_id, frame["index"]) for frame in frames),
                    clip_id=candidate_id,
                    chunk_id=batch["batch_id"],
                    role="candidate_picture_geometry",
                    segment_plan_sha256=job["manifest_sha256"],
                )
            )
        batches.append(VisionTaskBatch(batch["batch_id"], tuple(tasks)))
    return VisionTaskPlan(
        purpose=JOB_KIND,
        input_kind="frames",
        batches=tuple(batches),
        model_revision=DEFAULT_MODEL_REVISION,
        plan_id=job["job_id"],
        run_binding={"run_id": job["run_id"], "manifest_sha256": job["manifest_sha256"]},
        batch_size=15,
    )


def _blind_prompt(task: VisionTask) -> str:
    return (
        "Independently inspect every supplied raw Resolve-rendered frame in exact order. "
        f"The frame IDs are: {', '.join(task.frame_ids)}. Return only schema JSON. Decide what correction "
        "Resolve must apply for upright orientation and whether a horizontal or vertical flip is visibly "
        "required. Check for black or empty fit borders. Use unknown unless pixels clearly establish the "
        "answer; never use filenames, metadata, another model answer, or audio."
    )


class LocalGemmaGeometryReviewer:
    def __init__(self, worker: NativeVideoWorkerBackend | None = None) -> None:
        self._worker = worker or NativeVideoWorkerBackend(offline=True)
        self._active = False
        self._cancel_requested = False

    @property
    def cancelled(self) -> bool:
        return self._cancel_requested or bool(getattr(self._worker, "last_run_cancelled", False))

    def cancel(self) -> bool:
        self._cancel_requested = True
        cancel = getattr(self._worker, "cancel", None)
        return bool(cancel()) if callable(cancel) else False

    def unload(self) -> bool:
        unload = getattr(self._worker, "unload", None)
        return bool(unload()) if callable(unload) else False

    def run_plan(self, plan: VisionTaskPlan, *, on_item_started=None, on_output=None) -> list[dict[str, Any]]:
        if self._active:
            _error("Gemma geometry reviewer already has an active plan")
        self._active = True
        tasks = plan.tasks
        outputs: dict[int, dict[str, Any]] = {}
        failures = []
        requests = [
            {
                "request_id": f"{plan.plan_id}:geometry-blind:{task.item_id}",
                "clip_id": task.item_id,
                "chunk_id": task.chunk_id,
                "role": "candidate_geometry_blind_reviewer",
                "segment_plan_sha256": task.segment_plan_sha256,
                "model_id": GEMMA_MODEL_ID,
                "revision": GEMMA_MODEL_REVISION,
                "model_revision": GEMMA_MODEL_REVISION,
                "input_kind": "frames",
                "max_edge": 1920,
                "prompt": _blind_prompt(task),
                "max_tokens": 2048,
                "temperature": 0.0,
                "thinking_mode": "disabled",
                "runtime_config": {"role": "candidate_geometry_blind_reviewer", "local_only": True},
                "json_schema": candidate_geometry_output_schema(task.frame_ids),
                "frame_paths": list(task.frame_paths),
                "frame_times": list(task.frame_times),
                "frame_sha256": list(task.frame_sha256),
                "frame_ids": list(task.frame_ids),
            }
            for task in tasks
        ]

        def started(index: int) -> None:
            if on_item_started is not None:
                on_item_started(index, tasks[index])

        def completed(index: int, result: BackendResult) -> None:
            task = tasks[index]
            if result.returncode:
                failures.append(f"{task.item_id}: Gemma geometry worker failed")
                return
            try:
                validate_frame_result_evidence(task, result)
                output = validate_candidate_geometry_output(
                    json.loads(result.stdout), task.frame_ids, context=f"blind geometry {task.item_id}"
                )
            except (json.JSONDecodeError, CandidateGeometryPlanError, ValueError, TypeError) as exc:
                failures.append(f"{task.item_id}: {exc}")
                return
            outputs[index] = output
            if on_output is not None:
                on_output(index, task, output)

        try:
            results = self._worker.run_pass(requests, on_item_started=started, on_result=completed)
            if self.cancelled:
                _error("Gemma geometry review was cancelled")
            if len(results) != len(tasks) or len(outputs) != len(tasks) or failures:
                _error("; ".join(failures) if failures else "Gemma geometry coverage is incomplete")
            return [outputs[index] for index in range(len(tasks))]
        finally:
            self._active = False


def validate_result(value: Any, capture_bundle_path: str | Path):
    if not isinstance(value, dict) or set(value) != RESULT_KEYS:
        _error("candidate geometry result shape is not closed")
    capture_path = Path(capture_bundle_path).resolve()
    capture = _load_json(capture_path, "candidate capture bundle")
    fixed = {
        "schema_version": SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "status": "repair_plan_ready",
        "provider": PROVIDER,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "reviewer_model_id": GEMMA_MODEL_ID,
        "reviewer_model_revision": GEMMA_MODEL_REVISION,
        "capture_bundle_path": str(capture_path),
    }
    for key, expected in fixed.items():
        if value.get(key) != expected:
            _error(f"candidate geometry result {key} is invalid")
    review_plan = value.get("review_plan")
    try:
        validate_candidate_capture_bundle(capture, review_plan)
        plan = validate_candidate_geometry_plan(value.get("plan"), review_plan, capture)
        generated, reviewed, conflicts = validate_candidate_geometry_result_payload(
            value.get("generator_outputs"), value.get("blind_review_outputs"), plan
        )
    except CandidateGeometryPlanError as exc:
        raise CandidateGeometryJobError(str(exc)) from exc
    if value.get("run_id") != capture["run_id"] or value.get("manifest_sha256") != capture["manifest_sha256"]:
        _error("candidate geometry result run binding is stale")
    if value.get("conflicts") != conflicts:
        _error("candidate geometry result conflicts are inconsistent")
    repair_path = Path(value.get("repair_plan_path", ""))
    expected_repair_path = capture_path.parent / REPAIR_PLAN_FILENAME
    if repair_path != expected_repair_path or not repair_path.is_file():
        _error("candidate geometry result repair plan path is invalid")
    expected_repair = assemble_candidate_repair_plan(
        review_plan=review_plan,
        capture_bundle=capture,
        geometry_plan=plan,
        generator_outputs=generated,
        reviewer_outputs=reviewed,
        output_directory=capture_path.parent / "repaired_frames",
    )
    if _load_json(repair_path, "candidate repair plan") != expected_repair:
        _error("candidate geometry repair plan is not the deterministic projection of its model outputs")
    normalized = dict(value)
    normalized["generator_outputs"] = generated
    normalized["blind_review_outputs"] = reviewed
    normalized["conflicts"] = conflicts
    return normalized, capture


class CandidateGeometryJobRunner:
    def __init__(self, job: dict[str, Any], *, emit: Callable[[dict[str, Any]], None], qwen_factory=LocalQwenVisionProvider, reviewer_factory=LocalGemmaGeometryReviewer) -> None:
        self.job = validate_job(job)
        self.emit = emit
        self.qwen_factory = qwen_factory
        self.reviewer_factory = reviewer_factory
        self._lock = threading.RLock()
        self._cancelled = False
        self._active: Any = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            active = self._active
        if active is not None:
            active.cancel()

    def unload(self) -> None:
        with self._lock:
            active = self._active
        if active is not None:
            active.unload()

    def _set_active(self, value: Any | None) -> None:
        with self._lock:
            self._active = value

    def _callbacks(self, plan: VisionTaskPlan, complete):
        offsets = {}
        cursor = 0
        for batch_index, batch in enumerate(plan.batches, 1):
            for item_offset, _ in enumerate(batch.tasks):
                offsets[cursor + item_offset] = (batch_index, len(batch.tasks), item_offset == 0)
            cursor += len(batch.tasks)

        def started(index: int, task: VisionTask) -> None:
            batch_index, item_count, first = offsets[index]
            if first:
                self.emit({"type": "batch_started", "batch_index": batch_index, "batch_count": len(plan.batches), "item_count": item_count})

        def completed(index: int, task: VisionTask, output: Any) -> None:
            complete(index, task, output)
            self.emit({
                "type": "item_completed",
                "item_index": index + 1,
                "item_id": task.item_id,
                "completed_items": index + 1,
                "total_items": len(plan.tasks),
            })

        return started, completed

    def run(self) -> Path | None:
        plan = _tasks_from_job(self.job)
        total = len(plan.tasks)
        self.emit({"type": "ready", "job_id": self.job["job_id"], "model": DEFAULT_MODEL_ID, "batch_count": len(plan.batches), "total_items": total})
        if self.cancelled:
            return None
        generated: dict[int, dict[str, Any]] = {}
        self.emit({"type": "review_started", "review_kind": "qwen_geometry"})
        qwen = self.qwen_factory()
        self._set_active(qwen)
        started, completed = self._callbacks(plan, lambda index, task, observation: generated.__setitem__(index, dict(observation.report)))
        try:
            receipt = qwen.run_plan(plan, on_item_started=started, on_observation=lambda index, observation: completed(index, plan.tasks[index], observation))
        finally:
            qwen.unload()
            self._set_active(None)
        if self.cancelled or receipt.status == "cancelled":
            return None
        if receipt.status != "completed" or len(generated) != total:
            _error(receipt.error or "Qwen geometry coverage is incomplete")

        reviewed: dict[int, dict[str, Any]] = {}
        self.emit({"type": "review_started", "review_kind": "gemma_geometry_blind_review"})
        reviewer = self.reviewer_factory()
        self._set_active(reviewer)
        started, completed = self._callbacks(plan, lambda index, task, output: reviewed.__setitem__(index, dict(output)))
        try:
            reviewer.run_plan(plan, on_item_started=started, on_output=lambda index, task, output: completed(index, task, output))
        finally:
            reviewer.unload()
            self._set_active(None)
        if self.cancelled:
            return None

        generator_rows = [{"candidate_id": task.item_id, "output": generated[index]} for index, task in enumerate(plan.tasks)]
        reviewer_rows = [{"candidate_id": task.item_id, "output": reviewed[index]} for index, task in enumerate(plan.tasks)]
        _, _, conflicts = validate_candidate_geometry_result_payload(generator_rows, reviewer_rows, self.job["plan"])
        capture_path = Path(self.job["capture_bundle_path"]).resolve()
        capture = _load_json(capture_path, "candidate capture bundle")
        repair_plan = assemble_candidate_repair_plan(
            review_plan=self.job["review_plan"],
            capture_bundle=capture,
            geometry_plan=self.job["plan"],
            generator_outputs=generator_rows,
            reviewer_outputs=reviewer_rows,
            output_directory=capture_path.parent / "repaired_frames",
        )
        repair_path = write_json(capture_path.parent / REPAIR_PLAN_FILENAME, repair_plan)
        result = {
            "schema_version": SCHEMA_VERSION,
            "job_kind": JOB_KIND,
            "job_id": self.job["job_id"],
            "status": "repair_plan_ready",
            "provider": PROVIDER,
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "run_id": self.job["run_id"],
            "manifest_sha256": self.job["manifest_sha256"],
            "capture_bundle_path": str(capture_path),
            "review_plan": self.job["review_plan"],
            "plan": self.job["plan"],
            "generator_outputs": generator_rows,
            "blind_review_outputs": reviewer_rows,
            "conflicts": conflicts,
            "repair_plan_path": str(repair_path),
        }
        normalized, _ = validate_result(result, capture_path)
        result_path = capture_path.parent / RESULT_FILENAME
        write_json(result_path, normalized)
        return result_path


def build_job(*, job_id: str, review_plan: dict[str, Any], capture_bundle_path: str | Path) -> dict[str, Any]:
    path = Path(capture_bundle_path).resolve()
    capture = _load_json(path, "candidate capture bundle")
    plan = build_candidate_geometry_plan(review_plan, capture)
    return validate_job({
        "schema_version": SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "job_id": job_id,
        "provider": PROVIDER,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "input_kind": "frames",
        "run_id": capture["run_id"],
        "manifest_sha256": capture["manifest_sha256"],
        "capture_bundle_path": str(path),
        "review_plan": review_plan,
        "total_items": plan["total_candidates"],
        "batch_count": plan["batch_count"],
        "plan": plan,
    })


__all__ = [
    "CandidateGeometryJobError",
    "CandidateGeometryJobRunner",
    "LocalGemmaGeometryReviewer",
    "build_job",
    "validate_job",
    "validate_result",
]
