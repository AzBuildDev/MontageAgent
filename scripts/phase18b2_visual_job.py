"""Fixed local Qwen generation followed by unloaded Gemma blind review."""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

try:
    from .native_video_backend import BackendResult, NativeVideoWorkerBackend
    from .local_qwen_vision_provider import validate_frame_result_evidence, VisionTask
    from .phase18b2_visual_plan import (
        GEMMA_MODEL_ID,
        GEMMA_MODEL_REVISION,
        JOB_KIND,
        QWEN_MODEL_ID,
        QWEN_MODEL_REVISION,
        RESULT_FILENAME,
        SCHEMA_VERSION,
        Phase18B2VisualPlanError,
        compare_outputs,
        model_output_schema,
        reject_cross_item_templates,
        validate_model_output,
        validate_plan,
    )
except ImportError:  # pragma: no cover
    from native_video_backend import BackendResult, NativeVideoWorkerBackend
    from local_qwen_vision_provider import validate_frame_result_evidence, VisionTask
    from phase18b2_visual_plan import (
        GEMMA_MODEL_ID,
        GEMMA_MODEL_REVISION,
        JOB_KIND,
        QWEN_MODEL_ID,
        QWEN_MODEL_REVISION,
        RESULT_FILENAME,
        SCHEMA_VERSION,
        Phase18B2VisualPlanError,
        compare_outputs,
        model_output_schema,
        reject_cross_item_templates,
        validate_model_output,
        validate_plan,
    )


PROVIDER = "local_fixed_phase18b2_dual_review"
JOB_KEYS = frozenset(("schema_version", "job_kind", "job_id", "provider", "model_id", "model_revision", "reviewer_model_id", "reviewer_model_revision", "input_kind", "result_directory", "total_items", "plan"))
RESULT_KEYS = frozenset(("schema_version", "job_kind", "job_id", "status", "provider", "model_id", "model_revision", "reviewer_model_id", "reviewer_model_revision", "plan", "generator_outputs", "blind_review_outputs", "conflicts"))


class Phase18B2VisualJobError(RuntimeError):
    pass


def _fail(message: str) -> None:
    raise Phase18B2VisualJobError(message)


def validate_job(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != JOB_KEYS:
        _fail("Phase18B2 visual job shape is not closed")
    fixed = {"schema_version": SCHEMA_VERSION, "job_kind": JOB_KIND, "provider": PROVIDER, "model_id": QWEN_MODEL_ID, "model_revision": QWEN_MODEL_REVISION, "reviewer_model_id": GEMMA_MODEL_ID, "reviewer_model_revision": GEMMA_MODEL_REVISION, "input_kind": "frames"}
    if any(value.get(key) != expected for key, expected in fixed.items()):
        _fail("Phase18B2 visual job model or protocol is not fixed")
    if not isinstance(value.get("job_id"), str) or not value["job_id"]:
        _fail("job_id is required")
    directory = Path(value.get("result_directory", ""))
    if not directory.is_absolute() or not directory.is_dir():
        _fail("result_directory must be an existing absolute directory")
    plan = validate_plan(value.get("plan"))
    if value.get("total_items") != plan["total_items"]:
        _fail("job total_items does not match plan")
    return {**value, "result_directory": str(directory.resolve()), "plan": plan}


def build_job(*, job_id: str, result_directory: str | Path, plan: dict[str, Any]) -> dict[str, Any]:
    normalized = validate_plan(plan)
    return validate_job({"schema_version": SCHEMA_VERSION, "job_kind": JOB_KIND, "job_id": job_id, "provider": PROVIDER, "model_id": QWEN_MODEL_ID, "model_revision": QWEN_MODEL_REVISION, "reviewer_model_id": GEMMA_MODEL_ID, "reviewer_model_revision": GEMMA_MODEL_REVISION, "input_kind": "frames", "result_directory": str(Path(result_directory).resolve()), "total_items": normalized["total_items"], "plan": normalized})


def _prompt(item_id: str, frame_ids: list[str], *, blind: bool) -> str:
    role = "You are a blind reviewer and have not seen another model's answer. " if blind else ""
    return role + (
        f"Read both supplied images pixel-by-pixel in exact BEFORE then AFTER order for item {item_id}; "
        f"frame IDs: {frame_ids[0]}, {frame_ids[1]}. Return only one JSON object matching the supplied "
        "schema. For each frame separately, describe concrete visible content and record HDR highlight "
        "retention or clipping, black and white detail, visible skin rendering (state that skin is absent "
        "when none is visible), saturation behavior, and geometry/orientation/crop. Then compare those five "
        "dimensions across the pair and give an overall judgment. Do not reuse boilerplate, infer audio, or "
        "use filenames, paths, metadata, another model's answer, or facts outside the pixels."
    )


class FixedPhase18B2Worker:
    def __init__(self, *, model_id: str, revision: str, blind: bool, worker: NativeVideoWorkerBackend | None = None) -> None:
        expected = (GEMMA_MODEL_ID, GEMMA_MODEL_REVISION) if blind else (QWEN_MODEL_ID, QWEN_MODEL_REVISION)
        if (model_id, revision) != expected:
            _fail("Phase18B2 worker model is fixed by role")
        self.model_id, self.revision, self.blind = model_id, revision, blind
        self._worker = worker or NativeVideoWorkerBackend(offline=True)
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled or bool(getattr(self._worker, "last_run_cancelled", False))

    def cancel(self) -> bool:
        self._cancelled = True
        method = getattr(self._worker, "cancel", None)
        return bool(method()) if callable(method) else False

    def unload(self) -> bool:
        method = getattr(self._worker, "unload", None)
        return bool(method()) if callable(method) else False

    def run(self, job: dict[str, Any], *, on_started: Callable[[int, str], None] | None = None, on_output: Callable[[int, str, dict[str, Any]], None] | None = None) -> list[dict[str, Any]]:
        tasks: list[VisionTask] = []
        requests: list[dict[str, Any]] = []
        for item in job["plan"]["items"]:
            frames, item_id = item["frames"], item["timeline_item_id"]
            task = VisionTask(item_id=item_id, input_kind="frames", frame_paths=tuple(row["path"] for row in frames), frame_times=tuple(row["time_seconds"] for row in frames), frame_sha256=tuple(row["sha256"] for row in frames), frame_ids=tuple(row["frame_id"] for row in frames), role="phase18b2_blind_reviewer" if self.blind else "phase18b2_generator", source_sha256=job["plan"]["grade_execution_receipt_sha256"], segment_plan_sha256=job["plan"]["grade_execution_receipt_sha256"])
            tasks.append(task)
            requests.append({"request_id": f"{job['job_id']}:{'blind' if self.blind else 'generate'}:{item_id}", "clip_id": item_id, "chunk_id": item_id, "role": task.role, "source_sha256": task.source_sha256, "segment_plan_sha256": task.segment_plan_sha256, "model_id": self.model_id, "revision": self.revision, "model_revision": self.revision, "input_kind": "frames", "max_edge": 1920, "prompt": _prompt(item_id, list(task.frame_ids), blind=self.blind), "max_tokens": 4096, "temperature": 0.0, "thinking_mode": "disabled", "runtime_config": {"role": task.role, "local_only": True}, "json_schema": model_output_schema(list(task.frame_ids)), "frame_paths": list(task.frame_paths), "frame_times": list(task.frame_times), "frame_sha256": list(task.frame_sha256), "frame_ids": list(task.frame_ids)})
        outputs: dict[int, dict[str, Any]] = {}
        failures: list[str] = []
        started_order: list[int] = []
        completed_order: list[int] = []

        def started(index: int) -> None:
            if isinstance(index, bool) or not isinstance(index, int) or index != len(started_order) or index >= len(tasks):
                _fail("Phase18B2 worker started an unknown, duplicate, or out-of-order item")
            started_order.append(index)
            if on_started: on_started(index, tasks[index].item_id)

        def completed(index: int, result: BackendResult) -> None:
            if isinstance(index, bool) or not isinstance(index, int) or index != len(completed_order) or index >= len(tasks):
                _fail("Phase18B2 worker returned an unknown, duplicate, or out-of-order item")
            if index not in started_order:
                _fail("Phase18B2 worker returned an item before it started")
            completed_order.append(index)
            task = tasks[index]
            try:
                if result.returncode or result.input_kind != "frames": _fail(f"{task.item_id}: worker failed")
                validate_frame_result_evidence(task, result)
                output = validate_model_output(json.loads(result.stdout), list(task.frame_ids), context=f"{'Gemma' if self.blind else 'Qwen'} {task.item_id}")
                if index in outputs: _fail(f"{task.item_id}: duplicate worker result")
                outputs[index] = output
                if on_output: on_output(index, task.item_id, output)
            except (ValueError, TypeError, json.JSONDecodeError, Phase18B2VisualPlanError, Phase18B2VisualJobError) as exc:
                failures.append(str(exc))
        results = self._worker.run_pass(requests, on_item_started=started, on_result=completed)
        if self.cancelled: _fail("Phase18B2 visual pass was cancelled")
        expected_order = list(range(len(tasks)))
        if started_order != expected_order or completed_order != expected_order:
            _fail("Phase18B2 visual worker callback coverage is incomplete or out of order")
        if len(results) != len(tasks) or len(outputs) != len(tasks) or failures:
            _fail("; ".join(failures) if failures else "Phase18B2 visual coverage is incomplete")
        return [outputs[index] for index in range(len(tasks))]


def validate_result(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != RESULT_KEYS:
        _fail("Phase18B2 visual result shape is not closed")
    fixed = {"schema_version": SCHEMA_VERSION, "job_kind": JOB_KIND, "provider": PROVIDER, "model_id": QWEN_MODEL_ID, "model_revision": QWEN_MODEL_REVISION, "reviewer_model_id": GEMMA_MODEL_ID, "reviewer_model_revision": GEMMA_MODEL_REVISION}
    if any(value.get(key) != expected for key, expected in fixed.items()): _fail("Phase18B2 visual result identity is invalid")
    if not isinstance(value.get("job_id"), str) or not value["job_id"]:
        _fail("Phase18B2 visual result job_id is required")
    plan = validate_plan(value.get("plan")); items = plan["items"]
    normalized_sets: list[list[dict[str, Any]]] = []
    for key, label in (("generator_outputs", "Qwen"), ("blind_review_outputs", "Gemma")):
        rows = value.get(key)
        if not isinstance(rows, list) or len(rows) != len(items): _fail(f"{label} coverage is incomplete")
        normalized = []
        for row, item in zip(rows, items):
            if not isinstance(row, dict) or set(row) != {"timeline_item_id", "output"} or row.get("timeline_item_id") != item["timeline_item_id"]: _fail(f"{label} item order is invalid")
            normalized.append({"timeline_item_id": item["timeline_item_id"], "output": validate_model_output(row["output"], [frame["frame_id"] for frame in item["frames"]], context=f"{label} {item['timeline_item_id']}")})
        reject_cross_item_templates(normalized, label)
        normalized_sets.append(normalized)
    conflicts = []
    for generated, reviewed in zip(*normalized_sets): conflicts.extend(compare_outputs(generated["timeline_item_id"], generated["output"], reviewed["output"]))
    if value.get("conflicts") != conflicts: _fail("Phase18B2 conflict list is inconsistent")
    expected = "review_conflict" if conflicts else "review_passed"
    if value.get("status") != expected: _fail("Phase18B2 result status is inconsistent")
    return {**value, "plan": plan, "generator_outputs": normalized_sets[0], "blind_review_outputs": normalized_sets[1], "conflicts": conflicts}


def _write(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False); handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists(): temporary.unlink()


class Phase18B2VisualJobRunner:
    def __init__(self, job: dict[str, Any], *, emit: Callable[[dict[str, Any]], None], qwen_factory: Callable[[], Any] | None = None, reviewer_factory: Callable[[], Any] | None = None) -> None:
        self.job, self.emit = validate_job(job), emit
        self.qwen_factory = qwen_factory or (lambda: FixedPhase18B2Worker(model_id=QWEN_MODEL_ID, revision=QWEN_MODEL_REVISION, blind=False))
        self.reviewer_factory = reviewer_factory or (lambda: FixedPhase18B2Worker(model_id=GEMMA_MODEL_ID, revision=GEMMA_MODEL_REVISION, blind=True))
        self._lock, self._cancelled, self._active = threading.RLock(), False, None
    @property
    def cancelled(self) -> bool:
        with self._lock: return self._cancelled
    def cancel(self) -> None:
        with self._lock: self._cancelled = True; active = self._active
        if active is not None: active.cancel()
    def unload(self) -> None:
        with self._lock: active = self._active
        if active is not None: active.unload()
    def run(self) -> Path | None:
        self.emit({"type": "ready", "job_id": self.job["job_id"], "model": QWEN_MODEL_ID, "total_items": self.job["total_items"]})
        outputs = []
        for kind, factory in (("qwen_generation", self.qwen_factory), ("gemma_blind_review", self.reviewer_factory)):
            if self.cancelled: return None
            self.emit({"type": "review_started", "review_kind": kind})
            worker = factory()
            with self._lock: self._active = worker
            try:
                rows = worker.run(
                    self.job,
                    on_started=lambda i, item_id: self.emit({"type": "item_started", "review_kind": kind, "item_index": i + 1, "item_id": item_id, "total_items": self.job["total_items"]}),
                    on_output=lambda i, item_id, output: self.emit({"type": "item_completed", "review_kind": kind, "item_index": i + 1, "item_id": item_id, "total_items": self.job["total_items"]}),
                )
            finally:
                worker.unload()
                with self._lock: self._active = None
            outputs.append([{"timeline_item_id": item["timeline_item_id"], "output": output} for item, output in zip(self.job["plan"]["items"], rows)])
        conflicts = []
        for generated, reviewed in zip(*outputs): conflicts.extend(compare_outputs(generated["timeline_item_id"], generated["output"], reviewed["output"]))
        result = validate_result({"schema_version": SCHEMA_VERSION, "job_kind": JOB_KIND, "job_id": self.job["job_id"], "status": "review_conflict" if conflicts else "review_passed", "provider": PROVIDER, "model_id": QWEN_MODEL_ID, "model_revision": QWEN_MODEL_REVISION, "reviewer_model_id": GEMMA_MODEL_ID, "reviewer_model_revision": GEMMA_MODEL_REVISION, "plan": self.job["plan"], "generator_outputs": outputs[0], "blind_review_outputs": outputs[1], "conflicts": conflicts})
        path = Path(self.job["result_directory"]) / RESULT_FILENAME
        _write(path, result)
        return path


__all__ = ["Phase18B2VisualJobError", "Phase18B2VisualJobRunner", "FixedPhase18B2Worker", "build_job", "validate_job", "validate_result"]
