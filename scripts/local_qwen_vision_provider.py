"""Typed local Qwen vision provider for the resident MLX-VLM worker.

This module is deliberately a small execution boundary.  It owns the fixed
local model choice, closed task/input types, v7 response parsing, and the
identity checks that bind returned frame evidence to the supplied ordered
paths.  Long-running application orchestration can call ``run_plan`` from its
own job thread/process and use ``cancel``/``unload`` to manage the worker
process lifecycle.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import json
import math
import os
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Literal, Protocol

try:
    from .candidate_geometry_plan import (
        CandidateGeometryPlanError,
        candidate_geometry_output_schema,
        validate_candidate_geometry_output,
    )
    from .candidate_vision_plan import (
        CandidateVisionPlanError,
        candidate_model_output_schema,
        validate_candidate_model_output,
    )
    from .native_video_backend import BackendResult, NativeVideoWorkerBackend
    from .native_video_contract import (
        REPORT_JSON_SCHEMA,
        ContractError,
        parse_response,
        validate_report,
    )
    from .reference_vision_plan import (
        ReferenceVisionPlanError,
        reference_model_output_schema,
        validate_reference_model_output,
    )
except ImportError:  # pragma: no cover - direct script/module execution
    from candidate_geometry_plan import (
        CandidateGeometryPlanError,
        candidate_geometry_output_schema,
        validate_candidate_geometry_output,
    )
    from candidate_vision_plan import (
        CandidateVisionPlanError,
        candidate_model_output_schema,
        validate_candidate_model_output,
    )
    from native_video_backend import BackendResult, NativeVideoWorkerBackend
    from native_video_contract import REPORT_JSON_SCHEMA, ContractError, parse_response, validate_report
    from reference_vision_plan import (
        ReferenceVisionPlanError,
        reference_model_output_schema,
        validate_reference_model_output,
    )


DEFAULT_MODEL_ID = "mlx-community/Qwen3.5-9B-MLX-4bit"
DEFAULT_MODEL_REVISION = "938d8919941c6e7efd3c7150eff7fe9d12afa631"
PROVIDER_NAME = "local-qwen-mlx"
PROVIDER_VERSION = "build-38a"
VISION_PROMPT_VERSION = "native-v7-observation-v4"
MODEL_INPUT_MAX_EDGE = 1920
DEFAULT_MAX_TOKENS = 4096
DEFAULT_TEMPERATURE = 0.0
DEFAULT_THINKING_MODE = "disabled"

InputKind = Literal["native_video", "frames"]
JobStatus = Literal["completed", "failed", "cancelled"]
REFERENCE_PURPOSE = "reference_frame_review"
CANDIDATE_PURPOSE = "candidate_frame_review"
GEOMETRY_PURPOSE = "candidate_geometry_review"
WorkerStartCallback = Callable[[int], None]
WorkerResultCallback = Callable[[int, BackendResult], None]
ObservationCallback = Callable[[int, "VisionObservation"], None]


class VisionWorker(Protocol):
    """The only execution seam accepted by ``LocalQwenVisionProvider``."""

    def run_pass(
        self,
        requests: list[dict[str, object]],
        *,
        on_item_started: WorkerStartCallback | None = None,
        on_result: WorkerResultCallback | None = None,
    ) -> list[BackendResult]:
        ...


def _path_text(value: str | Path, label: str) -> str:
    if isinstance(value, Path):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"{label} must be a local path string")
    if not text:
        raise ValueError(f"{label} must not be empty")
    path = Path(text)
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute")
    return text


def _finite(value: Any, label: str, *, non_negative: bool = False, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{label} must be finite")
    number = float(value)
    if non_negative and number < 0:
        raise ValueError(f"{label} must be non-negative")
    if positive and number <= 0:
        raise ValueError(f"{label} must be positive")
    return number


def _binding(value: Mapping[str, str] | None, label: str) -> Mapping[str, str]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a string mapping")
    normalized: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or not isinstance(item, str) or not item:
            raise ValueError(f"{label} keys and values must be non-empty strings")
        normalized[key] = item
    return MappingProxyType(normalized)


@dataclass(frozen=True)
class VisionTask:
    """One exact media observation request in a plan batch."""

    item_id: str
    input_kind: InputKind
    video_path: str | Path | None = None
    frame_paths: tuple[str | Path, ...] = ()
    frame_times: tuple[float, ...] = ()
    frame_sha256: tuple[str, ...] = ()
    frame_ids: tuple[str, ...] = ()
    canvas_layout_hint: str | None = None
    start_seconds: float | None = None
    end_seconds: float | None = None
    fps: float | None = None
    sample_times: tuple[float, ...] = ()
    clip_id: str | None = None
    chunk_id: str | None = None
    role: str | None = None
    request_id: str | None = None
    source_sha256: str | None = None
    segment_plan_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id:
            raise ValueError("item_id must be a non-empty string")
        if self.input_kind not in {"native_video", "frames"}:
            raise ValueError(f"unsupported input_kind: {self.input_kind}")
        if self.input_kind == "frames":
            if self.video_path is not None:
                raise ValueError("frames task cannot include video_path")
            paths = tuple(_path_text(value, "frame_paths item") for value in self.frame_paths)
            if not paths:
                raise ValueError("frames task requires at least one frame path")
            times = tuple(_finite(value, "frame_times item", non_negative=True) for value in self.frame_times)
            if times and len(times) != len(paths):
                raise ValueError("frame_times must have one value for every frame")
            frame_sha256 = tuple(self.frame_sha256)
            if frame_sha256 and len(frame_sha256) != len(paths):
                raise ValueError("frame_sha256 must have one value for every frame")
            if any(not isinstance(value, str) or not value for value in frame_sha256):
                raise ValueError("frame_sha256 values must be non-empty strings")
            frame_ids = tuple(self.frame_ids)
            if frame_ids and len(frame_ids) != len(paths):
                raise ValueError("frame_ids must have one value for every frame")
            if any(not isinstance(value, str) or not value for value in frame_ids):
                raise ValueError("frame_ids values must be non-empty strings")
            if self.canvas_layout_hint not in {None, "full_frame", "portrait_insert", "other_matted"}:
                raise ValueError("canvas_layout_hint is invalid")
            object.__setattr__(self, "frame_paths", paths)
            object.__setattr__(self, "frame_times", times)
            object.__setattr__(self, "frame_sha256", frame_sha256)
            object.__setattr__(self, "frame_ids", frame_ids)
            return

        if self.frame_paths or self.frame_times or self.frame_sha256 or self.frame_ids or self.canvas_layout_hint is not None:
            raise ValueError("native_video task cannot include frame paths")
        if self.video_path is None:
            raise ValueError("native_video task requires video_path")
        object.__setattr__(self, "video_path", _path_text(self.video_path, "video_path"))
        if self.start_seconds is None or self.end_seconds is None or self.fps is None:
            raise ValueError("native_video task requires start_seconds, end_seconds, and fps")
        start = _finite(self.start_seconds, "start_seconds", non_negative=True)
        end = _finite(self.end_seconds, "end_seconds", non_negative=True)
        rate = _finite(self.fps, "fps", positive=True)
        if end <= start:
            raise ValueError("end_seconds must be greater than start_seconds")
        samples = tuple(_finite(value, "sample_times item", non_negative=True) for value in self.sample_times)
        if any(current <= previous for previous, current in zip(samples, samples[1:])):
            raise ValueError("sample_times must be strictly increasing")
        object.__setattr__(self, "start_seconds", start)
        object.__setattr__(self, "end_seconds", end)
        object.__setattr__(self, "fps", rate)
        object.__setattr__(self, "sample_times", samples)

    def as_dict(self) -> dict[str, object]:
        value: dict[str, object] = {
            "item_id": self.item_id,
            "input_kind": self.input_kind,
            "clip_id": self.clip_id,
            "chunk_id": self.chunk_id,
            "role": self.role,
            "request_id": self.request_id,
            "source_sha256": self.source_sha256,
            "segment_plan_sha256": self.segment_plan_sha256,
        }
        if self.input_kind == "native_video":
            value.update(
                {
                    "video_path": self.video_path,
                    "start_seconds": self.start_seconds,
                    "end_seconds": self.end_seconds,
                    "fps": self.fps,
                    "sample_times": list(self.sample_times),
                }
            )
        else:
            value.update(
                {
                    "frame_paths": list(self.frame_paths),
                    "frame_times": list(self.frame_times),
                    "frame_sha256": list(self.frame_sha256),
                    "frame_ids": list(self.frame_ids),
                }
            )
            if self.canvas_layout_hint is not None:
                value["canvas_layout_hint"] = self.canvas_layout_hint
        return value


@dataclass(frozen=True)
class VisionTaskBatch:
    batch_id: str
    tasks: tuple[VisionTask, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.batch_id, str) or not self.batch_id:
            raise ValueError("batch_id must be a non-empty string")
        normalized = tuple(self.tasks)
        if not normalized or any(not isinstance(task, VisionTask) for task in normalized):
            raise ValueError("a task batch must contain VisionTask values")
        object.__setattr__(self, "tasks", normalized)

    def as_dict(self) -> dict[str, object]:
        return {"batch_id": self.batch_id, "tasks": [task.as_dict() for task in self.tasks]}


@dataclass(frozen=True)
class VisionTaskPlan:
    """Closed, deterministic plan consumed by the local Qwen provider.

    ``batches`` is the primary form.  The direct media fields are a small
    convenience for a one-item plan and make the type easy to use from a
    future App job adapter without introducing an untyped request dictionary.
    """

    purpose: str
    input_kind: InputKind | Literal["mixed"] | None = None
    batches: tuple[VisionTaskBatch, ...] = ()
    model_id: str = DEFAULT_MODEL_ID
    model_revision: str = DEFAULT_MODEL_REVISION
    plan_id: str = "vision-plan"
    run_binding: Mapping[str, str] = field(default_factory=dict)
    reference_binding: Mapping[str, str] = field(default_factory=dict)
    batch_size: int = 8
    max_tokens: int = DEFAULT_MAX_TOKENS
    temperature: float = DEFAULT_TEMPERATURE
    thinking_mode: str = DEFAULT_THINKING_MODE
    item_id: str = "item-0"
    video_path: str | Path | None = None
    frame_paths: tuple[str | Path, ...] = ()
    frame_times: tuple[float, ...] = ()
    frame_sha256: tuple[str, ...] = ()
    frame_ids: tuple[str, ...] = ()
    start_seconds: float | None = None
    end_seconds: float | None = None
    fps: float | None = None
    sample_times: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.purpose, str) or not self.purpose.strip():
            raise ValueError("purpose must be a non-empty string")
        if self.model_id != DEFAULT_MODEL_ID:
            raise ValueError(f"Local Qwen model is fixed to {DEFAULT_MODEL_ID}")
        if not isinstance(self.plan_id, str) or not self.plan_id:
            raise ValueError("plan_id must be a non-empty string")
        if self.model_revision != DEFAULT_MODEL_REVISION:
            raise ValueError(f"Local Qwen revision is fixed to {DEFAULT_MODEL_REVISION}")
        if isinstance(self.batch_size, bool) or not isinstance(self.batch_size, int) or self.batch_size <= 0:
            raise ValueError("batch_size must be positive")
        max_tokens = int(_finite(self.max_tokens, "max_tokens", positive=True))
        if max_tokens != self.max_tokens:
            raise ValueError("max_tokens must be an integer")
        temperature = _finite(self.temperature, "temperature", non_negative=True)
        if self.thinking_mode not in {"enabled", "disabled", "adaptive"}:
            raise ValueError("thinking_mode is invalid")
        object.__setattr__(self, "max_tokens", max_tokens)
        object.__setattr__(self, "temperature", temperature)
        object.__setattr__(self, "run_binding", _binding(self.run_binding, "run_binding"))
        object.__setattr__(self, "reference_binding", _binding(self.reference_binding, "reference_binding"))

        batches = tuple(self.batches)
        if any(not isinstance(batch, VisionTaskBatch) for batch in batches):
            raise ValueError("batches must contain VisionTaskBatch values")
        direct_values_present = self.video_path is not None or bool(self.frame_paths)
        if direct_values_present and batches:
            raise ValueError("use batches or direct media fields, not both")
        if not batches:
            direct_kind = self.input_kind
            if direct_kind == "mixed":
                raise ValueError("a direct one-item plan cannot use mixed input_kind")
            if direct_kind is None:
                direct_kind = "frames" if self.frame_paths else "native_video"
            task = VisionTask(
                item_id=self.item_id,
                input_kind=direct_kind,
                video_path=self.video_path,
                frame_paths=self.frame_paths,
                frame_times=self.frame_times,
                frame_sha256=self.frame_sha256,
                frame_ids=self.frame_ids,
                start_seconds=self.start_seconds,
                end_seconds=self.end_seconds,
                fps=self.fps,
                sample_times=self.sample_times,
            )
            batches = (VisionTaskBatch("batch-0", (task,)),)
        object.__setattr__(self, "batches", batches)

        kinds = {task.input_kind for batch in batches for task in batch.tasks}
        derived_kind: InputKind | Literal["mixed"] = next(iter(kinds)) if len(kinds) == 1 else "mixed"
        if self.input_kind is not None and self.input_kind != derived_kind:
            raise ValueError(f"plan input_kind {self.input_kind!r} does not match task inputs {derived_kind!r}")
        object.__setattr__(self, "input_kind", derived_kind)

    @property
    def tasks(self) -> tuple[VisionTask, ...]:
        return tuple(task for batch in self.batches for task in batch.tasks)

    def as_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "purpose": self.purpose,
            "input_kind": self.input_kind,
            "model_id": self.model_id,
            "model_revision": self.model_revision,
            "run_binding": dict(self.run_binding),
            "reference_binding": dict(self.reference_binding),
            "batch_size": self.batch_size,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "thinking_mode": self.thinking_mode,
            "batches": [batch.as_dict() for batch in self.batches],
        }

    @classmethod
    def for_frames(
        cls,
        *,
        purpose: str,
        frame_paths: Sequence[str | Path],
        frame_times: Sequence[float] = (),
        frame_sha256: Sequence[str] = (),
        frame_ids: Sequence[str] = (),
        item_id: str = "item-0",
        model_revision: str = DEFAULT_MODEL_REVISION,
        run_binding: Mapping[str, str] | None = None,
        reference_binding: Mapping[str, str] | None = None,
    ) -> "VisionTaskPlan":
        return cls(
            purpose=purpose,
            input_kind="frames",
            item_id=item_id,
            frame_paths=tuple(frame_paths),
            frame_times=tuple(frame_times),
            frame_sha256=tuple(frame_sha256),
            frame_ids=tuple(frame_ids),
            model_revision=model_revision,
            run_binding=run_binding or {},
            reference_binding=reference_binding or {},
        )

    @classmethod
    def for_native_video(
        cls,
        *,
        purpose: str,
        video_path: str | Path,
        start_seconds: float,
        end_seconds: float,
        fps: float,
        sample_times: Sequence[float] = (),
        item_id: str = "item-0",
        model_revision: str = DEFAULT_MODEL_REVISION,
        run_binding: Mapping[str, str] | None = None,
        reference_binding: Mapping[str, str] | None = None,
    ) -> "VisionTaskPlan":
        return cls(
            purpose=purpose,
            input_kind="native_video",
            item_id=item_id,
            video_path=video_path,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
            fps=fps,
            sample_times=tuple(sample_times),
            model_revision=model_revision,
            run_binding=run_binding or {},
            reference_binding=reference_binding or {},
        )


@dataclass(frozen=True)
class VisionEvidence:
    index: int
    absolute_path: str | None = None
    time_seconds: float | None = None
    kind: str = "frame"
    sha256: str | None = None
    frame_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        value: dict[str, object] = {
            "index": self.index,
            "absolute_path": self.absolute_path,
            "time_seconds": self.time_seconds,
            "kind": self.kind,
        }
        if self.sha256 is not None:
            value["sha256"] = self.sha256
        if self.frame_id is not None:
            value["frame_id"] = self.frame_id
        return value


@dataclass(frozen=True)
class VisionObservation:
    """One parsed v7 semantic report plus its exact local evidence binding."""

    item_id: str
    input_kind: InputKind
    report: Mapping[str, Any]
    evidence: tuple[VisionEvidence, ...] = ()
    sample_times: tuple[float, ...] = ()
    model_id: str = DEFAULT_MODEL_ID
    model_revision: str | None = DEFAULT_MODEL_REVISION
    wrapper: str = "none"
    raw_sha256: str = ""

    def __post_init__(self) -> None:
        if self.input_kind not in {"native_video", "frames"}:
            raise ValueError("VisionObservation input_kind is invalid")
        if not isinstance(self.report, Mapping):
            raise ValueError("VisionObservation report must be a mapping")
        object.__setattr__(self, "report", dict(self.report))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "sample_times", tuple(float(value) for value in self.sample_times))

    def __getitem__(self, key: str) -> Any:
        if key in {"item_id", "input_kind", "evidence", "sample_times", "model_id", "model_revision", "wrapper", "raw_sha256"}:
            return getattr(self, key)
        return self.report[key]

    @property
    def summary(self) -> str:
        return str(self.report.get("summary", ""))

    @property
    def subjects(self) -> tuple[Any, ...]:
        return tuple(self.report.get("subjects") or ())

    @property
    def actions(self) -> tuple[Any, ...]:
        return tuple(self.report.get("actions") or ())

    @property
    def scene(self) -> Mapping[str, Any]:
        return self.report.get("scene") or {}

    @property
    def temporal_segments(self) -> tuple[Any, ...]:
        return tuple(self.report.get("temporal_segments") or ())

    @property
    def composition(self) -> Mapping[str, Any]:
        return self.report.get("composition") or {}

    @property
    def camera_movement(self) -> tuple[Any, ...]:
        return tuple(self.report.get("camera_movement") or ())

    @property
    def lighting(self) -> tuple[Any, ...]:
        return tuple(self.report.get("lighting") or ())

    @property
    def visible_text(self) -> tuple[Any, ...]:
        return tuple(self.report.get("visible_text") or ())

    @property
    def quality_issues(self) -> tuple[Any, ...]:
        return tuple(self.report.get("quality_issues") or ())

    @property
    def best_moments(self) -> tuple[Any, ...]:
        return tuple(self.report.get("best_moments") or ())

    @property
    def editorial_uses(self) -> tuple[Any, ...]:
        return tuple(self.report.get("editorial_uses") or ())

    @property
    def audio_status(self) -> str:
        return str(self.report.get("audio_status", "audio_not_reviewed"))

    @property
    def uncertainties(self) -> tuple[Any, ...]:
        return tuple(self.report.get("uncertainties") or ())

    def as_dict(self) -> dict[str, object]:
        return {
            **dict(self.report),
            "item_id": self.item_id,
            "input_kind": self.input_kind,
            "evidence": [item.as_dict() for item in self.evidence],
            "sample_times": list(self.sample_times),
            "model_id": self.model_id,
            "model_revision": self.model_revision,
            "wrapper": self.wrapper,
            "raw_sha256": self.raw_sha256,
        }


@dataclass(frozen=True)
class VisionJobReceipt:
    plan_id: str
    purpose: str
    status: JobStatus
    model_id: str
    model_revision: str | None
    processed_item_ids: tuple[str, ...] = ()
    failed_item_ids: tuple[str, ...] = ()
    observations: tuple[VisionObservation, ...] = ()
    sampling_evidence: tuple[Mapping[str, object], ...] = ()
    frame_evidence: tuple[Mapping[str, object], ...] = ()
    wall_time_ms: int = 0
    error: str | None = None

    @property
    def state(self) -> JobStatus:
        return self.status

    def as_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "purpose": self.purpose,
            "status": self.status,
            "model_id": self.model_id,
            "model_revision": self.model_revision,
            "processed_item_ids": list(self.processed_item_ids),
            "failed_item_ids": list(self.failed_item_ids),
            "observations": [item.as_dict() for item in self.observations],
            "sampling_evidence": [dict(item) for item in self.sampling_evidence],
            "frame_evidence": [dict(item) for item in self.frame_evidence],
            "wall_time_ms": self.wall_time_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class VisionProviderStatus:
    provider: str
    model_id: str
    model_revision: str | None
    local_only: bool
    available: bool
    cache_ready: bool
    mlx_vlm_version: str | None
    worker_active: bool
    unloaded: bool
    error: str | None = None

    @property
    def success(self) -> bool:
        return self.available

    def __getitem__(self, key: str) -> object:
        return self.as_dict()[key]

    def get(self, key: str, default: object = None) -> object:
        return self.as_dict().get(key, default)

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "model": self.model_id,
            "model_id": self.model_id,
            "resolved_model": self.model_id,
            "model_revision": self.model_revision,
            "local_only": self.local_only,
            "cloud_fallback": False,
            "available": self.available,
            "success": self.available,
            "cache_ready": self.cache_ready,
            "mlx_vlm_version": self.mlx_vlm_version,
            "worker_active": self.worker_active,
            "unloaded": self.unloaded,
            "error": self.error,
        }


def model_cache_ready(model_id: str, revision: str | None = None) -> bool:
    """Check the standard local Hugging Face cache without network access."""
    cache_root = os.environ.get("HF_HUB_CACHE")
    if cache_root is None:
        hf_home = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface"))
        cache_root = str(hf_home / "hub")
    repo_dir = Path(cache_root) / f"models--{model_id.replace('/', '--')}"
    snapshots = repo_dir / "snapshots"
    if revision is not None:
        return (snapshots / revision).is_dir()
    return repo_dir.is_dir() and any(path.is_dir() for path in snapshots.glob("*"))


def _prompt_for(task: VisionTask, purpose: str) -> str:
    if purpose == REFERENCE_PURPOSE:
        if task.input_kind != "frames" or not task.frame_ids:
            raise ValueError("reference_frame_review requires frame tasks with caller frame identities")
        ordered_ids = ", ".join(task.frame_ids)
        layout_hint = (
            "A deterministic outer-edge pixel pass over these same frame bytes found "
            f"canvas_layout={task.canvas_layout_hint}. Use exactly that claim. The binding layer adds this geometry. "
            if task.canvas_layout_hint is not None
            else ""
        )
        return (
            "Read every supplied image in exact order. The corresponding frame IDs are: "
            f"{ordered_ids}. Return only one JSON object matching the supplied schema. "
            f"{layout_hint}"
            "Critical prose rule: if an action or intent is not directly visible, write that no action is established. "
            "For a low sun say low sun; never say it moved, became higher or lower, rose, set, sunrise, or sunset. "
            "Use direct statements such as two people sit behind glass or a person holds a camera. Never put a gaze "
            "target or direction in action; never hedge with likely, possibly, "
            "appears to be, ready to, or preparing to. "
            "Write one concrete frame_reads observation for every frame ID, in the same order. "
            "Then describe this shot's visible subject, action, timing/progression, composition, "
            "camera or subject movement, lighting, quality-control issues, and editorial use. "
            "Give every field its own function and never copy one sentence across fields. In every frame "
            "observation, mention any visible burned-in subtitle or text. If any affected frame has a subtitle, "
            "that frame_read must explicitly name it. For composition, return exactly one of wide, medium_wide, "
            "medium, medium_close_up, close_up, detail, mixed, or unknown. Timing means visible progression across "
            "the ordered frames, not the time of day. Describe camera and subject movement separately. "
            "Treat the images as sparse ordered observations, not continuous video. State an action, "
            "subject movement, or camera movement only when a change is directly visible across frames; "
            "otherwise say it is not established from the supplied frames. Do not infer driving versus "
            "parking, walking versus standing, conversation, work, intent, venue type, waiting, resting, "
            "explaining, or cause from one pose. Never use likely, possibly, appears to be, ready to, or preparing "
            "to in subject, action, timing, or editorial use. Call a visible low sun or colored sky twilight; "
            "never infer sunrise, sunset, or solar motion from appearance. "
            "Use one concise sentence per string, keep it under 25 words, and never repeat a phrase. "
            "For editorial_use, return exactly one of establishing_shot, transition, mood_insert, character_beat, "
            "detail_insert, or connective_beat; never discuss licensing, commercial use, permissions, "
            "policy, or content safety. "
            "Do not use the words recording, captured image, or recording light unless literal REC text and "
            "a running timer are legible; otherwise call a green light only a green indicator light and "
            "describe only visible screen contents. The phrase recording light is invalid without that text. "
            "Before other details, inspect the top and bottom canvas edges for text. For closed claims, burned_in_text "
            "means text composited over the video canvas (subtitles, titles, or captions), not signs, labels, or text "
            "inside a photographed device screen. If burned_in_text is present, at least one frame observation must "
            "name the subtitle, caption, or overlaid text. Use subject_motion "
            "only for visible subject-position change across frames. "
            "Fill the closed claims object only from visible pixels. Do not use filenames or metadata, "
            "do not claim audio, and use unknown when a claim cannot be established visually."
        )
    if purpose == CANDIDATE_PURPOSE:
        if task.input_kind != "frames" or not task.frame_ids:
            raise ValueError("candidate_frame_review requires repaired frame tasks with caller frame identities")
        ordered_ids = ", ".join(task.frame_ids)
        slot = task.role or "requested editorial slot"
        return (
            "Independently read every supplied Resolve-rendered repaired image in exact order. "
            f"The frame IDs are: {ordered_ids}. The candidate is being considered for {slot}. "
            "Return only one JSON object matching the supplied schema. Write one concrete frame_reads "
            "observation for every ID, then describe visible subject, action, timing, composition, "
            "movement, lighting, quality-control issues, editorial use, slot reasoning and transition notes. "
            "The repaired images must visibly have normal orientation, no mirror error and no fit border before "
            "you accept them. Reject weak, accidental, unreadable or severely flawed footage. Fill claims only "
            "from pixels, never filenames or metadata, and never claim audio."
        )
    if purpose == GEOMETRY_PURPOSE:
        if task.input_kind != "frames" or not task.frame_ids:
            raise ValueError("candidate_geometry_review requires raw Resolve frame tasks with caller frame identities")
        ordered_ids = ", ".join(task.frame_ids)
        return (
            "Read every supplied raw Resolve-rendered candidate frame in exact order. "
            f"The frame IDs are: {ordered_ids}. Return only one JSON object matching the schema. "
            "For every frame, describe concrete pixel evidence about upright orientation, mirrored text or "
            "human asymmetry, and visible black/empty fit borders. orientation_correction means the correction "
            "Resolve must apply to make the rendered image upright: none, clockwise 90, counter-clockwise 90, "
            "or 180. mirror_correction means the axis Resolve must flip to remove a visible mirror error. "
            "Use unknown unless the pixels establish the correction. Do not use filenames or metadata and do "
            "not discuss content selection or audio."
        )
    if task.input_kind == "native_video":
        return (
            "Observe only visible pixels in this native video interval. Return one JSON object "
            "matching the supplied native-video v7 schema. Describe concrete subjects, actions, "
            "scene, timing, composition, camera movement, lighting, quality issues, best moments, "
            "and editorial uses. Cover the complete interval with ordered temporal_segments. "
            "Set audio_status to audio_not_reviewed because this worker does not hear audio. "
            "Do not infer facts from filenames or metadata."
        )
    return (
        "Observe every supplied image in its exact supplied order. Return one JSON object matching "
        "the supplied native-video v7 semantic schema, using the ordered images as visual evidence. "
        "Describe concrete visible subjects, actions, scene, composition, camera movement, lighting, "
        "quality issues, best moments, and editorial uses. Use relative temporal_segments from 0 to 1 "
        "when timing is not supplied. Set audio_status to audio_not_reviewed. Never omit, reorder, or "
        "invent evidence for a supplied image."
    )


def _result_value(result: Any, name: str, default: Any = None) -> Any:
    if isinstance(result, Mapping):
        return result.get(name, default)
    return getattr(result, name, default)


def validate_frame_result_evidence(task: VisionTask, result: Any) -> tuple[VisionEvidence, ...]:
    paths = tuple(str(value) for value in (_result_value(result, "frame_paths", ()) or ()))
    frame_count = _result_value(result, "frame_count")
    if frame_count is not None and int(frame_count) != len(task.frame_paths):
        raise ContractError("worker frame_count does not match the supplied frames")
    if paths != task.frame_paths:
        raise ContractError("worker frame_paths do not preserve the supplied order and identity")
    reported_times = tuple(float(value) for value in (_result_value(result, "frame_times", ()) or ()))
    expected_times = task.frame_times
    if expected_times and reported_times != expected_times:
        raise ContractError("worker frame_times do not preserve the supplied order and identity")
    if not expected_times and reported_times:
        raise ContractError("worker returned frame_times for a request without frame times")
    reported_sha256 = tuple(str(value) for value in (_result_value(result, "frame_sha256", ()) or ()))
    expected_sha256 = task.frame_sha256
    if expected_sha256 and reported_sha256 != expected_sha256:
        raise ContractError("worker frame_sha256 values do not preserve caller identity")
    if not expected_sha256 and reported_sha256:
        raise ContractError("worker returned frame_sha256 values that were not supplied")
    reported_ids = tuple(str(value) for value in (_result_value(result, "frame_ids", ()) or ()))
    expected_ids = task.frame_ids
    if expected_ids and reported_ids != expected_ids:
        raise ContractError("worker frame_ids do not preserve caller identity")
    if not expected_ids and reported_ids:
        raise ContractError("worker returned frame_ids that were not supplied")
    raw_evidence = _result_value(result, "frame_evidence", ()) or ()
    evidence = tuple(raw_evidence)
    if len(evidence) != len(paths):
        raise ContractError("worker frame_evidence count does not match supplied frames")
    normalized: list[VisionEvidence] = []
    for index, item in enumerate(evidence):
        if not isinstance(item, Mapping):
            raise ContractError("worker frame_evidence contains a non-object")
        if item.get("index") != index or item.get("absolute_path") != paths[index]:
            raise ContractError("worker frame_evidence does not preserve ordered path identity")
        expected_time = expected_times[index] if expected_times else None
        actual_time = item.get("time_seconds")
        if expected_time is None:
            if actual_time is not None:
                raise ContractError("worker frame_evidence added an unrequested timestamp")
        elif float(actual_time) != expected_time:
            raise ContractError("worker frame_evidence timestamp differs from the supplied timestamp")
        actual_sha256 = item.get("sha256")
        expected_sha = expected_sha256[index] if expected_sha256 else None
        if expected_sha is None:
            if actual_sha256 is not None:
                raise ContractError("worker frame_evidence added an unrequested SHA")
        elif actual_sha256 != expected_sha:
            raise ContractError("worker frame_evidence SHA differs from caller identity")
        actual_id = item.get("frame_id")
        expected_id = expected_ids[index] if expected_ids else None
        if expected_id is None:
            if actual_id is not None:
                raise ContractError("worker frame_evidence added an unrequested frame identity")
        elif actual_id != expected_id:
            raise ContractError("worker frame_evidence frame identity differs from caller identity")
        normalized.append(VisionEvidence(index, paths[index], expected_time, "frame", expected_sha, expected_id))
    return tuple(normalized)


def _native_evidence_for(task: VisionTask, result: Any) -> tuple[VisionEvidence, ...]:
    times = tuple(float(value) for value in (_result_value(result, "sample_times", ()) or ()))
    count = _result_value(result, "sample_count")
    if count is not None and int(count) != len(times):
        raise ContractError("native-video sample_count does not match sample_times")
    return tuple(VisionEvidence(index, task.video_path, value, "native_video_sample") for index, value in enumerate(times))


class LocalQwenVisionProvider:
    """Fixed-model, local-only provider backed by one resident MLX worker."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        model_revision: str = DEFAULT_MODEL_REVISION,
        worker: VisionWorker | None = None,
    ) -> None:
        if model_id != DEFAULT_MODEL_ID:
            raise ValueError(f"Local Qwen model is fixed to {DEFAULT_MODEL_ID}")
        if model_revision != DEFAULT_MODEL_REVISION:
            raise ValueError(f"Local Qwen revision is fixed to {DEFAULT_MODEL_REVISION}")
        self.model_id = DEFAULT_MODEL_ID
        self.model_revision = DEFAULT_MODEL_REVISION
        self._worker: VisionWorker = (
            worker
            if worker is not None
            else NativeVideoWorkerBackend(offline=True)
        )
        self._state_lock = threading.RLock()
        self._active = False
        self._cancel_requested = False
        self._unloaded = False

    def status(self, *, probe_runtime: bool = True) -> VisionProviderStatus:
        """Check runtime imports only when requested; capability discovery is metadata-only."""
        version: str | None
        runtime_error: str | None = None
        try:
            if probe_runtime:
                importlib.import_module("mlx_vlm")
            elif importlib.util.find_spec("mlx_vlm") is None:
                raise ImportError("mlx_vlm module is not installed")
            version = importlib.metadata.version("mlx-vlm")
        except (ImportError, importlib.metadata.PackageNotFoundError) as exc:
            version = None
            runtime_error = f"MLX-VLM is unavailable: {exc}"
        cache_ready = model_cache_ready(self.model_id, self.model_revision)
        if not cache_ready and runtime_error is None:
            runtime_error = "fixed Qwen model is not present in the local cache"
        with self._state_lock:
            active = self._active or bool(getattr(self._worker, "active", False))
            unloaded = self._unloaded
        if unloaded:
            runtime_error = "provider has been unloaded"
        return VisionProviderStatus(
            provider=PROVIDER_NAME,
            model_id=self.model_id,
            model_revision=self.model_revision,
            local_only=True,
            available=version is not None and cache_ready and not unloaded,
            cache_ready=cache_ready,
            mlx_vlm_version=version,
            worker_active=active,
            unloaded=unloaded,
            error=runtime_error,
        )

    def _requests_for_plan(self, plan: VisionTaskPlan) -> list[dict[str, object]]:
        requests: list[dict[str, object]] = []
        for batch in plan.batches:
            for task in batch.tasks:
                request: dict[str, object] = {
                    "request_id": task.request_id or f"{plan.plan_id}:{batch.batch_id}:{task.item_id}",
                    "clip_id": task.clip_id,
                    "chunk_id": task.chunk_id or batch.batch_id,
                    "role": task.role or plan.purpose,
                    "source_sha256": task.source_sha256,
                    "segment_plan_sha256": task.segment_plan_sha256,
                    "model_id": self.model_id,
                    "revision": DEFAULT_MODEL_REVISION,
                    "model_revision": DEFAULT_MODEL_REVISION,
                    "input_kind": task.input_kind,
                    "max_edge": MODEL_INPUT_MAX_EDGE,
                    "prompt": _prompt_for(task, plan.purpose),
                    "max_tokens": plan.max_tokens,
                    "temperature": plan.temperature,
                    "thinking_mode": plan.thinking_mode,
                    "runtime_config": {
                        "provider": PROVIDER_NAME,
                        "provider_version": PROVIDER_VERSION,
                        "prompt_version": VISION_PROMPT_VERSION,
                        "purpose": plan.purpose,
                        "input_kind": task.input_kind,
                        "run_binding": dict(plan.run_binding),
                        "reference_binding": dict(plan.reference_binding),
                    },
                    "json_schema": (
                        reference_model_output_schema(task.frame_ids)
                        if plan.purpose == REFERENCE_PURPOSE
                        else candidate_model_output_schema(task.frame_ids)
                        if plan.purpose == CANDIDATE_PURPOSE
                        else candidate_geometry_output_schema(task.frame_ids)
                        if plan.purpose == GEOMETRY_PURPOSE
                        else REPORT_JSON_SCHEMA
                    ),
                }
                if task.input_kind == "native_video":
                    request.update(
                        {
                            "video_path": task.video_path,
                            "start_seconds": task.start_seconds,
                            "end_seconds": task.end_seconds,
                            "fps": task.fps,
                            "sample_times": list(task.sample_times) if task.sample_times else None,
                        }
                    )
                else:
                    request.update(
                        {
                            "frame_paths": list(task.frame_paths),
                            "frame_times": list(task.frame_times) if task.frame_times else None,
                            "frame_sha256": list(task.frame_sha256) if task.frame_sha256 else None,
                            "frame_ids": list(task.frame_ids) if task.frame_ids else None,
                        }
                    )
                requests.append(request)
        return requests

    def run_plan(
        self,
        plan: VisionTaskPlan,
        *,
        on_item_started: Callable[[int, VisionTask], None] | None = None,
        on_observation: ObservationCallback | None = None,
    ) -> VisionJobReceipt:
        if not isinstance(plan, VisionTaskPlan):
            raise TypeError("run_plan requires a VisionTaskPlan")
        with self._state_lock:
            if self._unloaded:
                raise RuntimeError("provider has been unloaded")
            if self._active:
                raise RuntimeError("provider already has an active plan")
            self._active = True
            self._cancel_requested = False
        started = time.monotonic()
        revision = DEFAULT_MODEL_REVISION
        requests = self._requests_for_plan(plan)
        tasks = plan.tasks
        observations_by_index: dict[int, VisionObservation] = {}
        failures_by_index: dict[int, str] = {}
        sampling_evidence: list[Mapping[str, object]] = []
        frame_evidence: list[Mapping[str, object]] = []
        error_messages: list[str] = []

        def fail_item(index: int, message: str) -> None:
            if index not in failures_by_index:
                failures_by_index[index] = message
                error_messages.append(message)

        def item_started(index: int) -> None:
            if index < 0 or index >= len(tasks):
                raise ContractError("worker started an unknown task index")
            if on_item_started is not None:
                on_item_started(index, tasks[index])

        def process_result(index: int, result: BackendResult) -> None:
            if index < 0 or index >= len(tasks):
                raise ContractError("worker returned an unknown task index")
            if index in observations_by_index or index in failures_by_index:
                raise ContractError("worker returned a duplicate task result")
            task = tasks[index]
            returncode = int(_result_value(result, "returncode", 1))
            if returncode:
                fail_item(index, f"{task.item_id}: {_result_value(result, 'stderr', 'worker failed')}")
                return
            try:
                result_kind = str(_result_value(result, "input_kind", task.input_kind))
                if result_kind != task.input_kind:
                    raise ContractError(
                        f"worker input_kind {result_kind!r} does not match {task.input_kind!r}"
                    )
                raw_output = str(_result_value(result, "stdout", ""))
                if plan.purpose in {REFERENCE_PURPOSE, CANDIDATE_PURPOSE, GEOMETRY_PURPOSE}:
                    try:
                        model_value = json.loads(raw_output)
                    except json.JSONDecodeError as exc:
                        raise ContractError(f"frame model returned invalid JSON: {exc.msg}") from exc
                    try:
                        if plan.purpose == REFERENCE_PURPOSE:
                            report = validate_reference_model_output(
                                model_value,
                                task.frame_ids,
                                context=f"shot {task.item_id}",
                            )
                            if (
                                task.canvas_layout_hint is not None
                                and report["claims"]["canvas_layout"] != task.canvas_layout_hint
                            ):
                                raise ReferenceVisionPlanError(
                                    f"shot {task.item_id} canvas_layout contradicts deterministic outer-edge pixels"
                                )
                        elif plan.purpose == CANDIDATE_PURPOSE:
                            report = validate_candidate_model_output(
                                model_value,
                                task.frame_ids,
                                context=f"candidate {task.item_id}",
                            )
                        else:
                            report = validate_candidate_geometry_output(
                                model_value,
                                task.frame_ids,
                                context=f"candidate geometry {task.item_id}",
                            )
                    except (ReferenceVisionPlanError, CandidateVisionPlanError, CandidateGeometryPlanError) as exc:
                        raise ContractError(str(exc)) from exc
                    wrapper = "none"
                    raw_sha256 = ""
                    errors: list[str] = []
                else:
                    parsed = parse_response(raw_output)
                    report = parsed.report
                    wrapper = parsed.wrapper
                    raw_sha256 = parsed.raw_sha256
                    duration = (
                        float(task.end_seconds) - float(task.start_seconds)
                        if task.input_kind == "native_video"
                        else 1.0
                    )
                    errors = validate_report(report, duration)

                if task.input_kind == "native_video":
                    evidence = _native_evidence_for(task, result)
                    sample_times = tuple(float(value) for value in (_result_value(result, "sample_times", ()) or ()))
                    sampling_evidence.append(
                        {
                            "item_id": task.item_id,
                            "sample_count": len(sample_times),
                            "sample_times": list(sample_times),
                            "sample_fps": _result_value(result, "sample_fps"),
                            "sample_plan_sha256": _result_value(result, "sample_plan_sha256"),
                        }
                    )
                else:
                    evidence = validate_frame_result_evidence(task, result)
                    sample_times = ()
                    frame_evidence.extend(
                        {
                            "item_id": task.item_id,
                            **item.as_dict(),
                        }
                        for item in evidence
                    )
                if errors:
                    raise ContractError("; ".join(errors))
                observation = VisionObservation(
                    item_id=task.item_id,
                    input_kind=task.input_kind,
                    report=report,
                    evidence=evidence,
                    sample_times=sample_times,
                    model_id=self.model_id,
                    model_revision=revision,
                    wrapper=wrapper,
                    raw_sha256=raw_sha256,
                )
                observations_by_index[index] = observation
                if on_observation is not None:
                    on_observation(index, observation)
            except (ContractError, ValueError, TypeError) as exc:
                fail_item(index, f"{task.item_id}: {exc}")

        try:
            try:
                results = list(
                    self._worker.run_pass(
                        requests,
                        on_item_started=item_started,
                        on_result=process_result,
                    )
                )
            except Exception as exc:
                results = []
                error_messages.append(str(exc))
            if len(results) != len(tasks):
                error_messages.append("worker result count does not match the task plan")
            for index, task in enumerate(tasks):
                if index not in observations_by_index and index not in failures_by_index:
                    fail_item(index, f"worker returned no result for {task.item_id}")
            cancelled = self._cancel_requested or bool(getattr(self._worker, "last_run_cancelled", False))
            failed = [task.item_id for index, task in enumerate(tasks) if index in failures_by_index]
            processed = [task.item_id for index, task in enumerate(tasks) if index in observations_by_index]
            observations = [observations_by_index[index] for index in sorted(observations_by_index)]
            status: JobStatus = "cancelled" if cancelled else ("failed" if failed or error_messages else "completed")
            if cancelled and not error_messages:
                error_messages.append("worker process cancelled")
            return VisionJobReceipt(
                plan_id=plan.plan_id,
                purpose=plan.purpose,
                status=status,
                model_id=self.model_id,
                model_revision=revision,
                processed_item_ids=tuple(processed),
                failed_item_ids=tuple(failed),
                observations=tuple(observations),
                sampling_evidence=tuple(sampling_evidence),
                frame_evidence=tuple(frame_evidence),
                wall_time_ms=round((time.monotonic() - started) * 1000),
                error="; ".join(error_messages) if error_messages else None,
            )
        finally:
            with self._state_lock:
                self._active = False

    def cancel(self) -> bool:
        with self._state_lock:
            if not self._active:
                return False
            self._cancel_requested = True
        cancel = getattr(self._worker, "cancel", None)
        if callable(cancel):
            cancel()
        return True

    def unload(self) -> bool:
        with self._state_lock:
            already_unloaded = self._unloaded
            self._unloaded = True
            active = self._active
            if active:
                self._cancel_requested = True
        unload = getattr(self._worker, "unload", None)
        if callable(unload):
            unload()
        elif active:
            cancel = getattr(self._worker, "cancel", None)
            if callable(cancel):
                cancel()
        return not already_unloaded

    close = unload


__all__ = [
    "DEFAULT_MODEL_ID",
    "DEFAULT_MODEL_REVISION",
    "InputKind",
    "JobStatus",
    "LocalQwenVisionProvider",
    "VisionEvidence",
    "VisionJobReceipt",
    "VisionObservation",
    "VisionProviderStatus",
    "VisionTask",
    "VisionTaskBatch",
    "VisionTaskPlan",
    "validate_frame_result_evidence",
    "model_cache_ready",
]
