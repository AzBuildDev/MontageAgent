#!/usr/bin/env python3
"""Long-running local reference/candidate vision jobs with NDJSON progress.

The App writes exactly one closed job object to stdin.  This process runs the
fixed cached Qwen generator, unloads it, runs the fixed cached Gemma blind
reviewer, unloads it, and reloads Qwen for frame-grounded semantic
adjudication. It then writes one non-canonical result beside the mechanical
analysis. Only the short Bridge import command may turn a conflict-free result
into the canonical reference frame review.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

try:
    from .candidate_geometry_job import CandidateGeometryJobError, CandidateGeometryJobRunner
    from .candidate_geometry_plan import JOB_KIND as CANDIDATE_GEOMETRY_JOB_KIND, CandidateGeometryPlanError
    from .candidate_vision_job import CandidateVisionJobError, CandidateVisionJobRunner
    from .candidate_vision_plan import JOB_KIND as CANDIDATE_JOB_KIND, CandidateVisionPlanError
    from .phase18b2_visual_job import Phase18B2VisualJobError, Phase18B2VisualJobRunner
    from .phase18b2_visual_plan import JOB_KIND as PHASE18B2_JOB_KIND, Phase18B2VisualPlanError
    from .local_qwen_vision_provider import (
        DEFAULT_MODEL_ID,
        DEFAULT_MODEL_REVISION,
        LocalQwenVisionProvider,
        VisionObservation,
        VisionTask,
        VisionTaskBatch,
        VisionTaskPlan,
        model_cache_ready,
        validate_frame_result_evidence,
    )
    from .native_video_backend import BackendResult, NativeVideoWorkerBackend
    from .reference_canvas_layout import detect_reference_canvas_layout
    from .reference_vision_plan import (
        ReferenceVisionPlanError,
        assemble_reference_vision_result,
        bind_reference_model_output,
        compare_reference_claims,
        reference_frame_id,
        reference_model_output_schema,
        reference_output_has_burned_text_evidence,
        validate_reference_model_output,
        validate_reference_vision_plan,
    )
except ImportError:  # pragma: no cover - direct script execution
    from candidate_geometry_job import CandidateGeometryJobError, CandidateGeometryJobRunner
    from candidate_geometry_plan import JOB_KIND as CANDIDATE_GEOMETRY_JOB_KIND, CandidateGeometryPlanError
    from candidate_vision_job import CandidateVisionJobError, CandidateVisionJobRunner
    from candidate_vision_plan import JOB_KIND as CANDIDATE_JOB_KIND, CandidateVisionPlanError
    from phase18b2_visual_job import Phase18B2VisualJobError, Phase18B2VisualJobRunner
    from phase18b2_visual_plan import JOB_KIND as PHASE18B2_JOB_KIND, Phase18B2VisualPlanError
    from local_qwen_vision_provider import (
        DEFAULT_MODEL_ID,
        DEFAULT_MODEL_REVISION,
        LocalQwenVisionProvider,
        VisionObservation,
        VisionTask,
        VisionTaskBatch,
        VisionTaskPlan,
        model_cache_ready,
        validate_frame_result_evidence,
    )
    from native_video_backend import BackendResult, NativeVideoWorkerBackend
    from reference_canvas_layout import detect_reference_canvas_layout
    from reference_vision_plan import (
        ReferenceVisionPlanError,
        assemble_reference_vision_result,
        bind_reference_model_output,
        compare_reference_claims,
        reference_frame_id,
        reference_model_output_schema,
        reference_output_has_burned_text_evidence,
        validate_reference_model_output,
        validate_reference_vision_plan,
    )


SCHEMA_VERSION = 1
RESULT_SCHEMA_VERSION = 5
JOB_KIND = "reference_frame_review"
PROVIDER = "local_qwen"
RESULT_FILENAME = "local_qwen_reference_result.json"
GEMMA_MODEL_ID = "mlx-community/gemma-4-12B-it-4bit"
GEMMA_MODEL_REVISION = "73bcf09092aa277861d5a191b989b666f7f32e8f"
ADJUDICATOR_MODEL_ID = DEFAULT_MODEL_ID
ADJUDICATOR_MODEL_REVISION = DEFAULT_MODEL_REVISION
ADJUDICATION_PROMPT_VERSION = "reference-semantic-adjudicator-v1"

JOB_KEYS = frozenset(
    (
        "schema_version",
        "job_kind",
        "job_id",
        "provider",
        "model_id",
        "model_revision",
        "input_kind",
        "mechanical_analysis_path",
        "mechanical_analysis_sha256",
        "reference_file_sha256",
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
        "adjudicator_model_id",
        "adjudicator_model_revision",
        "mechanical_analysis_path",
        "mechanical_analysis_sha256",
        "reference_file_sha256",
        "plan",
        "generator_outputs",
        "blind_review_outputs",
        "adjudicated_outputs",
        "conflicts",
        "advisories",
    )
)
OUTPUT_ROW_KEYS = frozenset(("shot_id", "output"))


class LocalVisionJobError(RuntimeError):
    pass


def local_vision_status() -> dict[str, Any]:
    """Return the fixed local generator/reviewer readiness without loading either model."""
    qwen = LocalQwenVisionProvider().status(probe_runtime=False).as_dict()
    reviewer_ready = model_cache_ready(GEMMA_MODEL_ID, GEMMA_MODEL_REVISION)
    return {
        "provider": PROVIDER,
        "runtime_probe": "not_run",
        "available": bool(qwen["available"]) and reviewer_ready,
        "local_only": True,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "cache_ready": bool(qwen["cache_ready"]),
        "mlx_vlm_version": qwen["mlx_vlm_version"],
        "reviewer_model_id": GEMMA_MODEL_ID,
        "reviewer_model_revision": GEMMA_MODEL_REVISION,
        "reviewer_cache_ready": reviewer_ready,
        "error": qwen["error"] if not qwen["available"] else (
            None if reviewer_ready else "fixed Gemma reviewer is not present in the local cache"
        ),
    }


def _error(message: str) -> None:
    raise LocalVisionJobError(message)


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LocalVisionJobError(f"{label} is not readable JSON") from exc
    if not isinstance(value, dict):
        _error(f"{label} must be a JSON object")
    return value


def validate_job(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != JOB_KEYS:
        _error("local vision job shape is not closed")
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
            _error(f"local vision job {key} is not supported")
    job_id = value.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        _error("local vision job_id is required")
    mechanical_value = value.get("mechanical_analysis_path")
    if not isinstance(mechanical_value, str) or not mechanical_value:
        _error("mechanical_analysis_path is required")
    mechanical_path = Path(mechanical_value)
    if not mechanical_path.is_absolute() or not mechanical_path.is_file():
        _error("mechanical_analysis_path must be an absolute existing file")
    mechanical = _load_json_object(mechanical_path, "mechanical analysis")
    try:
        plan = validate_reference_vision_plan(value.get("plan"), mechanical)
    except ReferenceVisionPlanError as exc:
        raise LocalVisionJobError(str(exc)) from exc
    expected = {
        "mechanical_analysis_sha256": plan["mechanical_analysis_sha256"],
        "reference_file_sha256": plan["reference_file_sha256"],
        "total_items": plan["total_shots"],
        "batch_count": plan["batch_count"],
    }
    for key, expected_value in expected.items():
        if value.get(key) != expected_value:
            _error(f"local vision job {key} does not match its plan")
    return dict(value)


def _tasks_from_job(job: dict[str, Any]) -> VisionTaskPlan:
    batches: list[VisionTaskBatch] = []
    for batch in job["plan"]["batches"]:
        tasks: list[VisionTask] = []
        for shot in batch["shots"]:
            frames = shot["frames"]
            frame_paths = tuple(frame["absolute_path"] for frame in frames)
            tasks.append(
                VisionTask(
                    item_id=shot["shot_id"],
                    input_kind="frames",
                    frame_paths=frame_paths,
                    frame_times=tuple(frame["time_seconds"] for frame in frames),
                    frame_sha256=tuple(frame["bytes_sha256"] for frame in frames),
                    frame_ids=tuple(reference_frame_id(shot["shot_id"], frame["index"]) for frame in frames),
                    canvas_layout_hint=detect_reference_canvas_layout(frame_paths),
                    role="reference_generator",
                    source_sha256=job["reference_file_sha256"],
                    segment_plan_sha256=job["mechanical_analysis_sha256"],
                )
            )
        batches.append(VisionTaskBatch(batch["batch_id"], tuple(tasks)))
    return VisionTaskPlan(
        purpose=JOB_KIND,
        input_kind="frames",
        batches=tuple(batches),
        model_revision=DEFAULT_MODEL_REVISION,
        plan_id=job["job_id"],
        run_binding={"mechanical_analysis_path": job["mechanical_analysis_path"]},
        reference_binding={
            "mechanical_analysis_sha256": job["mechanical_analysis_sha256"],
            "reference_file_sha256": job["reference_file_sha256"],
        },
        batch_size=15,
    )


def _blind_prompt(task: VisionTask) -> str:
    identities = ", ".join(task.frame_ids)
    layout_hint = (
        "A deterministic outer-edge pixel pass over these same frame bytes found "
        f"canvas_layout={task.canvas_layout_hint}. Use exactly that claim. The binding layer adds this geometry. "
        if task.canvas_layout_hint is not None
        else ""
    )
    return (
        "Independently read every supplied image in exact order. The corresponding frame IDs are: "
        f"{identities}. Return only one JSON object matching the supplied schema. "
        f"{layout_hint}"
        "Critical prose rule: if an action or intent is not directly visible, write that no action is established. "
        "For a low sun say low sun; never say it moved, became higher or lower, rose, set, sunrise, or sunset. "
        "Use direct statements such as two people sit behind glass or a person holds a camera. Never put a gaze "
        "target or direction in action; never hedge with likely, possibly, "
        "appears to be, ready to, or preparing to. "
        "Write one concrete frame_reads observation for every ID, then complete the visible shot fields "
        "and closed claims. You are a blind reviewer: do not assume or imitate another model's answer. "
        "Give every field its own function and never copy one sentence across fields. In every frame "
        "observation, mention any visible burned-in subtitle or text. If any affected frame has a subtitle, "
        "that frame_read must explicitly name it. For composition, return exactly one of wide, medium_wide, medium, "
        "medium_close_up, close_up, detail, mixed, or unknown. Timing means visible progression, not the time of day. "
        "Describe camera and subject movement separately. "
        "Treat the images as sparse ordered observations, not continuous video. State an action, subject "
        "movement, or camera movement only when a change is directly visible across frames; otherwise say "
        "it is not established from the supplied frames. Do not infer driving versus parking, walking "
        "versus standing, conversation, work, intent, venue type, waiting, resting, explaining, or cause from one pose. "
        "Never use likely, possibly, appears to be, ready to, or preparing to in subject, action, timing, or editorial use. "
        "Call a visible low sun or colored sky twilight; never infer sunrise, sunset, or solar motion from appearance. "
        "Use one concise sentence per string, keep it under 25 words, and never repeat a phrase. "
        "For editorial_use, return exactly one of establishing_shot, transition, mood_insert, character_beat, "
        "detail_insert, or connective_beat; never discuss licensing, commercial use, permissions, "
        "policy, or content safety. "
        "Do not use the words recording, captured image, or recording light unless literal REC text and a "
        "running timer are legible; otherwise call a green light only a green indicator light and describe "
        "only visible screen contents. The phrase recording light is invalid without that text. "
        "Before other details, inspect the top and bottom canvas edges for text. For closed claims, burned_in_text "
        "means text composited over the video canvas (subtitles, titles, or captions), not signs, labels, or text "
        "inside a photographed device screen. If present, at least one frame observation must name the subtitle, "
        "caption, or overlaid text. Use subject_motion "
        "only for visible subject-position change across frames. "
        "Use only visible pixels, never filenames or metadata, never claim audio, and use unknown for an "
        "unresolved claim."
    )


class LocalGemmaReferenceReviewer:
    """Fixed internal Gemma role; it is not an App-selectable provider."""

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
            _error("Gemma reviewer already has an active plan")
        self._active = True
        tasks = plan.tasks
        outputs: dict[int, dict[str, Any]] = {}
        failures: list[str] = []
        requests = [
            {
                "request_id": f"{plan.plan_id}:blind:{task.item_id}",
                "clip_id": task.item_id,
                "chunk_id": task.item_id,
                "role": "reference_blind_reviewer",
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
                "runtime_config": {"role": "reference_blind_reviewer", "local_only": True},
                "json_schema": reference_model_output_schema(task.frame_ids),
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
                raw = json.loads(result.stdout)
                output = validate_reference_model_output(raw, task.frame_ids, context=f"blind shot {task.item_id}")
                if (
                    task.canvas_layout_hint is not None
                    and output["claims"]["canvas_layout"] != task.canvas_layout_hint
                ):
                    raise ReferenceVisionPlanError(
                        f"blind shot {task.item_id} canvas_layout contradicts deterministic outer-edge pixels"
                    )
            except (json.JSONDecodeError, ReferenceVisionPlanError, LocalVisionJobError, ValueError, TypeError) as exc:
                failures.append(f"{task.item_id}: {exc}")
                return
            outputs[index] = output
            if on_output is not None:
                on_output(index, task, output)

        try:
            results = self._worker.run_pass(
                requests,
                on_item_started=started,
                on_result=completed,
            )
            if self.cancelled:
                _error("Gemma blind review was cancelled")
            if len(results) != len(tasks) or len(outputs) != len(tasks) or failures:
                _error("; ".join(failures) if failures else "Gemma blind review coverage is incomplete")
            return [outputs[index] for index in range(len(tasks))]
        finally:
            self._active = False


def _adjudication_prompt(
    task: VisionTask,
    generator_output: Mapping[str, Any],
    reviewer_output: Mapping[str, Any],
    detail_frame_ids: tuple[str, ...] = (),
) -> str:
    identities = ", ".join(task.frame_ids)
    detail_note = (
        " After the ordered originals, four additional images are magnified top-left, top-right, bottom-left, "
        "and bottom-right quadrants of the middle frame. Their evidence IDs are: "
        + ", ".join(detail_frame_ids)
        + ". Use them only to inspect small subjects; do not create extra frame_reads for detail images."
        if detail_frame_ids
        else ""
    )
    return (
        "Act as the final evidence-grounded semantic adjudicator. Read every supplied image yourself in exact "
        f"order; the frame IDs are: {identities}. Return only one JSON object matching the supplied schema. "
        "The two prior independent reads below are evidence leads, not votes: either or both may be wrong, "
        "contradict each other, or omit the decisive object. Before answering, inspect the foreground, middle "
        "ground, and background of every frame. Also scan all four edges and corners for small or distant people, "
        "vehicles, and lights; do not omit a subject because it occupies few pixels. Each frame_read must mention every editorially important visible "
        "person, vehicle or train, building, landscape feature, weather condition, and composited subtitle. "
        "Correct omissions and contradictions from the pixels; do not merely merge or copy prior prose. "
        "The subject field must be a complete sentence of at least six words and name every editorially important "
        "foreground and background subject found in the frame_reads; never return a one-word category label. "
        "Do not call a person seated, sitting, standing, or stood; use neutral wording such as 'a person is visible' "
        "and describe only directly visible hand, object, or position changes. Never infer intent, venue purpose, "
        "device state, audio, sunrise versus sunset, solar movement, or an unseen action. Use no gaze target. "
        "Treat sparse ordered frames as observations rather than continuous video. For an unresolved fact, say it "
        "is not established. Burned-in text means subtitles, titles, or captions composited over the outer canvas, "
        "not signs or device UI. Use exactly one closed composition and editorial_use value from the schema. "
        f"The deterministic outer-edge pixel result is canvas_layout={task.canvas_layout_hint}; use exactly it. "
        "Keep each string concise and evidence-specific."
        + detail_note
        + "\n"
        "Prior Qwen generator JSON: "
        + json.dumps(dict(generator_output), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\nPrior Gemma blind-review JSON: "
        + json.dumps(dict(reviewer_output), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


_DETAIL_LABELS_AND_BOXES = (
    ("top-left", (0.0, 0.0, 0.5, 0.5)),
    ("top-right", (0.5, 0.0, 1.0, 0.5)),
    ("bottom-left", (0.0, 0.5, 0.5, 1.0)),
    ("bottom-right", (0.5, 0.5, 1.0, 1.0)),
)


def _adjudication_evidence_task(task: VisionTask, task_index: int) -> VisionTask:
    """Add four magnified middle-frame quadrants without changing source evidence."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise LocalVisionJobError("Qwen semantic adjudication detail extraction requires Pillow") from exc

    middle_index = len(task.frame_paths) // 2
    source = Path(task.frame_paths[middle_index])
    output_dir = source.parent.parent / ".adjudication-details"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(source) as opened:
            image = opened.convert("RGB")
    except (OSError, ValueError) as exc:
        raise LocalVisionJobError(f"{task.item_id} adjudication detail source is unreadable") from exc
    width, height = image.size
    if width < 64 or height < 64:
        _error(f"{task.item_id} adjudication detail source is too small")

    detail_paths: list[str] = []
    detail_times: list[float] = []
    detail_sha256: list[str] = []
    detail_ids: list[str] = []
    middle_time = task.frame_times[middle_index]
    middle_id = task.frame_ids[middle_index]
    for label, ratios in _DETAIL_LABELS_AND_BOXES:
        left, top, right, bottom = ratios
        box = (
            round(width * left),
            round(height * top),
            round(width * right),
            round(height * bottom),
        )
        detail = image.crop(box).resize((width, height), Image.Resampling.LANCZOS)
        target = output_dir / f"shot-{task_index + 1:04d}-{label}.png"
        temporary = output_dir / f".{target.name}.{os.getpid()}.tmp"
        try:
            detail.save(temporary, format="PNG")
            os.replace(temporary, target)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        detail_paths.append(str(target.resolve()))
        detail_times.append(middle_time)
        detail_sha256.append(hashlib.sha256(target.read_bytes()).hexdigest())
        detail_ids.append(f"{middle_id}:detail-{label}")
    return replace(
        task,
        frame_paths=tuple(task.frame_paths) + tuple(detail_paths),
        frame_times=tuple(task.frame_times) + tuple(detail_times),
        frame_sha256=tuple(task.frame_sha256) + tuple(detail_sha256),
        frame_ids=tuple(task.frame_ids) + tuple(detail_ids),
    )


class LocalQwenReferenceAdjudicator:
    """Final Qwen pass that rereads pixels and resolves free-semantic omissions."""

    def __init__(
        self,
        worker: NativeVideoWorkerBackend | None = None,
        *,
        detail_task_builder: Callable[[VisionTask, int], VisionTask] = _adjudication_evidence_task,
    ) -> None:
        self._worker = worker or NativeVideoWorkerBackend(offline=True)
        self._detail_task_builder = detail_task_builder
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
        generator_outputs: list[dict[str, Any]],
        reviewer_outputs: list[dict[str, Any]],
        on_item_started: Callable[[int, VisionTask], None] | None = None,
        on_output: Callable[[int, VisionTask, dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        if self._active:
            _error("Qwen semantic adjudicator already has an active plan")
        tasks = plan.tasks
        if len(generator_outputs) != len(tasks) or len(reviewer_outputs) != len(tasks):
            _error("semantic adjudication requires both prior outputs for every shot")
        self._active = True
        outputs: dict[int, dict[str, Any]] = {}
        failures: list[str] = []
        evidence_tasks = [self._detail_task_builder(task, index) for index, task in enumerate(tasks)]
        requests = [
            {
                "request_id": f"{plan.plan_id}:adjudicate:{task.item_id}",
                "clip_id": task.item_id,
                "chunk_id": task.item_id,
                "role": "reference_semantic_adjudicator",
                "source_sha256": task.source_sha256,
                "segment_plan_sha256": task.segment_plan_sha256,
                "model_id": ADJUDICATOR_MODEL_ID,
                "revision": ADJUDICATOR_MODEL_REVISION,
                "model_revision": ADJUDICATOR_MODEL_REVISION,
                "input_kind": "frames",
                "max_edge": 1920,
                "prompt": _adjudication_prompt(
                    task,
                    generator_outputs[index],
                    reviewer_outputs[index],
                    tuple(evidence_tasks[index].frame_ids[len(task.frame_ids) :]),
                ),
                "max_tokens": 4096,
                "temperature": 0.0,
                "thinking_mode": "disabled",
                "runtime_config": {
                    "role": "reference_semantic_adjudicator",
                    "local_only": True,
                    "prompt_version": ADJUDICATION_PROMPT_VERSION,
                },
                "json_schema": reference_model_output_schema(task.frame_ids),
                "frame_paths": list(evidence_tasks[index].frame_paths),
                "frame_times": list(evidence_tasks[index].frame_times),
                "frame_sha256": list(evidence_tasks[index].frame_sha256),
                "frame_ids": list(evidence_tasks[index].frame_ids),
            }
            for index, task in enumerate(tasks)
        ]

        def started(index: int) -> None:
            if on_item_started is not None:
                on_item_started(index, tasks[index])

        def completed(index: int, result: BackendResult) -> None:
            task = tasks[index]
            if result.returncode:
                failures.append(f"{task.item_id}: Qwen adjudicator worker failed")
                return
            try:
                if result.input_kind != "frames":
                    _error("Qwen adjudicator returned the wrong input kind")
                validate_frame_result_evidence(evidence_tasks[index], result)
                raw = json.loads(result.stdout)
                output = validate_reference_model_output(raw, task.frame_ids, context=f"adjudicated shot {task.item_id}")
                if task.canvas_layout_hint is None or output["claims"]["canvas_layout"] != task.canvas_layout_hint:
                    raise ReferenceVisionPlanError(
                        f"adjudicated shot {task.item_id} canvas_layout contradicts deterministic outer-edge pixels"
                    )
            except (json.JSONDecodeError, ReferenceVisionPlanError, LocalVisionJobError, ValueError, TypeError) as exc:
                failures.append(f"{task.item_id}: {exc}")
                return
            outputs[index] = output
            if on_output is not None:
                on_output(index, task, output)

        try:
            results = self._worker.run_pass(requests, on_item_started=started, on_result=completed)
            if self.cancelled:
                _error("Qwen semantic adjudication was cancelled")
            if len(results) != len(tasks) or len(outputs) != len(tasks) or failures:
                _error("; ".join(failures) if failures else "Qwen semantic adjudication coverage is incomplete")
            return [outputs[index] for index in range(len(tasks))]
        finally:
            self._active = False


def _output_rows(value: Any, plan: dict[str, Any], label: str) -> list[dict[str, Any]]:
    expected_shots = [shot for batch in plan["batches"] for shot in batch["shots"]]
    if not isinstance(value, list) or len(value) != len(expected_shots):
        _error(f"{label} must cover every shot exactly once")
    rows: list[dict[str, Any]] = []
    for row, shot in zip(value, expected_shots):
        if not isinstance(row, dict) or set(row) != OUTPUT_ROW_KEYS or row.get("shot_id") != shot["shot_id"]:
            _error(f"{label} shot order or shape is invalid")
        frame_ids = [reference_frame_id(shot["shot_id"], frame["index"]) for frame in shot["frames"]]
        try:
            output = validate_reference_model_output(row.get("output"), frame_ids, context=f"{label} {shot['shot_id']}")
        except ReferenceVisionPlanError as exc:
            raise LocalVisionJobError(str(exc)) from exc
        rows.append({"shot_id": shot["shot_id"], "output": output})
    return rows


def _paired_observation(
    plan: dict[str, Any],
    generated: dict[str, Any],
    reviewed: dict[str, Any],
    adjudicated: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    shot_id = generated["shot_id"]
    if reviewed["shot_id"] != shot_id or adjudicated["shot_id"] != shot_id:
        _error("reference semantic outputs are not aligned by shot")
    _, generator_claims = bind_reference_model_output(
        plan,
        shot_id,
        generated["output"],
    )
    observation, adjudicator_claims = bind_reference_model_output(
        plan,
        shot_id,
        adjudicated["output"],
    )
    reviewer_output = reviewed["output"]
    reviewer_claims = dict(reviewer_output["claims"])
    if adjudicator_claims["canvas_layout"] not in {
        generator_claims["canvas_layout"],
        reviewer_claims["canvas_layout"],
    }:
        _error(f"{shot_id} adjudicated canvas layout is inconsistent with the independent pixel-bound reads")
    if "present" in {generator_claims["burned_in_text"], reviewer_claims["burned_in_text"]}:
        if not (
            reference_output_has_burned_text_evidence(generated["output"])
            or reference_output_has_burned_text_evidence(reviewer_output)
            or reference_output_has_burned_text_evidence(adjudicated["output"])
        ):
            if generator_claims["burned_in_text"] == "present":
                generator_claims["burned_in_text"] = "unknown"
                generated["output"]["claims"]["burned_in_text"] = "unknown"
            if reviewer_claims["burned_in_text"] == "present":
                reviewer_claims["burned_in_text"] = "unknown"
                reviewer_output["claims"]["burned_in_text"] = "unknown"
    for final, primary, independent in zip(
        observation["frame_reads"],
        generated["output"]["frame_reads"],
        reviewer_output["frame_reads"],
    ):
        final["observation"] = (
            f"Final adjudicated read: {final['observation']} "
            f"Primary visual read: {primary['observation']} "
            f"Independent blind read: {independent['observation']}"
        )
    return observation, generator_claims, reviewer_claims


def validate_result(
    value: Any,
    mechanical_analysis_path: str | Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate a completed non-canonical result and rebuild its assembly."""
    if not isinstance(value, dict) or set(value) != RESULT_KEYS:
        _error("local vision result shape is not closed")
    mechanical_path = Path(mechanical_analysis_path).resolve()
    mechanical = _load_json_object(mechanical_path, "mechanical analysis")
    fixed = {
        "schema_version": RESULT_SCHEMA_VERSION,
        "job_kind": JOB_KIND,
        "provider": PROVIDER,
        "model_id": DEFAULT_MODEL_ID,
        "model_revision": DEFAULT_MODEL_REVISION,
        "reviewer_model_id": GEMMA_MODEL_ID,
        "reviewer_model_revision": GEMMA_MODEL_REVISION,
        "adjudicator_model_id": ADJUDICATOR_MODEL_ID,
        "adjudicator_model_revision": ADJUDICATOR_MODEL_REVISION,
        "mechanical_analysis_path": str(mechanical_path),
    }
    for key, expected in fixed.items():
        if value.get(key) != expected:
            _error(f"local vision result {key} is invalid")
    if value.get("status") not in {"review_passed", "review_conflict"}:
        _error("local vision result status is invalid")
    try:
        plan = validate_reference_vision_plan(value.get("plan"), mechanical)
    except ReferenceVisionPlanError as exc:
        raise LocalVisionJobError(str(exc)) from exc
    if value.get("mechanical_analysis_sha256") != plan["mechanical_analysis_sha256"]:
        _error("local vision result mechanical binding is stale")
    if value.get("reference_file_sha256") != plan["reference_file_sha256"]:
        _error("local vision result source binding is stale")

    generator_rows = _output_rows(value.get("generator_outputs"), plan, "generator outputs")
    reviewer_rows = _output_rows(value.get("blind_review_outputs"), plan, "blind review outputs")
    adjudicated_rows = _output_rows(value.get("adjudicated_outputs"), plan, "adjudicated outputs")
    observations: list[dict[str, Any]] = []
    expected_disagreements: list[dict[str, str]] = []
    for generated, reviewed, adjudicated in zip(generator_rows, reviewer_rows, adjudicated_rows):
        observation, generator_claims, reviewer_claims = _paired_observation(
            plan, generated, reviewed, adjudicated
        )
        observations.append(observation)
        expected_disagreements.extend(
            compare_reference_claims(generated["shot_id"], generator_claims, reviewer_claims)
        )
    expected_conflicts = [row for row in expected_disagreements if row["kind"] == "hard"]
    expected_advisories = [row for row in expected_disagreements if row["kind"] == "advisory"]
    if value.get("conflicts") != expected_conflicts:
        _error("local vision result conflict list is inconsistent")
    if value.get("advisories") != expected_advisories:
        _error("local vision result advisory list is inconsistent")
    expected_status = "review_conflict" if expected_conflicts else "review_passed"
    if value.get("status") != expected_status:
        _error("local vision result status does not match blind review")
    try:
        assembly = assemble_reference_vision_result(mechanical, observations, plan=plan)
    except ReferenceVisionPlanError as exc:
        raise LocalVisionJobError(str(exc)) from exc
    normalized = dict(value)
    normalized["generator_outputs"] = generator_rows
    normalized["blind_review_outputs"] = reviewer_rows
    normalized["adjudicated_outputs"] = adjudicated_rows
    normalized["conflicts"] = expected_conflicts
    normalized["advisories"] = expected_advisories
    return normalized, assembly


def load_result(
    result_path: str | Path,
    mechanical_analysis_path: str | Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    path = Path(result_path)
    if not path.is_absolute() or path.name != RESULT_FILENAME:
        _error(f"result_path must name the fixed {RESULT_FILENAME}")
    return validate_result(_load_json_object(path, "local vision result"), mechanical_analysis_path)


def _write_result(path: Path, value: Mapping[str, Any]) -> None:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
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


class ReferenceVisionJobRunner:
    def __init__(
        self,
        job: dict[str, Any],
        *,
        emit: Callable[[dict[str, Any]], None],
        qwen_factory: Callable[[], LocalQwenVisionProvider] = LocalQwenVisionProvider,
        reviewer_factory: Callable[[], LocalGemmaReferenceReviewer] = LocalGemmaReferenceReviewer,
        adjudicator_factory: Callable[[], LocalQwenReferenceAdjudicator] = LocalQwenReferenceAdjudicator,
        require_canvas_layout_hints: bool = False,
    ) -> None:
        self.job = validate_job(job)
        self.emit = emit
        self.qwen_factory = qwen_factory
        self.reviewer_factory = reviewer_factory
        self.adjudicator_factory = adjudicator_factory
        self.require_canvas_layout_hints = bool(require_canvas_layout_hints)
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

    def _batch_metadata(self, plan: VisionTaskPlan) -> dict[int, tuple[int, int, bool]]:
        metadata: dict[int, tuple[int, int, bool]] = {}
        offset = 0
        for batch_index, batch in enumerate(plan.batches, 1):
            for item_offset, _ in enumerate(batch.tasks):
                metadata[offset + item_offset] = (batch_index, len(batch.tasks), item_offset == 0)
            offset += len(batch.tasks)
        return metadata

    def _stage_callbacks(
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
                self.emit(
                    {
                        "type": "batch_started",
                        "batch_index": batch_index,
                        "batch_count": len(plan.batches),
                        "item_count": item_count,
                    }
                )

        def completed(index: int, task: VisionTask, output: Any) -> None:
            on_complete(index, task, output)
            self.emit(
                {
                    "type": "item_completed",
                    "item_index": index + 1,
                    "item_id": task.item_id,
                    "completed_items": index + 1,
                    "total_items": total,
                }
            )

        return started, completed

    def run(self) -> Path | None:
        plan = _tasks_from_job(self.job)
        if self.require_canvas_layout_hints:
            missing = [task.item_id for task in plan.tasks if task.canvas_layout_hint is None]
            if missing:
                _error("outer-canvas pixel preflight is unavailable for: " + ", ".join(missing))
        total = len(plan.tasks)
        self.emit(
            {
                "type": "ready",
                "job_id": self.job["job_id"],
                "model": DEFAULT_MODEL_ID,
                "batch_count": len(plan.batches),
                "total_items": total,
            }
        )
        if self.cancelled:
            return None

        generator_outputs: dict[int, dict[str, Any]] = {}
        self.emit({"type": "review_started", "review_kind": "qwen_generation"})
        qwen = self.qwen_factory()
        self._set_active(qwen)
        qwen_started, qwen_completed = self._stage_callbacks(
            plan,
            on_complete=lambda index, task, observation: generator_outputs.__setitem__(index, dict(observation.report)),
        )
        try:
            receipt = qwen.run_plan(
                plan,
                on_item_started=qwen_started,
                on_observation=lambda index, observation: qwen_completed(index, plan.tasks[index], observation),
            )
        finally:
            qwen.unload()
            self._set_active(None)
        if self.cancelled or receipt.status == "cancelled":
            return None
        if receipt.status != "completed" or len(generator_outputs) != total:
            _error(receipt.error or "Qwen reference observation coverage is incomplete")

        self.emit({"type": "review_started", "review_kind": "gemma_blind_review"})
        reviewer_outputs: dict[int, dict[str, Any]] = {}
        reviewer = self.reviewer_factory()
        self._set_active(reviewer)
        reviewer_started, reviewer_completed = self._stage_callbacks(
            plan,
            on_complete=lambda index, task, output: reviewer_outputs.__setitem__(index, dict(output)),
        )
        try:
            reviewer.run_plan(
                plan,
                on_item_started=reviewer_started,
                on_output=lambda index, task, output: reviewer_completed(index, task, output),
            )
        finally:
            reviewer.unload()
            self._set_active(None)
        if self.cancelled:
            return None

        ordered_generator_outputs = [generator_outputs[index] for index in range(total)]
        ordered_reviewer_outputs = [reviewer_outputs[index] for index in range(total)]
        self.emit({"type": "review_started", "review_kind": "qwen_semantic_adjudication"})
        adjudicated_outputs: dict[int, dict[str, Any]] = {}
        adjudicator = self.adjudicator_factory()
        self._set_active(adjudicator)
        adjudicator_started, adjudicator_completed = self._stage_callbacks(
            plan,
            on_complete=lambda index, task, output: adjudicated_outputs.__setitem__(index, dict(output)),
        )
        try:
            adjudicator.run_plan(
                plan,
                generator_outputs=ordered_generator_outputs,
                reviewer_outputs=ordered_reviewer_outputs,
                on_item_started=adjudicator_started,
                on_output=lambda index, task, output: adjudicator_completed(index, task, output),
            )
        finally:
            adjudicator.unload()
            self._set_active(None)
        if self.cancelled:
            return None
        if len(adjudicated_outputs) != total:
            _error("Qwen semantic adjudication coverage is incomplete")

        generator_rows = [
            {"shot_id": task.item_id, "output": generator_outputs[index]}
            for index, task in enumerate(plan.tasks)
        ]
        reviewer_rows = [
            {"shot_id": task.item_id, "output": reviewer_outputs[index]}
            for index, task in enumerate(plan.tasks)
        ]
        adjudicated_rows = [
            {"shot_id": task.item_id, "output": adjudicated_outputs[index]}
            for index, task in enumerate(plan.tasks)
        ]
        disagreements: list[dict[str, str]] = []
        observations: list[dict[str, Any]] = []
        for generated, reviewed, adjudicated in zip(generator_rows, reviewer_rows, adjudicated_rows):
            observation, generator_claims, reviewer_claims = _paired_observation(
                self.job["plan"], generated, reviewed, adjudicated
            )
            observations.append(observation)
            disagreements.extend(
                compare_reference_claims(
                    generated["shot_id"],
                    generator_claims,
                    reviewer_claims,
                )
            )
        conflicts = [row for row in disagreements if row["kind"] == "hard"]
        advisories = [row for row in disagreements if row["kind"] == "advisory"]
        assemble_reference_vision_result(
            self.job["mechanical_analysis_path"],
            observations,
            plan=self.job["plan"],
        )
        result = {
            "schema_version": RESULT_SCHEMA_VERSION,
            "job_kind": JOB_KIND,
            "job_id": self.job["job_id"],
            "status": "review_conflict" if conflicts else "review_passed",
            "provider": PROVIDER,
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "adjudicator_model_id": ADJUDICATOR_MODEL_ID,
            "adjudicator_model_revision": ADJUDICATOR_MODEL_REVISION,
            "mechanical_analysis_path": str(Path(self.job["mechanical_analysis_path"]).resolve()),
            "mechanical_analysis_sha256": self.job["mechanical_analysis_sha256"],
            "reference_file_sha256": self.job["reference_file_sha256"],
            "plan": self.job["plan"],
            "generator_outputs": generator_rows,
            "blind_review_outputs": reviewer_rows,
            "adjudicated_outputs": adjudicated_rows,
            "conflicts": conflicts,
            "advisories": advisories,
        }
        normalized, _ = validate_result(result, self.job["mechanical_analysis_path"])
        result_path = Path(self.job["mechanical_analysis_path"]).resolve().parent / RESULT_FILENAME
        _write_result(result_path, normalized)
        return result_path


_ACTIVE_RUNNER: Any | None = None
_EARLY_CANCEL = False


def _emit_stdout(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _handle_termination(signum: int, frame: Any) -> None:
    del signum, frame
    global _EARLY_CANCEL
    _EARLY_CANCEL = True
    if _ACTIVE_RUNNER is not None:
        _ACTIVE_RUNNER.cancel()


def main() -> int:
    global _ACTIVE_RUNNER
    signal.signal(signal.SIGTERM, _handle_termination)
    signal.signal(signal.SIGINT, _handle_termination)
    try:
        raw = sys.stdin.read()
        job = json.loads(raw)
        if isinstance(job, dict) and job.get("job_kind") == JOB_KIND:
            runner = ReferenceVisionJobRunner(job, emit=_emit_stdout, require_canvas_layout_hints=True)
        elif isinstance(job, dict) and job.get("job_kind") == CANDIDATE_JOB_KIND:
            runner = CandidateVisionJobRunner(job, emit=_emit_stdout)
        elif isinstance(job, dict) and job.get("job_kind") == CANDIDATE_GEOMETRY_JOB_KIND:
            runner = CandidateGeometryJobRunner(job, emit=_emit_stdout)
        elif isinstance(job, dict) and job.get("job_kind") == PHASE18B2_JOB_KIND:
            runner = Phase18B2VisualJobRunner(job, emit=_emit_stdout)
        else:
            raise LocalVisionJobError("local vision job_kind is not supported")
        _ACTIVE_RUNNER = runner
        if _EARLY_CANCEL:
            runner.cancel()
        result_path = runner.run()
        if runner.cancelled or result_path is None:
            _emit_stdout({"type": "cancelled"})
            return 0
        _emit_stdout(
            {
                "type": "completed",
                "completed_items": runner.job["total_items"],
                "total_items": runner.job["total_items"],
                "result_path": str(result_path),
            }
        )
        return 0
    except BrokenPipeError:
        if _ACTIVE_RUNNER is not None:
            _ACTIVE_RUNNER.cancel()
        return 1
    except (
        json.JSONDecodeError,
        LocalVisionJobError,
        ReferenceVisionPlanError,
        CandidateVisionJobError,
        CandidateVisionPlanError,
        CandidateGeometryJobError,
        CandidateGeometryPlanError,
        Phase18B2VisualJobError,
        Phase18B2VisualPlanError,
        OSError,
        ValueError,
        TypeError,
    ) as exc:
        if _ACTIVE_RUNNER is not None and _ACTIVE_RUNNER.cancelled:
            try:
                _emit_stdout({"type": "cancelled"})
            except BrokenPipeError:
                pass
            return 0
        try:
            _emit_stdout(
                {
                    "type": "failed",
                    "code": "local_vision_job_failed",
                    "message": str(exc)[:4096] or "local vision job failed",
                }
            )
        except BrokenPipeError:
            pass
        return 1
    finally:
        if _ACTIVE_RUNNER is not None:
            _ACTIVE_RUNNER.unload()
        _ACTIVE_RUNNER = None


if __name__ == "__main__":
    raise SystemExit(main())
