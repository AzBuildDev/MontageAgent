"""Long-running local Qwen/Gemma job for repaired Phase 17 candidates."""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

try:
    from .candidate_vision_plan import (
        JOB_KIND,
        RESULT_FILENAME,
        CandidateVisionPlanError,
        build_candidate_vision_plan,
        candidate_frame_id,
        candidate_model_output_schema,
        compare_candidate_claims,
        validate_candidate_model_output,
        validate_candidate_result_payload,
        validate_candidate_review_workspace_receipt,
        validate_candidate_vision_plan,
    )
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
except ImportError:  # pragma: no cover - direct script execution
    from candidate_vision_plan import (
        JOB_KIND,
        RESULT_FILENAME,
        CandidateVisionPlanError,
        build_candidate_vision_plan,
        candidate_frame_id,
        candidate_model_output_schema,
        compare_candidate_claims,
        validate_candidate_model_output,
        validate_candidate_result_payload,
        validate_candidate_review_workspace_receipt,
        validate_candidate_vision_plan,
    )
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
GEMMA_MODEL_ID = "mlx-community/gemma-4-12B-it-4bit"
GEMMA_MODEL_REVISION = "73bcf09092aa277861d5a191b989b666f7f32e8f"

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
        "workspace_receipt_path",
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
        "workspace_receipt_path",
        "review_plan",
        "plan",
        "generator_outputs",
        "blind_review_outputs",
        "conflicts",
    )
)


class CandidateVisionJobError(RuntimeError):
    pass


def _error(message: str) -> None:
    raise CandidateVisionJobError(message)


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateVisionJobError(f"{label} is not readable JSON") from exc
    if not isinstance(value, dict):
        _error(f"{label} must be a JSON object")
    return value


def validate_job(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != JOB_KEYS:
        _error("candidate vision job shape is not closed")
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
            _error(f"candidate vision job {key} is not supported")
    for key in ("job_id", "run_id"):
        if not isinstance(value.get(key), str) or not value[key]:
            _error(f"candidate vision job {key} is required")
    receipt_value = value.get("workspace_receipt_path")
    if not isinstance(receipt_value, str) or not receipt_value:
        _error("workspace_receipt_path is required")
    receipt_path = Path(receipt_value)
    if not receipt_path.is_absolute() or not receipt_path.is_file():
        _error("workspace_receipt_path must be an absolute existing file")
    receipt = _load_json_object(receipt_path, "candidate workspace receipt")
    review_plan = value.get("review_plan")
    if not isinstance(review_plan, dict):
        _error("candidate review_plan must be an object")
    try:
        validate_candidate_review_workspace_receipt(receipt, review_plan)
        plan = validate_candidate_vision_plan(value.get("plan"), review_plan, receipt)
    except CandidateVisionPlanError as exc:
        raise CandidateVisionJobError(str(exc)) from exc
    expected = {
        "run_id": receipt["run_id"],
        "manifest_sha256": receipt["manifest_sha256"],
        "total_items": plan["total_candidates"],
        "batch_count": plan["batch_count"],
    }
    for key, expected_value in expected.items():
        if value.get(key) != expected_value:
            _error(f"candidate vision job {key} does not match its repaired workspace")
    return dict(value)


def _tasks_from_job(job: dict[str, Any]) -> VisionTaskPlan:
    batches: list[VisionTaskBatch] = []
    for batch in job["plan"]["batches"]:
        tasks: list[VisionTask] = []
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
                    frame_ids=tuple(candidate_frame_id(candidate_id, frame["index"]) for frame in frames),
                    clip_id=candidate_id,
                    chunk_id=batch["batch_id"],
                    role=f"editorial slot {candidate['slot_id']}",
                    source_sha256=candidate["source_sha256"],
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
    identities = ", ".join(task.frame_ids)
    return (
        "Independently read every supplied Resolve-rendered repaired image in exact order. "
        f"The frame IDs are: {identities}. Return only the schema JSON. Read every frame, make an "
        "independent accept/reject decision, and verify normal orientation, mirror and border fit from "
        "pixels. Describe concrete visible content and editorial usability. Never use filenames, metadata "
        "or another model's answer, and never claim audio."
    )


class LocalGemmaCandidateReviewer:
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

    def run_plan(
        self,
        plan: VisionTaskPlan,
        *,
        on_item_started: Callable[[int, VisionTask], None] | None = None,
        on_output: Callable[[int, VisionTask, dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        if self._active:
            _error("Gemma candidate reviewer already has an active plan")
        self._active = True
        tasks = plan.tasks
        outputs: dict[int, dict[str, Any]] = {}
        failures: list[str] = []
        requests = [
            {
                "request_id": f"{plan.plan_id}:blind:{task.item_id}",
                "clip_id": task.item_id,
                "chunk_id": task.chunk_id,
                "role": "candidate_blind_reviewer",
                "source_sha256": task.source_sha256,
                "segment_plan_sha256": task.segment_plan_sha256,
                "model_id": GEMMA_MODEL_ID,
                "revision": GEMMA_MODEL_REVISION,
                "model_revision": GEMMA_MODEL_REVISION,
                "input_kind": "frames",
                "max_edge": 1920,
                "prompt": _blind_prompt(task),
                "max_tokens": 4096,
                "temperature": 0.0,
                "thinking_mode": "disabled",
                "runtime_config": {"role": "candidate_blind_reviewer", "local_only": True},
                "json_schema": candidate_model_output_schema(task.frame_ids),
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
                failures.append(f"{task.item_id}: Gemma worker failed")
                return
            try:
                if result.input_kind != "frames":
                    _error("Gemma worker returned the wrong input kind")
                validate_frame_result_evidence(task, result)
                output = validate_candidate_model_output(
                    json.loads(result.stdout),
                    task.frame_ids,
                    context=f"blind candidate {task.item_id}",
                )
            except (json.JSONDecodeError, CandidateVisionPlanError, CandidateVisionJobError, ValueError, TypeError) as exc:
                failures.append(f"{task.item_id}: {exc}")
                return
            outputs[index] = output
            if on_output is not None:
                on_output(index, task, output)

        try:
            results = self._worker.run_pass(requests, on_item_started=started, on_result=completed)
            if self.cancelled:
                _error("Gemma candidate review was cancelled")
            if len(results) != len(tasks) or len(outputs) != len(tasks) or failures:
                _error("; ".join(failures) if failures else "Gemma candidate review coverage is incomplete")
            return [outputs[index] for index in range(len(tasks))]
        finally:
            self._active = False


def validate_result(value: Any, workspace_receipt_path: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(value, dict) or set(value) != RESULT_KEYS:
        _error("candidate vision result shape is not closed")
    receipt_path = Path(workspace_receipt_path).resolve()
    receipt = _load_json_object(receipt_path, "candidate workspace receipt")
    fixed = {
        "schema_version": SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "status": "review_completed",
        "provider": PROVIDER,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "reviewer_model_id": GEMMA_MODEL_ID,
        "reviewer_model_revision": GEMMA_MODEL_REVISION,
        "workspace_receipt_path": str(receipt_path),
    }
    for key, expected in fixed.items():
        if value.get(key) != expected:
            _error(f"candidate vision result {key} is invalid")
    review_plan = value.get("review_plan")
    if not isinstance(review_plan, dict):
        _error("candidate vision result review_plan is invalid")
    try:
        validate_candidate_review_workspace_receipt(receipt, review_plan)
        plan = validate_candidate_vision_plan(value.get("plan"), review_plan, receipt)
        generated, reviewed, conflicts = validate_candidate_result_payload(
            value.get("generator_outputs"), value.get("blind_review_outputs"), plan
        )
    except CandidateVisionPlanError as exc:
        raise CandidateVisionJobError(str(exc)) from exc
    if value.get("run_id") != receipt["run_id"] or value.get("manifest_sha256") != receipt["manifest_sha256"]:
        _error("candidate vision result run binding is stale")
    if value.get("conflicts") != conflicts:
        _error("candidate vision result conflict list is inconsistent")
    normalized = dict(value)
    normalized["generator_outputs"] = generated
    normalized["blind_review_outputs"] = reviewed
    normalized["conflicts"] = conflicts
    return normalized, receipt


def load_result(result_path: str | Path, workspace_receipt_path: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    path = Path(result_path)
    if not path.is_absolute() or path.name != RESULT_FILENAME:
        _error(f"result_path must name the fixed {RESULT_FILENAME}")
    return validate_result(_load_json_object(path, "candidate vision result"), workspace_receipt_path)


def _write_result(path: Path, value: Mapping[str, Any]) -> None:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    temporary = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with temporary.open("xb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


class CandidateVisionJobRunner:
    def __init__(
        self,
        job: dict[str, Any],
        *,
        emit: Callable[[dict[str, Any]], None],
        qwen_factory: Callable[[], LocalQwenVisionProvider] = LocalQwenVisionProvider,
        reviewer_factory: Callable[[], LocalGemmaCandidateReviewer] = LocalGemmaCandidateReviewer,
    ) -> None:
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

    @staticmethod
    def _batch_metadata(plan: VisionTaskPlan) -> dict[int, tuple[int, int, bool]]:
        metadata: dict[int, tuple[int, int, bool]] = {}
        offset = 0
        for batch_index, batch in enumerate(plan.batches, 1):
            for item_offset, _ in enumerate(batch.tasks):
                metadata[offset + item_offset] = (batch_index, len(batch.tasks), item_offset == 0)
            offset += len(batch.tasks)
        return metadata

    def _callbacks(
        self,
        plan: VisionTaskPlan,
        *,
        on_complete: Callable[[int, VisionTask, Any], None],
    ) -> tuple[Callable[[int, VisionTask], None], Callable[[int, VisionTask, Any], None]]:
        metadata = self._batch_metadata(plan)
        total = len(plan.tasks)

        def started(index: int, task: VisionTask) -> None:
            batch_index, item_count, first = metadata[index]
            if first:
                self.emit({"type": "batch_started", "batch_index": batch_index, "batch_count": len(plan.batches), "item_count": item_count})

        def completed(index: int, task: VisionTask, output: Any) -> None:
            on_complete(index, task, output)
            self.emit({
                "type": "item_completed",
                "item_index": index + 1,
                "item_id": task.item_id,
                "completed_items": index + 1,
                "total_items": total,
            })

        return started, completed

    def run(self) -> Path | None:
        plan = _tasks_from_job(self.job)
        total = len(plan.tasks)
        self.emit({"type": "ready", "job_id": self.job["job_id"], "model": DEFAULT_MODEL_ID, "batch_count": len(plan.batches), "total_items": total})
        if self.cancelled:
            return None

        generated: dict[int, dict[str, Any]] = {}
        self.emit({"type": "review_started", "review_kind": "qwen_generation"})
        qwen = self.qwen_factory()
        self._set_active(qwen)
        started, completed = self._callbacks(plan, on_complete=lambda index, task, observation: generated.__setitem__(index, dict(observation.report)))
        try:
            receipt = qwen.run_plan(plan, on_item_started=started, on_observation=lambda index, observation: completed(index, plan.tasks[index], observation))
        finally:
            qwen.unload()
            self._set_active(None)
        if self.cancelled or receipt.status == "cancelled":
            return None
        if receipt.status != "completed" or len(generated) != total:
            _error(receipt.error or "Qwen candidate coverage is incomplete")

        reviewed: dict[int, dict[str, Any]] = {}
        self.emit({"type": "review_started", "review_kind": "gemma_blind_review"})
        reviewer = self.reviewer_factory()
        self._set_active(reviewer)
        started, completed = self._callbacks(plan, on_complete=lambda index, task, output: reviewed.__setitem__(index, dict(output)))
        try:
            reviewer.run_plan(plan, on_item_started=started, on_output=lambda index, task, output: completed(index, task, output))
        finally:
            reviewer.unload()
            self._set_active(None)
        if self.cancelled:
            return None

        generator_rows = [{"candidate_id": task.item_id, "output": generated[index]} for index, task in enumerate(plan.tasks)]
        reviewer_rows = [{"candidate_id": task.item_id, "output": reviewed[index]} for index, task in enumerate(plan.tasks)]
        _, _, conflicts = validate_candidate_result_payload(generator_rows, reviewer_rows, self.job["plan"])
        result = {
            "schema_version": SCHEMA_VERSION,
            "job_kind": JOB_KIND,
            "job_id": self.job["job_id"],
            "status": "review_completed",
            "provider": PROVIDER,
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "run_id": self.job["run_id"],
            "manifest_sha256": self.job["manifest_sha256"],
            "workspace_receipt_path": str(Path(self.job["workspace_receipt_path"]).resolve()),
            "review_plan": self.job["review_plan"],
            "plan": self.job["plan"],
            "generator_outputs": generator_rows,
            "blind_review_outputs": reviewer_rows,
            "conflicts": conflicts,
        }
        normalized, _ = validate_result(result, self.job["workspace_receipt_path"])
        result_path = Path(self.job["workspace_receipt_path"]).resolve().parent / RESULT_FILENAME
        _write_result(result_path, normalized)
        return result_path


def build_job(*, job_id: str, review_plan: dict[str, Any], workspace_receipt_path: str | Path) -> dict[str, Any]:
    receipt_path = Path(workspace_receipt_path).resolve()
    receipt = _load_json_object(receipt_path, "candidate workspace receipt")
    plan = build_candidate_vision_plan(review_plan, receipt)
    value = {
        "schema_version": SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "job_id": job_id,
        "provider": PROVIDER,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "input_kind": "frames",
        "run_id": receipt["run_id"],
        "manifest_sha256": receipt["manifest_sha256"],
        "workspace_receipt_path": str(receipt_path),
        "review_plan": review_plan,
        "total_items": plan["total_candidates"],
        "batch_count": plan["batch_count"],
        "plan": plan,
    }
    return validate_job(value)


__all__ = [
    "CandidateVisionJobError",
    "CandidateVisionJobRunner",
    "GEMMA_MODEL_ID",
    "GEMMA_MODEL_REVISION",
    "LocalGemmaCandidateReviewer",
    "build_job",
    "load_result",
    "validate_job",
    "validate_result",
]
