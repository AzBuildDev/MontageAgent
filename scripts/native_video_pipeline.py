"""Isolated native-video v8 pipeline.

The pipeline keeps source identity, execution chunks, model runs and semantic
segments separate.  Model calls happen outside SQLite write transactions;
every state transition is committed independently so an interrupted run is
recoverable without treating a partial result as verified.
"""

from __future__ import annotations

import argparse
from contextvars import ContextVar
from functools import wraps
import hashlib
import hmac
import importlib.metadata
import json
import math
import os
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Mapping, Sequence

from jsonschema import Draft202012Validator

try:
    from scripts.native_video_backend import BackendResult, NativeVideoWorkerBackend
    from scripts.native_video_chunks import build_chunk_plan, chunk_plan_sha256, validate_chunk_plan
    from scripts.native_video_contract import (
        AGGREGATE_REPORT_JSON_SCHEMA,
        CLAIM_VALUE_ENUMS,
        NARRATIVE_KEYS,
        ROLE_REPORT_JSON_SCHEMA_TEMPLATE,
        ROLE_CANONICALIZATION_VERSION,
        SCHEMA_VERSION,
        CONFLICT_POLICY_VERSION,
        ContractError,
        Conflict,
        adjudicator_consistency_errors,
        canonical_json,
        canonicalize_role_report,
        canonicalization_provenance_matches,
        compare_reports,
        frame_ids_for_count,
        json_sha256,
        parse_response,
        reduce_review_decision,
        role_report_json_schema,
        strict_json_loads,
        validate_aggregate_report,
        validate_role_report,
    )
    from scripts.native_video_canvas_layout import (
        CANVAS_LAYOUT_VERSION,
        classify_canvas_layout,
    )
    from scripts.native_video_executables import resolve_media_executable
    from scripts.native_video_progress import emit_progress_marker
    from scripts.native_video_store import create_schema
    from scripts.native_video_editing_policy import (
        report_completeness_dispute as _policy_report_completeness_dispute,
        structured_list_asymmetry as _policy_structured_list_asymmetry,
    )
except ModuleNotFoundError:  # Direct ``python scripts/native_video_pipeline.py`` entry.
    from native_video_backend import BackendResult, NativeVideoWorkerBackend
    from native_video_chunks import build_chunk_plan, chunk_plan_sha256, validate_chunk_plan
    from native_video_contract import (
        AGGREGATE_REPORT_JSON_SCHEMA,
        CLAIM_VALUE_ENUMS,
        NARRATIVE_KEYS,
        ROLE_REPORT_JSON_SCHEMA_TEMPLATE,
        ROLE_CANONICALIZATION_VERSION,
        SCHEMA_VERSION,
        CONFLICT_POLICY_VERSION,
        ContractError,
        Conflict,
        adjudicator_consistency_errors,
        canonical_json,
        canonicalize_role_report,
        canonicalization_provenance_matches,
        compare_reports,
        frame_ids_for_count,
        json_sha256,
        parse_response,
        reduce_review_decision,
        role_report_json_schema,
        strict_json_loads,
        validate_aggregate_report,
        validate_role_report,
    )
    from native_video_canvas_layout import (
        CANVAS_LAYOUT_VERSION,
        classify_canvas_layout,
    )
    from native_video_executables import resolve_media_executable
    from native_video_progress import emit_progress_marker
    from native_video_store import create_schema
    from native_video_editing_policy import (
        report_completeness_dispute as _policy_report_completeness_dispute,
        structured_list_asymmetry as _policy_structured_list_asymmetry,
    )


VIDEO_SUFFIXES = {".mp4", ".mov", ".mxf", ".m4v"}
ROLE_ORDER = ("generator", "blind_reviewer", "adjudicator")
# Review modes are deliberately kept outside the frozen v8 report contract.
# The existing Python API historically ran all three roles; a missing mode at
# that API boundary therefore remains a compatibility alias for that behavior.
REVIEW_MODES = ("fast", "standard", "conflict_review")
DEFAULT_REVIEW_MODE = "standard"
LEGACY_REVIEW_MODE = "legacy_full"
REVIEW_MODE_VERSION = "native-video-review-modes-1"
PROMPT_VERSION = b"native-video-v8-prompt-frame-grounded-closed-claims-v1"
PROMPT_SHA256 = hashlib.sha256(PROMPT_VERSION).hexdigest()
LEGACY_GENERATION_PROMPT_COMPATIBILITY: dict[str, str] = {}
LEGACY_CORRECTIVE_INFERENCE_VERSION = "native-video-v8-corrective-inference-1"
PREVIOUS_CORRECTIVE_INFERENCE_VERSION = "native-video-v8-corrective-inference-2-compact-context"
EXPLICIT_CORRECTIVE_INFERENCE_VERSION = "native-video-v8-corrective-inference-3-explicit-contract-repair"
TARGETED_CORRECTIVE_INFERENCE_VERSION = "native-video-v8-corrective-inference-4-targeted-contract-repair"
CORRECTIVE_INFERENCE_VERSION = "native-video-v8-corrective-inference-5-adjudicator-consistency"
MAX_CORRECTIVE_INFERENCE_ATTEMPTS = 2
MAX_CORRECTIVE_PREVIOUS_OUTPUT_CHARS = 1_000_000
MAX_CORRECTIVE_CONTEXT_CHARS = 16_384
GENERATION_COMPATIBILITY_VERSION = (
    "native-video-v8-generation-profile-6-frame-grounded-claims"
)
POLICY_APPLICATION_INTEGRITY_VERSION = (
    "native-video-v8-policy-application-integrity-6-frame-grounded-claims"
)
DEFAULT_FPS = 2.0
DEFAULT_MAX_TOKENS = 4096
DEFAULT_CHUNK_SECONDS = 10.0
DEFAULT_OVERLAP_SECONDS = 2.0
MODEL_VISIBLE_FRAME_LIMIT = 32
_VALIDATED_DYNAMIC_SCHEMA_SHA256: set[str] = set()
DECODER_POLICY = "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-map0-nostdin-cachehash-timeout-v5"
DECODER_GENERATION_SEMANTICS = {
    # v5 adds bounded probes, cache verification and decode timeouts. The
    # interval RGB24 FFmpeg sampling command used by persisted model runs is
    # unchanged from v3.
    "ffmpeg-software-rgb24-tail-pad-map0-nostdin-cache-v3": (
        "ffmpeg-software-rgb24-tail-pad-map0-v1"
    ),
    "ffmpeg-software-rgb24-tail-pad-map0-nostdin-cachehash-timeout-v5": (
        "ffmpeg-software-rgb24-tail-pad-map0-v1"
    ),
    "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-map0-nostdin-cache-v3": (
        "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-map0-v1"
    ),
    "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-map0-nostdin-cachehash-timeout-v5": (
        "ffmpeg-videotoolbox-fallback-software-rgb24-tail-pad-map0-v1"
    ),
}
DEFAULT_MODEL_INPUT_MAX_EDGE = 960
MAX_MODEL_INPUT_EDGE = 1920
DEFAULT_MAX_COHORT_VIDEOS = 10
DEFAULT_MAX_COHORT_CACHE_BYTES = 8 * 1024 * 1024 * 1024
DEFAULT_MAX_DISCOVERED_VIDEOS = 10_000
DEFAULT_FFPROBE_TIMEOUT_SECONDS = 60.0
SELECTION_MANIFEST_ARTIFACT = "NATIVE_VIDEO_SELECTION"
SELECTION_MANIFEST_SCHEMA_VERSION = 1
# Covers the bounded 10,000-entry inventory even when every relative path uses
# the maximum length and four-byte UTF-8 characters, while retaining a hard cap.
MAX_SELECTION_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_SELECTION_RELATIVE_PATH_CHARS = 1024
MAX_SELECTION_INTEGER = (1 << 64) - 1
_ACTIVE_SAMPLE_CACHE_DIRS: ContextVar[set[Path] | None] = ContextVar(
    "native_video_active_sample_cache_dirs",
    default=None,
)


def normalize_review_mode(
    value: str | None,
    *,
    legacy_default: bool = False,
) -> str:
    """Return a strict mode identity without changing the frozen contract.

    ``None`` is accepted only at the old in-process API boundary.  New CLI,
    PowerShell, bridge, and UI callers always pass one of ``REVIEW_MODES``.
    Historical rows without runtime mode metadata are interpreted as
    ``legacy_full`` by the read-only validators.
    """

    if value is None:
        return LEGACY_REVIEW_MODE if legacy_default else DEFAULT_REVIEW_MODE
    mode = str(value).strip().casefold()
    if legacy_default and mode == LEGACY_REVIEW_MODE:
        return LEGACY_REVIEW_MODE
    if mode not in REVIEW_MODES:
        raise ValueError(
            f"review_mode must be one of {', '.join(REVIEW_MODES)}"
        )
    return mode


def _runtime_review_mode(runtime: Mapping[str, Any] | None) -> str:
    """Read a run's mode, treating pre-mode rows as legacy full review."""

    if not isinstance(runtime, Mapping):
        return LEGACY_REVIEW_MODE
    value = runtime.get("review_mode")
    if value is None:
        config = runtime.get("config")
        value = config.get("review_mode") if isinstance(config, Mapping) else None
    if value is None:
        return LEGACY_REVIEW_MODE
    try:
        return normalize_review_mode(str(value))
    except ValueError:
        return str(value)


def _base_roles_for_review_mode(review_mode: str) -> tuple[str, ...]:
    mode = normalize_review_mode(review_mode, legacy_default=True)
    if mode == LEGACY_REVIEW_MODE:
        return ROLE_ORDER
    if mode == "fast":
        return ("generator",)
    return ("generator", "blind_reviewer")


def validate_dual_model_identity(
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    review_mode: str,
) -> None:
    """Reject a fake two-role review before any model execution or DB write."""

    if review_mode not in {"standard", "conflict_review"}:
        return
    try:
        primary = (str(primary_model[0]), str(primary_model[1]))
        reviewer = (str(review_model[0]), str(review_model[1]))
    except (IndexError, TypeError) as exc:
        raise ValueError("primary and review model identities are required") from exc
    if primary == reviewer:
        raise ValueError(
            "standard/conflict_review require different primary and review model identities"
        )


def _report_completeness_dispute(
    generator: Mapping[str, Any],
    reviewer: Mapping[str, Any],
) -> bool:
    """Use the editing policy's single report-completeness definition.

    The policy emits a ``report_completeness.subjects`` disputed fact when a
    closed subject is named by a report summary but omitted from its
    structured ``subjects`` list.  That fact must be enough to schedule the
    conflict-review adjudicator even when both models have equally shaped
    lists.  Keep the explicit structured-list asymmetry check as a separate
    reason so the two closed reasons remain distinguishable downstream.
    """

    return _policy_report_completeness_dispute(generator, reviewer)


def _chunk_needs_adjudication(
    generator: Mapping[str, Any] | None,
    reviewer: Mapping[str, Any] | None,
    conflicts: Sequence[Conflict] = (),
) -> bool:
    if generator is None or reviewer is None:
        return False
    # Only model-vs-model claim conflicts (or the explicit role-completeness
    # marker emitted after such a conflict) qualify for the extra adjudicator.
    # Receipt, prompt, and other operational provenance failures must remain
    # strict failures; they are not evidence that a third model can resolve.
    eligible_conflict = any(
        conflict.kind in {"hard", "soft"}
        or (
            conflict.kind == "provenance"
            and (
                conflict.field == "role_completeness"
                or conflict.field.startswith("role_completeness.")
                or conflict.field == "report_completeness"
                or conflict.field.startswith("report_completeness.")
            )
        )
        for conflict in conflicts
    )
    return (
        eligible_conflict
        or _report_completeness_dispute(generator, reviewer)
        or _policy_structured_list_asymmetry(generator, reviewer)
    )


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def review_policy_sha256() -> str:
    return json_sha256({
        "conflict_policy": CONFLICT_POLICY_VERSION,
        "contract": SCHEMA_VERSION,
        "generation_compatibility": GENERATION_COMPATIBILITY_VERSION,
        "policy_application_integrity": POLICY_APPLICATION_INTEGRITY_VERSION,
    })


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def sampling_plan_sha256(sample_times: Iterable[float], sample_fps: float) -> str:
    payload = {
        "sample_fps": round(float(sample_fps), 9),
        "sample_times": [round(float(value), 9) for value in sample_times],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _expected_sample_plan(
    start_seconds: float,
    end_seconds: float,
    fps: float,
) -> tuple[int, tuple[float, ...], float]:
    try:
        start = float(start_seconds)
        end = float(end_seconds)
        requested_fps = float(fps)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(
            "sample plan range and fps must be finite and positive"
        ) from exc
    if (
        not all(math.isfinite(value) for value in (start, end, requested_fps))
        or start < 0
        or end <= start
        or requested_fps <= 0
    ):
        raise ValueError("sample plan range and fps must be finite and positive")
    duration = end - start
    requested_samples = duration * requested_fps
    if (
        not math.isfinite(requested_samples)
        or requested_samples > MODEL_VISIBLE_FRAME_LIMIT + 1e-9
    ):
        raise ValueError(
            f"sample plan exceeds the {MODEL_VISIBLE_FRAME_LIMIT}-frame limit"
        )
    count = max(1, int(math.ceil(requested_samples - 1e-9)))
    times = tuple(
        min(
            end - 1e-9,
            start + index / requested_fps,
        )
        for index in range(count)
    )
    return count, times, count / duration


def ffprobe(
    path: Path,
    *,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    command = [
        resolve_media_executable("ffprobe"),
        "-v", "error", "-select_streams", "v:0", "-show_entries",
        "format=duration,size:stream=codec_name,width,height,r_frame_rate,nb_frames",
        "-of", "json", str(path),
    ]
    timeout = float(
        timeout_seconds
        if timeout_seconds is not None
        else os.environ.get(
            "NATIVE_VIDEO_FFPROBE_TIMEOUT_SECONDS",
            str(DEFAULT_FFPROBE_TIMEOUT_SECONDS),
        )
    )
    if timeout <= 0:
        raise ValueError("ffprobe timeout must be positive")
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"ffprobe timed out after {timeout:g} seconds for {path.name}"
        ) from exc
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or "ffprobe failed")
    value = json.loads(completed.stdout)
    return {"duration_seconds": float(value["format"]["duration"]), "ffprobe": value}


def _render_sample_manifest(sample_manifest: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for expected_index, item in enumerate(sample_manifest):
        frame_id = str(item["frame_id"])
        sample_index = int(item["sample_index"])
        local_seconds = float(item["local_seconds"])
        source_seconds = float(item["source_seconds"])
        if sample_index != expected_index or frame_id != f"f{expected_index:03d}":
            raise ValueError("sample manifest frame identity is not canonical")
        lines.append(
            f"{frame_id} index={sample_index} "
            f"local_seconds={local_seconds:.9f} "
            f"source_seconds={source_seconds:.9f}"
        )
    if not lines:
        raise ValueError("sample manifest must not be empty")
    return " | ".join(lines)


def prompt_for_report(
    duration: float,
    *,
    sample_manifest: Sequence[Mapping[str, Any]],
    canvas_layout: str,
    canvas_version: str = CANVAS_LAYOUT_VERSION,
    role: str = "generator",
    global_start: float = 0.0,
    global_end: float | None = None,
) -> str:
    """Render the exact frame-grounded prompt used by every role."""

    if role not in ROLE_ORDER:
        raise ValueError(f"unsupported report role: {role}")
    if canvas_layout not in CLAIM_VALUE_ENUMS["canvas_layout"]:
        raise ValueError("canvas_layout is invalid")
    end = float(duration if global_end is None else global_end)
    manifest_text = _render_sample_manifest(sample_manifest)
    claim_values = "; ".join(
        f"{field}={','.join(values)}" for field, values in CLAIM_VALUE_ENUMS.items()
    )
    semantic_labels = ",".join(
        (
            "town_or_residential",
            "industrial_site",
            "rural_or_farmland",
            "mountain_or_hill",
            "road_or_highway",
            "vehicle",
            "animal",
            "snow",
            "fields",
            "roads",
            "mountains",
            "buildings",
            "water_or_lake",
            "vegetation",
            "food_or_drink",
            "screen_or_device",
            "clear",
            "overcast",
            "rain",
            "snowfall",
            "fog_or_haze",
            "wide",
            "medium",
            "close_up",
            "detail",
        )
    )
    every_sample_index = "[" + ",".join(
        str(int(item["sample_index"])) for item in sample_manifest
    ) + "]"
    return (
        f"PROMPT_VERSION={PROMPT_VERSION.decode('utf-8')}. ROLE={role}. "
        "Read only the supplied ordered sparse RGB frames for this video interval. "
        "Return ONLY one complete strict JSON object with no markdown, commentary, extra keys, or inferred audio. "
        f"All temporal ranges are chunk-local 0.0..{float(duration):.9f}; source interval is "
        f"{float(global_start):.9f}..{end:.9f}. Ordered sample manifest: {manifest_text}. "
        f"Deterministic canvas preflight is {canvas_layout!r} under {canvas_version}; claims.canvas_layout MUST match it. "
        f"Set claim_evidence.canvas_layout to exactly {every_sample_index} when the canvas is concrete or mixed, "
        "and exactly [] only when it is unknown. "
        "Frames are sparse evidence. Claim evidence and semantic label sample_indices refer only to manifest indices "
        "and do not establish unsampled time. Read every frame exactly once in frame_reads, in manifest order, using "
        "the exact frame_id and one concrete visible observation <=120 characters. "
        "Use this exact top-level key order: frame_reads, claims, claim_evidence, semantic_labels, "
        "summary, subjects, actions, scene, temporal_segments, composition, camera_movement, lighting, "
        "visible_text, quality_issues, best_moments, editorial_uses, audio_status, uncertainties. "
        f"Closed claim enums: {claim_values}. Closed semantic label vocabulary: {semantic_labels}. "
        "Return at most 12 unique semantic_labels in lexicographic label order, only when directly visible; each "
        "needs sorted unique nonempty sample_indices. Absence from this list means unclassified, not absent. "
        f"The exact all-sample index array is {every_sample_index}. Apply the evidence rule independently to EACH "
        "claim. Unknown MUST use [] and must never inherit another claim's evidence; present and concrete context "
        "use at least one index; absent/static MUST copy the exact all-sample "
        "index array; moving/mixed use at least two indices; canvas concrete/mixed MUST copy the exact all-sample array. "
        f"ABSENT IS GROUNDED NEGATIVE EVIDENCE, NOT NO EVIDENCE: when people_presence, burned_in_text, or "
        f"severe_quality_issue is absent, its evidence MUST be {every_sample_index}, NEVER []. Likewise, static camera "
        f"or subject motion MUST use {every_sample_index}. Before closing JSON, inspect all nine claim/evidence pairs "
        "and mechanically replace every unknown claim's evidence with []. "
        "burned_in_text=present requires visible_text; severe_quality_issue=present requires quality_issues. "
        "Never infer walking versus standing, driving versus parked, intent, venue purpose, solar movement, dialogue, "
        "ambience, silence, or music from a single pose or image. Set audio_status to audio_not_reviewed. "
        "scene.indoor_outdoor and scene.day_night MUST exactly equal their closed claims. "
        "Use 1-4 ordered nonoverlapping temporal_segments that cover the entire local interval with no gaps. "
        "camera_movement is an array of objects with type,start_seconds,end_seconds,direction,evidence,confidence. "
        "All list fields contain short strings only; summary <=140, visible_event/evidence <=120, other strings <=80. "
        "For no visible content, use visual_content_presence=absent; people/text absent; context/motion unknown; "
        "empty subjects/actions/labels/text/lighting/best_moments/editorial_uses; unknown composition prose; empty "
        "camera_movement; and temporal visible_event exactly 'no visible content'. The final key is uncertainties."
    )


def prompt_for_adjudication(
    duration: float,
    generator: dict[str, Any],
    reviewer: dict[str, Any],
    conflicts: Iterable[Conflict],
    *,
    sample_manifest: Sequence[Mapping[str, Any]],
    canvas_layout: str,
    canvas_version: str = CANVAS_LAYOUT_VERSION,
    global_start: float = 0.0,
    global_end: float | None = None,
) -> str:
    conflict_text = canonical_json([conflict.__dict__ for conflict in conflicts])
    return (
        prompt_for_report(
            duration,
            sample_manifest=sample_manifest,
            canvas_layout=canvas_layout,
            canvas_version=canvas_version,
            role="adjudicator",
            global_start=global_start,
            global_end=global_end,
        )
        + " You are the candidate-narrative adjudicator, not a third vote. Read the same frames, preserve every "
        + "deterministic A/B conflict, and never clear or override an agreed concrete A/B closed claim. You may "
        + "return unknown/mixed uncertainty where allowed, but an opposite concrete value is invalid. "
        + "REPORT_A=" + canonical_json(generator)
        + " REPORT_B=" + canonical_json(reviewer)
        + " DETERMINISTIC_CONFLICTS=" + conflict_text
    )


def _legacy_corrective_prompt_for_report(
    base_prompt: str,
    previous_output: str,
    validation_errors: Sequence[str],
    *,
    attempt: int,
) -> str:
    """Reconstruct the pre-compact prompt for auditing old persisted runs."""

    return (
        base_prompt
        + "\n\nCORRECTIVE_INFERENCE_VERSION="
        + LEGACY_CORRECTIVE_INFERENCE_VERSION
        + f" ATTEMPT={int(attempt)}. The complete JSON object from the previous "
        "fresh inference failed deterministic contract validation. Return a new "
        "complete JSON object, never a patch or commentary. Correct only the "
        "listed contract errors while preserving visible claims supported by "
        "the supplied frames. Do not invent audio or unsampled evidence. "
        "VALIDATION_ERRORS_JSON="
        + canonical_json(list(validation_errors))
        + "\nPREVIOUS_RAW_OUTPUT_BEGIN\n"
        + previous_output
        + "\nPREVIOUS_RAW_OUTPUT_END\n"
    )


def _corrective_context_fields(validation_errors: Sequence[str]) -> tuple[str, ...]:
    text = " ".join(str(item).lower() for item in validation_errors)
    fields: list[str] = []
    if "frame_reads" in text:
        fields.append("frame_reads")
    if "claim_evidence" in text or "claims." in text:
        fields.extend(("claims", "claim_evidence"))
    if "semantic_labels" in text:
        fields.append("semantic_labels")
    if "temporal_segments" in text:
        fields.append("temporal_segments")
    if "uncertainties" in text or "audio assertion" in text:
        fields.append("uncertainties")
    if not fields:
        fields.extend(
            (
                "frame_reads",
                "claims",
                "claim_evidence",
                "semantic_labels",
                "temporal_segments",
                "uncertainties",
            )
        )
    # Preserve report key order, remove duplicates, and keep this selection
    # deterministic so prompt hashes remain auditable.
    report_order = (
        "frame_reads",
        "claims",
        "claim_evidence",
        "semantic_labels",
        "temporal_segments",
        "uncertainties",
    )
    return tuple(field for field in report_order if field in fields)


def _compact_corrective_context(
    previous_output: str,
    validation_errors: Sequence[str],
) -> str:
    fields = _corrective_context_fields(validation_errors)
    try:
        previous_report = parse_response(previous_output).report
    except (ContractError, json.JSONDecodeError, TypeError, ValueError):
        excerpt = previous_output[:MAX_CORRECTIVE_CONTEXT_CHARS]
        if len(previous_output) > len(excerpt):
            excerpt += "\n[raw output excerpt truncated]"
        return canonical_json({"raw_output_excerpt": excerpt})
    context = {
        field: previous_report.get(field)
        for field in fields
        if field in previous_report
    }
    encoded = canonical_json(context)
    if len(encoded) <= MAX_CORRECTIVE_CONTEXT_CHARS:
        return encoded
    # Every contract field has bounded item/string lengths, but keep a hard
    # deterministic ceiling if a future contract expands one of them.
    compact: dict[str, Any] = {}
    remaining = MAX_CORRECTIVE_CONTEXT_CHARS
    for field in fields:
        value = previous_report.get(field)
        item = canonical_json({field: value})
        if len(item) <= remaining:
            compact[field] = value
            remaining -= len(item)
        else:
            compact[field] = "[field omitted at corrective-context limit]"
    encoded = canonical_json(compact)
    return encoded[:MAX_CORRECTIVE_CONTEXT_CHARS]


def _compact_corrective_prompt_for_report_v2(
    base_prompt: str,
    previous_output: str,
    validation_errors: Sequence[str],
    *,
    attempt: int,
) -> str:
    """Request a complete fresh report with bounded corrective context.

    The original video and ordered manifest remain in ``base_prompt`` and are
    sent to the model again.  Only fields implicated by deterministic errors
    are echoed from the previous report; the full prior JSON is never appended
    to a multimodal correction prompt.
    """

    if not 1 <= int(attempt) <= MAX_CORRECTIVE_INFERENCE_ATTEMPTS:
        raise ValueError("corrective inference attempt is out of range")
    if len(previous_output) > MAX_CORRECTIVE_PREVIOUS_OUTPUT_CHARS:
        raise ValueError("previous model output is too large for corrective inference")
    errors = tuple(str(item) for item in validation_errors if str(item).strip())
    if not errors:
        raise ValueError("corrective inference requires validation errors")
    context = _compact_corrective_context(previous_output, errors)
    prompt = (
        base_prompt
        + "\n\nCORRECTIVE_INFERENCE_VERSION="
        + PREVIOUS_CORRECTIVE_INFERENCE_VERSION
        + f" ATTEMPT={int(attempt)}. The previous fresh inference failed "
        "deterministic contract validation. Read the supplied video frames "
        "again and return one complete JSON object, never a patch or commentary. "
        "Correct only the listed contract errors; preserve visual claims only "
        "when supported by the supplied frames; do not invent audio or "
        "unsampled evidence. The original ordered frame manifest and video are "
        "authoritative. VALIDATION_ERRORS_JSON="
        + canonical_json(list(errors))
        + "\nPREVIOUS_INVALID_FIELDS_JSON="
        + context
        + "\n"
    )
    if len(prompt) > len(base_prompt) + MAX_CORRECTIVE_CONTEXT_CHARS + 4096:
        raise ValueError("corrective prompt exceeds the bounded context limit")
    return prompt


def _explicit_corrective_prompt_for_report_v3(
    base_prompt: str,
    previous_output: str,
    validation_errors: Sequence[str],
    *,
    attempt: int,
) -> str:
    """Request a complete report with explicit deterministic repair rules."""

    if not 1 <= int(attempt) <= MAX_CORRECTIVE_INFERENCE_ATTEMPTS:
        raise ValueError("corrective inference attempt is out of range")
    if len(previous_output) > MAX_CORRECTIVE_PREVIOUS_OUTPUT_CHARS:
        raise ValueError("previous model output is too large for corrective inference")
    errors = tuple(str(item) for item in validation_errors if str(item).strip())
    if not errors:
        raise ValueError("corrective inference requires validation errors")
    context = _compact_corrective_context(previous_output, errors)
    prompt = (
        base_prompt
        + "\n\nCORRECTIVE_INFERENCE_VERSION="
        + EXPLICIT_CORRECTIVE_INFERENCE_VERSION
        + f" ATTEMPT={int(attempt)}. The previous fresh inference failed "
        "deterministic contract validation. Read the supplied video frames "
        "again and return one complete JSON object, never a patch or commentary. "
        "Correct only the listed contract errors; preserve visual claims only "
        "when supported by the supplied frames; do not invent audio or "
        "unsampled evidence. Never mention audio, sound, speech, music, silence, "
        "or the absence/lack/non-review of audio in uncertainties or any other "
        "narrative field; audio_status alone carries the fixed contract value. "
        "Every temporal_segments timeline must start at 0.0, remain ordered and "
        "nonoverlapping, contain no gaps, and end exactly at the local chunk "
        "duration stated in the base prompt. The original ordered frame manifest "
        "and video are authoritative. VALIDATION_ERRORS_JSON="
        + canonical_json(list(errors))
        + "\nPREVIOUS_INVALID_FIELDS_JSON="
        + context
        + "\n"
    )
    if len(prompt) > len(base_prompt) + MAX_CORRECTIVE_CONTEXT_CHARS + 4096:
        raise ValueError("corrective prompt exceeds the bounded context limit")
    return prompt


def _targeted_corrective_prompt_for_report_v4(
    base_prompt: str,
    previous_output: str,
    validation_errors: Sequence[str],
    *,
    attempt: int,
) -> str:
    """Request a complete report with targeted deterministic repair rules."""

    if not 1 <= int(attempt) <= MAX_CORRECTIVE_INFERENCE_ATTEMPTS:
        raise ValueError("corrective inference attempt is out of range")
    if len(previous_output) > MAX_CORRECTIVE_PREVIOUS_OUTPUT_CHARS:
        raise ValueError("previous model output is too large for corrective inference")
    errors = tuple(str(item) for item in validation_errors if str(item).strip())
    if not errors:
        raise ValueError("corrective inference requires validation errors")
    context = _compact_corrective_context(previous_output, errors)
    targeted_rules: list[str] = []
    lowered = " ".join(errors).lower()
    if "unsupported audio assertion" in lowered:
        targeted_rules.append(
            "Set uncertainties to an empty JSON array unless a purely visual uncertainty is required; never include any audio-related string."
        )
    if "temporal_segments must end at the chunk duration" in lowered:
        targeted_rules.append(
            "Set the final temporal_segments end_seconds to the exact local chunk duration from the base prompt."
        )
    prompt = (
        _explicit_corrective_prompt_for_report_v3(
            base_prompt,
            previous_output,
            errors,
            attempt=attempt,
        )
        .replace(EXPLICIT_CORRECTIVE_INFERENCE_VERSION, TARGETED_CORRECTIVE_INFERENCE_VERSION, 1)
        + "TARGETED_REPAIR_RULES_JSON="
        + canonical_json(targeted_rules)
        + "\n"
    )
    if len(prompt) > len(base_prompt) + MAX_CORRECTIVE_CONTEXT_CHARS + 4096:
        raise ValueError("corrective prompt exceeds the bounded context limit")
    return prompt


def corrective_prompt_for_report(
    base_prompt: str,
    previous_output: str,
    validation_errors: Sequence[str],
    *,
    attempt: int,
) -> str:
    """Request a complete report while preserving agreed adjudicator claims."""

    errors = tuple(str(item) for item in validation_errors if str(item).strip())
    prompt = _targeted_corrective_prompt_for_report_v4(
        base_prompt,
        previous_output,
        errors,
        attempt=attempt,
    ).replace(TARGETED_CORRECTIVE_INFERENCE_VERSION, CORRECTIVE_INFERENCE_VERSION, 1)
    extra_rules: list[str] = []
    if any("adjudicator cannot override agreed" in item.lower() for item in errors):
        extra_rules.append(
            "For every 'adjudicator cannot override agreed FIELD: ORIGINAL -> INVALID' error, set FIELD exactly to ORIGINAL and preserve its valid evidence indices."
        )
    prompt += "ADJUDICATOR_CONSISTENCY_REPAIR_RULES_JSON=" + canonical_json(extra_rules) + "\n"
    if len(prompt) > len(base_prompt) + MAX_CORRECTIVE_CONTEXT_CHARS + 4096:
        raise ValueError("corrective prompt exceeds the bounded context limit")
    return prompt


def _corrective_prompt_for_version(
    version: str,
    base_prompt: str,
    previous_output: str,
    validation_errors: Sequence[str],
    *,
    attempt: int,
) -> str:
    if version == LEGACY_CORRECTIVE_INFERENCE_VERSION:
        return _legacy_corrective_prompt_for_report(
            base_prompt,
            previous_output,
            validation_errors,
            attempt=attempt,
        )
    if version == PREVIOUS_CORRECTIVE_INFERENCE_VERSION:
        return _compact_corrective_prompt_for_report_v2(
            base_prompt,
            previous_output,
            validation_errors,
            attempt=attempt,
        )
    if version == EXPLICIT_CORRECTIVE_INFERENCE_VERSION:
        return _explicit_corrective_prompt_for_report_v3(
            base_prompt,
            previous_output,
            validation_errors,
            attempt=attempt,
        )
    if version == TARGETED_CORRECTIVE_INFERENCE_VERSION:
        return _targeted_corrective_prompt_for_report_v4(
            base_prompt,
            previous_output,
            validation_errors,
            attempt=attempt,
        )
    if version == CORRECTIVE_INFERENCE_VERSION:
        return corrective_prompt_for_report(
            base_prompt,
            previous_output,
            validation_errors,
            attempt=attempt,
        )
    raise ValueError("unsupported corrective inference version")


@dataclass(frozen=True)
class ClipIdentity:
    clip_id: str
    source_sha256: str
    source_size: int
    duration_seconds: float
    relative_path: str
    source_root_id: str
    source_fingerprint: tuple[int, int, int, int] | None = None


def _source_fingerprint(path: Path) -> tuple[int, int, int, int]:
    status = path.stat()
    return (
        int(status.st_dev),
        int(status.st_ino),
        int(status.st_size),
        int(status.st_mtime_ns),
    )


def _stable_ffprobe(
    path: Path,
    expected_fingerprint: tuple[int, int, int, int] | None = None,
) -> tuple[dict[str, Any], tuple[int, int, int, int]]:
    before = _source_fingerprint(path)
    if expected_fingerprint is not None and before != expected_fingerprint:
        raise RuntimeError("selected source changed before ffprobe")
    value = ffprobe(path)
    after = _source_fingerprint(path)
    if before != after:
        raise RuntimeError(f"source changed while ffprobe was reading it: {path.name}")
    return value, after


def clip_identity(
    path: Path,
    root: Path,
    duration: float | None = None,
    source_root_id: str | None = None,
    expected_fingerprint: tuple[int, int, int, int] | None = None,
) -> ClipIdentity:
    """Create a portable identity; host absolute paths never enter clip_id."""
    physical_path = path.resolve(strict=True)
    physical_root = root.resolve(strict=True)
    try:
        relative = physical_path.relative_to(physical_root).as_posix()
    except ValueError as exc:
        raise ValueError("resolved source path is outside source root") from exc
    if not physical_path.is_file() or physical_path.suffix.lower() not in VIDEO_SUFFIXES:
        raise ValueError("source path is not a supported regular video file")
    before = _source_fingerprint(physical_path)
    if expected_fingerprint is not None and before != expected_fingerprint:
        raise RuntimeError("source changed between ffprobe and identity hashing")
    source_sha = sha256_file(physical_path)
    after = _source_fingerprint(physical_path)
    if before != after:
        raise RuntimeError("source changed while SHA-256 was being calculated")
    size = after[2]
    root_id = source_root_id
    if root_id is None:
        raise ValueError("source_root_id must be resolved from the database or provided explicitly")
    if not root_id or "/" in root_id or "\\" in root_id:
        raise ValueError("source_root_id must be a stable logical name or UUID")
    identity_text = f"{root_id}\n{source_sha}\n{size}\n{relative}"
    clip_id = hashlib.sha256(identity_text.encode("utf-8")).hexdigest()
    return ClipIdentity(
        clip_id,
        source_sha,
        size,
        float(duration or 0),
        relative,
        root_id,
        after,
    )


def _validate_source_root_id(source_root_id: str) -> str:
    if not source_root_id or "/" in source_root_id or "\\" in source_root_id:
        raise ValueError("source_root_id must be a stable logical name or UUID")
    return source_root_id


def _validate_runtime_limits(
    *,
    fps: float,
    max_tokens: int,
    temperature: float,
    chunk_seconds: float,
    overlap_seconds: float,
    max_edge: int,
    max_cohort_videos: int | None = None,
    max_cohort_cache_bytes: int | None = None,
) -> None:
    if not math.isfinite(float(fps)) or fps <= 0:
        raise ValueError("fps must be a positive finite number")
    if max_tokens <= 0 or max_tokens > 4096:
        raise ValueError("max_tokens must be between 1 and 4096")
    if not math.isfinite(float(temperature)) or temperature < 0:
        raise ValueError("temperature must be a finite non-negative number")
    if not math.isfinite(float(chunk_seconds)) or chunk_seconds <= 0:
        raise ValueError("chunk_seconds must be a positive finite number")
    if (
        not math.isfinite(float(overlap_seconds))
        or overlap_seconds < 0
        or overlap_seconds >= chunk_seconds
    ):
        raise ValueError("overlap_seconds must be finite and smaller than chunk_seconds")
    if max_edge < 64 or max_edge > MAX_MODEL_INPUT_EDGE:
        raise ValueError(f"max_edge must be between 64 and {MAX_MODEL_INPUT_EDGE}")
    if max_cohort_videos is not None and max_cohort_videos <= 0:
        raise ValueError("max_cohort_videos must be positive")
    if max_cohort_cache_bytes is not None and max_cohort_cache_bytes <= 0:
        raise ValueError("max_cohort_cache_bytes must be positive")


def _resolve_source_root_id(connection: sqlite3.Connection, root: Path, explicit: str | None) -> str:
    if explicit:
        return _validate_source_root_id(explicit)
    root_path = str(root.resolve())
    row = connection.execute(
        "SELECT source_root_id FROM source_roots WHERE host_root_path=? ORDER BY created_at LIMIT 1",
        (root_path,),
    ).fetchone()
    if row is not None:
        return str(row[0])
    existing = connection.execute(
        "SELECT source_root_id,host_root_path FROM source_roots ORDER BY created_at"
    ).fetchall()
    if existing:
        raise ValueError(
            "source_root_id is required: this database already has source_roots but none match "
            f"host root {root_path!r}; pass --source-root-id to perform a controlled remap"
        )
    return str(uuid.uuid4())


def _is_reparse_entry(entry: os.DirEntry[str]) -> bool:
    try:
        attributes = getattr(
            entry.stat(follow_symlinks=False),
            "st_file_attributes",
            0,
        )
    except OSError:
        return True
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _is_appledouble_sidecar_name(name: str) -> bool:
    """Return whether a basename is a macOS AppleDouble metadata sidecar."""

    return name.startswith("._")


def _iter_video_files(root: Path) -> Iterable[Path]:
    """Yield deterministic files without following links or reparse points."""
    if _is_reparse_path(root):
        raise RuntimeError("source directory cannot be a reparse point")
    try:
        with os.scandir(root) as scanner:
            entries = sorted(scanner, key=lambda item: (item.name.casefold(), item.name))
    except OSError as exc:
        raise RuntimeError(f"cannot enumerate source directory: {root}") from exc
    for entry in entries:
        if entry.is_symlink() or _is_reparse_entry(entry):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                yield from _iter_video_files(Path(entry.path))
            elif (
                entry.is_file(follow_symlinks=False)
                and not _is_appledouble_sidecar_name(entry.name)
                and Path(entry.name).suffix.lower() in VIDEO_SUFFIXES
            ):
                yield Path(entry.path)
        except OSError:
            continue


def _discover_videos(
    root: Path,
    *,
    max_videos: int | None,
    max_discovered_videos: int,
) -> list[Path]:
    if max_videos is not None and max_videos <= 0:
        raise ValueError("max_videos must be positive")
    if max_discovered_videos <= 0:
        raise ValueError("max_discovered_videos must be positive")
    if (
        max_videos is not None
        and max_videos > max_discovered_videos
    ):
        raise ValueError(
            "max_videos cannot exceed the hard max_discovered_videos limit"
        )
    effective_limit = (
        max_videos if max_videos is not None else max_discovered_videos
    )
    videos: list[Path] = []
    iterator = iter(_iter_video_files(root))
    for path in iterator:
        videos.append(path)
        if len(videos) == effective_limit:
            if max_videos is None:
                try:
                    next(iterator)
                except StopIteration:
                    pass
                else:
                    raise ValueError(
                        "source directory exceeds the hard discovery limit of "
                        f"{max_discovered_videos} videos; pass --max-videos to "
                        "select a bounded deterministic cohort"
                    )
            break
    if not videos:
        raise ValueError("source directory contains no supported video files")
    return videos


def media_selection_id(
    relative_path: str,
    size_bytes: int,
    mtime_ns: int,
    device_id: int,
    inode: int,
) -> str:
    """Return a stable, path-portable identifier for one inventory version."""

    if (
        not isinstance(relative_path, str)
        or not relative_path
        or len(relative_path) > MAX_SELECTION_RELATIVE_PATH_CHARS
        or "\\" in relative_path
        or any(ord(character) < 32 for character in relative_path)
    ):
        raise ValueError("selection relative_path is invalid")
    relative = PurePosixPath(relative_path)
    if (
        relative.is_absolute()
        or relative.as_posix() != relative_path
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ValueError("selection relative_path is unsafe")
    if (
        isinstance(size_bytes, bool)
        or not isinstance(size_bytes, int)
        or size_bytes < 0
        or size_bytes > MAX_SELECTION_INTEGER
    ):
        raise ValueError("selection size_bytes is invalid")
    if (
        isinstance(mtime_ns, bool)
        or not isinstance(mtime_ns, int)
        or mtime_ns < 0
        or mtime_ns > MAX_SELECTION_INTEGER
    ):
        raise ValueError("selection mtime_ns is invalid")
    if (
        isinstance(device_id, bool)
        or not isinstance(device_id, int)
        or device_id < 0
        or device_id > MAX_SELECTION_INTEGER
    ):
        raise ValueError("selection device_id is invalid")
    if (
        isinstance(inode, bool)
        or not isinstance(inode, int)
        or inode < 0
        or inode > MAX_SELECTION_INTEGER
    ):
        raise ValueError("selection inode is invalid")
    identity = (
        "native-video-selection-v1\n"
        f"{relative_path}\n{device_id}\n{inode}\n{size_bytes}\n{mtime_ns}"
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _is_reparse_path(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except OSError:
        return True
    attributes = getattr(metadata, "st_file_attributes", 0)
    return path.is_symlink() or bool(
        attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _load_selection_manifest(
    manifest_path: str | Path,
    root: Path,
    *,
    max_discovered_videos: int,
    expected_sha256: str | None = None,
) -> list[tuple[Path, tuple[int, int, int, int]]]:
    """Load a bounded include-only manifest and bind it to current source stats."""

    if expected_sha256 is not None and (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(character not in "0123456789abcdef" for character in expected_sha256)
    ):
        raise ValueError("selection manifest SHA-256 is invalid")
    supplied = Path(os.path.abspath(str(Path(manifest_path).expanduser())))
    current = Path(supplied.anchor)
    for component in supplied.parts[1:]:
        current = current / component
        if os.path.lexists(current) and _is_reparse_path(current):
            raise ValueError("selection manifest cannot pass through a reparse point")
    try:
        manifest = supplied.resolve(strict=True)
        metadata = manifest.stat()
        if not manifest.is_file() or int(metadata.st_nlink) != 1:
            raise ValueError("selection manifest must be a single-link regular file")
        before = _source_fingerprint(manifest)
        if before[2] <= 0 or before[2] > MAX_SELECTION_MANIFEST_BYTES:
            raise ValueError("selection manifest size is invalid")
        raw = manifest.read_bytes()
        after = _source_fingerprint(manifest)
    except OSError as exc:
        raise ValueError("selection manifest is missing or inaccessible") from exc
    if before != after or len(raw) != before[2]:
        raise ValueError("selection manifest changed while it was read")
    if expected_sha256 is not None and not hmac.compare_digest(
        hashlib.sha256(raw).hexdigest(),
        expected_sha256,
    ):
        raise ValueError("selection manifest SHA-256 does not match the trusted selection")

    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON number: {value}")

    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f"duplicate JSON key: {key}")
            value[key] = item
        return value

    try:
        payload = json.loads(
            raw.decode("utf-8"),
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicate_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ValueError("selection manifest must be strict UTF-8 JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "artifact",
        "schema_version",
        "entries",
    }:
        raise ValueError("selection manifest structure is invalid")
    if (
        payload.get("artifact") != SELECTION_MANIFEST_ARTIFACT
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != SELECTION_MANIFEST_SCHEMA_VERSION
    ):
        raise ValueError("selection manifest identity is invalid")
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("selection manifest must select at least one video")
    if len(entries) > max_discovered_videos:
        raise ValueError("selection manifest exceeds the hard discovery limit")

    requested: dict[str, tuple[str, tuple[int, int, int, int]]] = {}
    selection_ids: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "selection_id",
            "relative_path",
            "size_bytes",
            "mtime_ns",
            "device_id",
            "inode",
        }:
            raise ValueError("selection manifest entry structure is invalid")
        selection_id = entry.get("selection_id")
        relative_path = entry.get("relative_path")
        size_bytes = entry.get("size_bytes")
        mtime_ns = entry.get("mtime_ns")
        device_id = entry.get("device_id")
        inode = entry.get("inode")
        if (
            not isinstance(selection_id, str)
            or len(selection_id) != 64
            or any(character not in "0123456789abcdef" for character in selection_id)
        ):
            raise ValueError("selection manifest contains an invalid selection_id")
        expected_id = media_selection_id(
            relative_path,
            size_bytes,
            mtime_ns,
            device_id,
            inode,
        )
        if selection_id != expected_id:
            raise ValueError("selection manifest identity does not match its source metadata")
        if relative_path in requested or selection_id in selection_ids:
            raise ValueError("selection manifest contains duplicate videos")
        requested[relative_path] = (
            selection_id,
            (device_id, inode, size_bytes, mtime_ns),
        )
        selection_ids.add(selection_id)

    # Older desktop builds admitted macOS AppleDouble metadata sidecars into
    # selection manifests solely because names such as ``._clip.MP4`` have a
    # video extension.  Keep validating every entry above so the manifest's
    # strict shape, identity and uniqueness contract remains intact, then
    # discard those known non-media entries before discovery or ffprobe.
    requested = {
        relative_path: identity
        for relative_path, identity in requested.items()
        if not _is_appledouble_sidecar_name(PurePosixPath(relative_path).name)
    }
    if not requested:
        raise ValueError("selection manifest contains no supported video files")

    discovered = _discover_videos(
        root,
        max_videos=None,
        max_discovered_videos=max_discovered_videos,
    )
    selected: list[tuple[Path, tuple[int, int, int, int]]] = []
    matched: set[str] = set()
    for path in discovered:
        try:
            relative_path = path.resolve(strict=True).relative_to(root).as_posix()
        except (OSError, ValueError) as exc:
            raise ValueError("discovered source escaped the input root") from exc
        expected = requested.get(relative_path)
        if expected is None:
            continue
        fingerprint = _source_fingerprint(path)
        current_id = media_selection_id(
            relative_path,
            fingerprint[2],
            fingerprint[3],
            fingerprint[0],
            fingerprint[1],
        )
        if expected != (current_id, fingerprint):
            raise ValueError("selected source changed after folder inspection")
        selected.append((path, fingerprint))
        matched.add(relative_path)
    if matched != set(requested):
        raise ValueError("selection manifest contains missing or unsupported videos")
    return selected


@dataclass(frozen=True)
class RuntimeConfig:
    fps: float
    max_tokens: int
    temperature: float
    thinking_mode: str
    backend_entrypoint: str
    backend_version: str
    decoder_policy: str
    python_version: str
    segment_policy: str
    chunk_seconds: float
    overlap_seconds: float
    segment_plan_sha256: str
    primary_model_id: str
    primary_model_revision: str
    review_model_id: str
    review_model_revision: str
    prompt_sha256: str
    schema_sha256: str
    model_input_max_edge: int
    review_mode: str = LEGACY_REVIEW_MODE

    def as_dict(self, *, role: str, model_id: str, model_revision: str, chunk: dict[str, Any]) -> dict[str, Any]:
        return {
            "fps": self.fps,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "thinking_mode": self.thinking_mode,
            "backend_entrypoint": self.backend_entrypoint,
            "backend_version": self.backend_version,
            "python_version": self.python_version,
            "segment_policy": self.segment_policy,
            "chunk_seconds": self.chunk_seconds,
            "overlap_seconds": self.overlap_seconds,
            "segment_plan_sha256": self.segment_plan_sha256,
            "decoder_policy": self.decoder_policy,
            "model_input_max_edge": self.model_input_max_edge,
            "review_mode": self.review_mode,
            "role": role,
            "model_id": model_id,
            "model_revision": model_revision,
            "chunk_index": chunk["chunk_index"],
            "chunk_start_seconds": chunk["start_seconds"],
            "chunk_end_seconds": chunk["end_seconds"],
        }


@dataclass(frozen=True)
class ChunkPromptContext:
    frame_ids: tuple[str, ...]
    sample_manifest: tuple[dict[str, Any], ...]
    canvas_layout: str
    canvas_per_frame: tuple[str, ...]
    canvas_version: str
    role_schema: dict[str, Any]
    role_schema_sha256: str

    def runtime_payload(self) -> dict[str, Any]:
        return {
            "sample_manifest": [dict(item) for item in self.sample_manifest],
            "canvas_layout": self.canvas_layout,
            "canvas_per_frame": list(self.canvas_per_frame),
            "canvas_layout_version": self.canvas_version,
            "role_schema_sha256": self.role_schema_sha256,
        }


def _prompt_context_from_runtime(runtime: Mapping[str, Any]) -> ChunkPromptContext:
    manifest_value = runtime.get("sample_manifest")
    if not isinstance(manifest_value, list) or not manifest_value:
        raise ValueError("sample_manifest is missing or empty")
    manifest: list[dict[str, Any]] = []
    for index, item in enumerate(manifest_value):
        if not isinstance(item, dict) or set(item) != {
            "frame_id",
            "sample_index",
            "local_seconds",
            "source_seconds",
        }:
            raise ValueError("sample_manifest item shape is invalid")
        expected_id = f"f{index:03d}"
        if item.get("frame_id") != expected_id or item.get("sample_index") != index:
            raise ValueError("sample_manifest order or identity is invalid")
        local_seconds = float(item["local_seconds"])
        source_seconds = float(item["source_seconds"])
        if not math.isfinite(local_seconds) or not math.isfinite(source_seconds):
            raise ValueError("sample_manifest contains a non-finite time")
        manifest.append(
            {
                "frame_id": expected_id,
                "sample_index": index,
                "local_seconds": local_seconds,
                "source_seconds": source_seconds,
            }
        )
    frame_ids = tuple(item["frame_id"] for item in manifest)
    canvas_layout = str(runtime.get("canvas_layout", ""))
    canvas_per_frame_value = runtime.get("canvas_per_frame")
    canvas_version = str(runtime.get("canvas_layout_version", ""))
    if canvas_layout not in {
        "full_frame",
        "portrait_insert",
        "other_matted",
        "mixed",
        "unknown",
    }:
        raise ValueError("canvas_layout is invalid")
    if (
        not isinstance(canvas_per_frame_value, list)
        or len(canvas_per_frame_value) != len(frame_ids)
        or any(
            value not in {"full_frame", "portrait_insert", "other_matted", "unknown"}
            for value in canvas_per_frame_value
        )
    ):
        raise ValueError("canvas_per_frame is invalid")
    if canvas_version != CANVAS_LAYOUT_VERSION:
        raise ValueError("canvas_layout_version is stale")
    schema = role_report_json_schema(frame_ids, canvas_layout=canvas_layout)
    schema_sha = json_sha256(schema)
    if runtime.get("role_schema_sha256") != schema_sha:
        raise ValueError("role_schema_sha256 mismatch")
    return ChunkPromptContext(
        frame_ids=frame_ids,
        sample_manifest=tuple(manifest),
        canvas_layout=canvas_layout,
        canvas_per_frame=tuple(str(value) for value in canvas_per_frame_value),
        canvas_version=canvas_version,
        role_schema=schema,
        role_schema_sha256=schema_sha,
    )


@dataclass
class ClipWorkState:
    path: Path
    identity: ClipIdentity
    attempt_id: str
    chunks: list[sqlite3.Row]
    config: RuntimeConfig
    reports: dict[tuple[str, str], dict[str, Any]]
    run_ids: dict[tuple[str, str], str]
    conflicts: list[tuple[str | None, Conflict]]
    sample_caches: dict[str, Path]
    sample_cache_errors: dict[str, str]
    sample_cache_dir: Path
    prompt_contexts: dict[str, ChunkPromptContext]
    completed_status: str | None = None


def _backend_provenance(backend: Any) -> tuple[str, str, str, str]:
    entrypoint = str(getattr(backend, "backend_entrypoint", "custom backend"))
    version = getattr(backend, "backend_version", None)
    if version is None:
        try:
            version = importlib.metadata.version("mlx-vlm")
        except importlib.metadata.PackageNotFoundError:
            version = "unknown"
    decoder_policy = str(getattr(backend, "decoder_policy", DECODER_POLICY))
    return entrypoint, str(version), decoder_policy, platform.python_version()


def _default_runtime_backend() -> Any:
    if sys.platform == "win32":
        try:
            from scripts.native_video_cuda_backend import NativeVideoCudaWorkerBackend
        except ModuleNotFoundError:
            from native_video_cuda_backend import NativeVideoCudaWorkerBackend
        return NativeVideoCudaWorkerBackend()
    return NativeVideoWorkerBackend()


def _named_runtime_backend(name: str) -> Any:
    if name == "cuda":
        try:
            from scripts.native_video_cuda_backend import NativeVideoCudaWorkerBackend
        except ModuleNotFoundError:
            from native_video_cuda_backend import NativeVideoCudaWorkerBackend
        return NativeVideoCudaWorkerBackend()
    if name == "mlx":
        return NativeVideoWorkerBackend()
    raise ValueError(f"unsupported backend: {name}")


def _failed_result(error: Exception) -> BackendResult:
    return BackendResult(stdout="", stderr=str(error), returncode=1, wall_time_ms=0)


def _backend_failure_detail(result: BackendResult) -> str:
    detail = str(result.stderr or "").strip()
    lowered = detail.lower()
    if (
        "out of memory" in lowered
        or "torch.outofmemoryerror" in lowered
        or "cuda error" in lowered
    ):
        return "inference_oom: " + detail
    return f"backend return code {result.returncode}: {detail}"


def _insert_run(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    chunk_id: str,
    chunk: dict[str, Any],
    role: str,
    model_id: str,
    revision: str,
    prompt: str,
    runtime: dict[str, Any],
    result: BackendResult,
    parsed: dict[str, Any] | None,
    status: str,
    error: str | None,
) -> str:
    run_id = str(uuid.uuid4())
    now = utc_now()
    raw = json.dumps({
        "stdout": result.stdout,
        "stderr": result.stderr,
        "returncode": result.returncode,
        "sample_count": getattr(result, "sample_count", None),
        "sample_times": list(getattr(result, "sample_times", ()) or ()),
        "sample_fps": getattr(result, "sample_fps", None),
        "sample_plan_sha256": getattr(result, "sample_plan_sha256", None),
        "sample_width": getattr(result, "sample_width", None),
        "sample_height": getattr(result, "sample_height", None),
        "sample_pixels_sha256": getattr(result, "sample_pixels_sha256", None),
        "decoder": getattr(result, "decoder", None),
        "ffmpeg_argv": _portable_ffmpeg_argv(getattr(result, "ffmpeg_argv", ()) or (), identity.relative_path),
        "decode_ms": getattr(result, "decode_ms", None),
        "preprocess_ms": getattr(result, "preprocess_ms", None),
        "generate_ms": getattr(result, "generate_ms", None),
        "output_tokens": getattr(result, "output_tokens", None),
        "peak_vram_mb": getattr(result, "peak_vram_mb", None),
        "gpu_utilization_percent": getattr(result, "gpu_utilization_percent", None),
        "model_load_count": getattr(result, "model_load_count", None),
    }, ensure_ascii=False)
    connection.execute(
        """INSERT INTO native_video_runs(
            run_id,attempt_id,chunk_id,clip_id,role,source_sha256,source_size,source_duration,relative_path,
            source_root_id,model_id,model_revision,backend_name,backend_entrypoint,backend_version,python_version,
            prompt_sha256,schema_sha256,segment_plan_sha256,runtime_config_json,started_at,finished_at,wall_time_ms,
            raw_output_json,parsed_output_json,sample_count,sample_times_json,sample_fps,sample_plan_sha256,
            sample_width,sample_height,sample_pixels_sha256,decode_ms,preprocess_ms,generate_ms,output_tokens,
            peak_vram_mb,gpu_utilization_percent,model_load_count,status,error_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id, attempt_id, chunk_id, identity.clip_id, role, identity.source_sha256, identity.source_size,
            identity.duration_seconds, identity.relative_path, identity.source_root_id, model_id, revision,
            runtime["backend_name"], runtime["backend_entrypoint"], runtime["backend_version"], runtime["python_version"],
            hashlib.sha256(prompt.encode("utf-8")).hexdigest(), runtime["schema_sha256"], runtime["segment_plan_sha256"],
            canonical_json(runtime["config"]), now, now, int(result.wall_time_ms), raw,
            json.dumps(parsed, ensure_ascii=False) if parsed is not None else None,
            getattr(result, "sample_count", None),
            json.dumps(list(getattr(result, "sample_times", ()) or ()), ensure_ascii=False),
            getattr(result, "sample_fps", None), getattr(result, "sample_plan_sha256", None),
            getattr(result, "sample_width", None), getattr(result, "sample_height", None),
            getattr(result, "sample_pixels_sha256", None),
            getattr(result, "decode_ms", None),
            getattr(result, "preprocess_ms", None),
            getattr(result, "generate_ms", None),
            getattr(result, "output_tokens", None),
            getattr(result, "peak_vram_mb", None),
            getattr(result, "gpu_utilization_percent", None),
            getattr(result, "model_load_count", None),
            status,
            json.dumps({"error": error}, ensure_ascii=False) if error else None,
        ),
    )
    return run_id


def _is_absolute_path_text(value: str) -> bool:
    try:
        return (
            PureWindowsPath(value).is_absolute()
            or PurePosixPath(value).is_absolute()
        )
    except (OSError, ValueError):
        return False


def _portable_ffmpeg_argv(argv: Iterable[Any], relative_path: str) -> list[str]:
    portable: list[str] = []
    placeholder = "{source_root}/" + relative_path.replace("\\", "/")
    for index, value in enumerate(argv):
        text = str(value)
        if _is_absolute_path_text(text):
            windows = PureWindowsPath(text)
            posix = PurePosixPath(text)
            leaf = windows.name if windows.is_absolute() else posix.name
            if index == 0 and leaf.casefold() in {
                "ffmpeg",
                "ffmpeg.exe",
                "ffprobe",
                "ffprobe.exe",
            }:
                portable.append(leaf)
            else:
                portable.append(placeholder)
            continue
        portable.append(text)
    return portable


def _attempt_run_count(connection: sqlite3.Connection, attempt_id: str) -> int:
    return int(connection.execute("SELECT COUNT(*) FROM native_video_runs WHERE attempt_id=?", (attempt_id,)).fetchone()[0])


def _run_id_for_role(chunk: sqlite3.Row, role: str) -> str | None:
    column = {
        "generator": "generator_run_id",
        "blind_reviewer": "reviewer_run_id",
        "adjudicator": "adjudicator_run_id",
    }[role]
    value = chunk[column]
    return str(value) if value else None


def _attempt_review_mode(
    connection: sqlite3.Connection,
    attempt: sqlite3.Row,
    chunks: Sequence[sqlite3.Row] = (),
) -> str:
    """Infer the persisted mode without adding a database column.

    Runtime metadata is attached to each model run.  A pre-mode database has
    no such key and intentionally maps to the historical three-role behavior.
    """

    for chunk in chunks:
        for role in ROLE_ORDER:
            run_id = _run_id_for_role(chunk, role)
            if not run_id:
                continue
            row = connection.execute(
                "SELECT runtime_config_json FROM native_video_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if row is None:
                continue
            try:
                runtime = strict_json_loads(row[0] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            return _runtime_review_mode(runtime)
    # Some callers pass the joined report/attempt row before loading chunks.
    for name in ("current_generator_run_id", "current_reviewer_run_id", "current_adjudicator_run_id"):
        try:
            run_id = attempt[name]
        except (IndexError, KeyError):
            run_id = None
        if not run_id:
            continue
        row = connection.execute(
            "SELECT runtime_config_json FROM native_video_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            continue
        try:
            runtime = strict_json_loads(row[0] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        return _runtime_review_mode(runtime)
    return LEGACY_REVIEW_MODE


def _attempt_parsed_outputs_sha256(connection: sqlite3.Connection, attempt_id: str) -> str:
    rows = connection.execute(
        """
        SELECT run_id,chunk_id,role,parsed_output_json
        FROM native_video_runs
        WHERE attempt_id=? AND parsed_output_json IS NOT NULL
        ORDER BY run_id
        """,
        (attempt_id,),
    ).fetchall()
    payload = [
        {
            "run_id": row[0],
            "chunk_id": row[1],
            "role": row[2],
            "parsed_output_json": row[3],
        }
        for row in rows
    ]
    return json_sha256(payload)


def _current_pointer_parsed_outputs_sha256(connection: sqlite3.Connection, chunks: list[sqlite3.Row]) -> str:
    payload: list[dict[str, Any]] = []
    for chunk in chunks:
        for role in ROLE_ORDER:
            run_id = _run_id_for_role(chunk, role)
            row = connection.execute(
                """
                SELECT run_id,chunk_id,role,parsed_output_json
                FROM native_video_runs
                WHERE run_id=?
                """,
                (run_id,),
            ).fetchone() if run_id else None
            payload.append({
                "chunk_id": str(chunk["chunk_id"]),
                "chunk_index": int(chunk["chunk_index"]),
                "role": role,
                "run_id": run_id,
                "parsed_output_json": row["parsed_output_json"] if row is not None else None,
            })
    return json_sha256(payload)


def _backend_generation_identity(backend_version: str) -> dict[str, Any]:
    try:
        payload = json.loads(backend_version)
    except (TypeError, json.JSONDecodeError):
        return {"raw_backend_version": str(backend_version)}
    if not isinstance(payload, dict):
        return {"raw_backend_version": str(backend_version)}
    keys = (
        "torch",
        "transformers",
        "bitsandbytes",
        "lm-format-enforcer",
        "quantization",
        "qwen_video_max_pixels",
        "decoder_policy",
    )
    identity = {key: payload.get(key) for key in keys if key in payload}
    if "decoder_policy" in identity:
        identity["decoder_policy"] = _decoder_generation_semantics(
            identity["decoder_policy"]
        )
    return identity


def _decoder_generation_semantics(decoder_policy: Any) -> str:
    policy = str(decoder_policy)
    return DECODER_GENERATION_SEMANTICS.get(policy, f"unrecognized:{policy}")


def _runtime_generation_profile(runtime: dict[str, Any], backend_version: str) -> dict[str, Any]:
    return {
        "review_mode": _runtime_review_mode(runtime),
        "fps": float(runtime.get("fps")) if runtime.get("fps") is not None else None,
        "max_tokens": int(runtime.get("max_tokens")) if runtime.get("max_tokens") is not None else None,
        "temperature": float(runtime.get("temperature")) if runtime.get("temperature") is not None else None,
        "thinking_mode": runtime.get("thinking_mode"),
        "segment_policy": runtime.get("segment_policy"),
        "chunk_seconds": float(runtime.get("chunk_seconds")) if runtime.get("chunk_seconds") is not None else None,
        "overlap_seconds": float(runtime.get("overlap_seconds")) if runtime.get("overlap_seconds") is not None else None,
        "segment_plan_sha256": runtime.get("segment_plan_sha256"),
        "decoder_policy": _decoder_generation_semantics(
            runtime.get("decoder_policy")
        ),
        "model_input_max_edge": int(runtime.get("model_input_max_edge")) if runtime.get("model_input_max_edge") is not None else None,
        "model_id": runtime.get("model_id"),
        "model_revision": runtime.get("model_revision"),
        "chunk_index": (
            int(runtime.get("chunk_index"))
            if runtime.get("chunk_index") is not None
            else None
        ),
        "chunk_start_seconds": (
            float(runtime.get("chunk_start_seconds"))
            if runtime.get("chunk_start_seconds") is not None
            else None
        ),
        "chunk_end_seconds": (
            float(runtime.get("chunk_end_seconds"))
            if runtime.get("chunk_end_seconds") is not None
            else None
        ),
        "backend_entrypoint": runtime.get("backend_entrypoint"),
        "backend_generation": _backend_generation_identity(backend_version),
        "sample_cache_policy": "decode-once-rgb24-npy-hash-v2",
    }


def _config_generation_profile(
    config: RuntimeConfig,
    *,
    role: str,
    model_id: str,
    model_revision: str,
    chunk: sqlite3.Row,
) -> dict[str, Any]:
    return {
        "review_mode": config.review_mode,
        "fps": config.fps,
        "max_tokens": config.max_tokens,
        "temperature": config.temperature,
        "thinking_mode": config.thinking_mode,
        "segment_policy": config.segment_policy,
        "chunk_seconds": config.chunk_seconds,
        "overlap_seconds": config.overlap_seconds,
        "segment_plan_sha256": config.segment_plan_sha256,
        "decoder_policy": _decoder_generation_semantics(
            config.decoder_policy
        ),
        "model_input_max_edge": config.model_input_max_edge,
        "model_id": model_id,
        "model_revision": model_revision,
        "chunk_index": int(chunk["chunk_index"]),
        "chunk_start_seconds": float(chunk["start_seconds"]),
        "chunk_end_seconds": float(chunk["end_seconds"]),
        "backend_entrypoint": config.backend_entrypoint,
        "backend_generation": _backend_generation_identity(config.backend_version),
        "sample_cache_policy": "decode-once-rgb24-npy-hash-v2",
    }


def _generation_prompt_compatible(stored_prompt_sha256: str, current_prompt_sha256: str) -> bool:
    if stored_prompt_sha256 == current_prompt_sha256:
        return True
    return LEGACY_GENERATION_PROMPT_COMPATIBILITY.get(stored_prompt_sha256) == current_prompt_sha256


def _source_identity_payload(identity: ClipIdentity) -> dict[str, Any]:
    return {
        "clip_id": identity.clip_id,
        "source_sha256": identity.source_sha256,
        "source_size": identity.source_size,
        "source_duration": round(identity.duration_seconds, 6),
        "relative_path": identity.relative_path,
        "source_root_id": identity.source_root_id,
    }


def _conflict_fingerprint(conflicts: list[tuple[str | None, Conflict]]) -> str:
    return json_sha256([
        {
            "chunk_id": chunk_id,
            "kind": conflict.kind,
            "field": conflict.field,
            "detail": conflict.detail,
        }
        for chunk_id, conflict in conflicts
    ])


def _stored_conflicts(connection: sqlite3.Connection, attempt_id: str) -> list[tuple[str | None, Conflict]]:
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        """
        SELECT chunk_id,kind,field,detail
        FROM native_video_conflicts
        WHERE attempt_id=?
        ORDER BY conflict_index
        """,
        (attempt_id,),
    ).fetchall()
    return [
        (str(row["chunk_id"]) if row["chunk_id"] is not None else None, Conflict(row["kind"], row["field"], row["detail"]))
        for row in rows
    ]


def _record_policy_application(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    status_before: str | None,
    status_after: str,
    run_count_before: int,
    run_count_after: int,
    parsed_outputs_sha256_before: str,
    parsed_outputs_sha256_after: str,
    final_report: dict[str, Any] | None,
    conflicts: list[tuple[str | None, Conflict]],
    application_kind: str,
    update_attempt: bool,
) -> None:
    attempt = connection.execute(
        "SELECT prompt_sha256,schema_sha256 FROM native_video_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    generation_prompt_sha256 = str(attempt[0]) if attempt else ""
    generation_schema_sha256 = str(attempt[1]) if attempt else ""
    chunks = _load_chunks(connection, attempt_id)
    current_pointer_sha = _current_pointer_parsed_outputs_sha256(connection, chunks)
    current_attempt = _load_attempt(connection, attempt_id)
    _, _, _, current_final_report = _recompute_current_review(
        connection,
        current_attempt,
        chunks,
    )
    published_final_report_sha = (
        json_sha256(final_report) if final_report is not None else None
    )
    current_final_report_sha = (
        json_sha256(current_final_report)
        if current_final_report is not None
        else None
    )
    validation = {
        "hard_conflicts": sum(1 for _, conflict in conflicts if conflict.kind == "hard"),
        "soft_conflicts": sum(1 for _, conflict in conflicts if conflict.kind == "soft"),
        "provenance_conflicts": sum(1 for _, conflict in conflicts if conflict.kind == "provenance"),
        "conflict_fingerprint_sha256": _conflict_fingerprint(conflicts),
        "current_pointer_parsed_outputs_sha256": current_pointer_sha,
        "generation_compatibility_version": GENERATION_COMPATIBILITY_VERSION,
        "policy_application_integrity_version": POLICY_APPLICATION_INTEGRITY_VERSION,
        "source_identity_sha256": json_sha256(_source_identity_payload(identity)),
        "published_final_report_sha256": published_final_report_sha,
        "current_adjudicator_report_sha256": current_final_report_sha,
        "final_report_matches_current_adjudicators": (
            published_final_report_sha == current_final_report_sha
        ),
        "status_after": status_after,
        "update_attempt": update_attempt,
    }
    connection.execute(
        """
        INSERT INTO native_video_policy_applications(
            application_id,clip_id,attempt_id,source_sha256,relative_path,review_policy_sha256,
            contract_schema_version,conflict_policy_version,generation_prompt_sha256,generation_schema_sha256,
            status_before,status_after,model_run_count_before,model_run_count_after,
            parsed_outputs_sha256_before,parsed_outputs_sha256_after,validation_json,application_kind,applied_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            str(uuid.uuid4()),
            identity.clip_id,
            attempt_id,
            identity.source_sha256,
            identity.relative_path,
            review_policy_sha256(),
            SCHEMA_VERSION,
            CONFLICT_POLICY_VERSION,
            generation_prompt_sha256,
            generation_schema_sha256,
            status_before,
            status_after,
            run_count_before,
            run_count_after,
            current_pointer_sha,
            current_pointer_sha,
            json.dumps(validation, ensure_ascii=False, sort_keys=True),
            application_kind,
            utc_now(),
        ),
    )


def _upsert_root(connection: sqlite3.Connection, *, identity: ClipIdentity, root: Path) -> None:
    now = utc_now()
    connection.execute(
        """INSERT INTO source_roots(source_root_id,logical_name,host_root_path,created_at,updated_at)
           VALUES(?,?,?,?,?)
           ON CONFLICT(source_root_id) DO UPDATE SET host_root_path=excluded.host_root_path, updated_at=excluded.updated_at""",
        (identity.source_root_id, identity.source_root_id, str(root.absolute()), now, now),
    )


def _create_attempt(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    plan: list[dict[str, Any]],
    runtime_config: RuntimeConfig,
) -> tuple[str, dict[int, str]]:
    attempt_id = str(uuid.uuid4())
    now = utc_now()
    connection.execute(
        """INSERT INTO native_video_attempts(
            attempt_id,clip_id,source_sha256,source_size,source_duration,relative_path,source_root_id,
            segment_policy,segment_plan_json,segment_plan_sha256,fps,max_tokens,temperature,thinking_mode,
            backend_entrypoint,backend_version,python_version,primary_model_id,primary_model_revision,
            review_model_id,review_model_revision,prompt_sha256,schema_sha256,status,created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            attempt_id, identity.clip_id, identity.source_sha256, identity.source_size, identity.duration_seconds,
            identity.relative_path, identity.source_root_id, runtime_config.segment_policy, canonical_json(plan),
            runtime_config.segment_plan_sha256, runtime_config.fps, runtime_config.max_tokens, runtime_config.temperature,
            runtime_config.thinking_mode, runtime_config.backend_entrypoint, runtime_config.backend_version,
            runtime_config.python_version, runtime_config.primary_model_id, runtime_config.primary_model_revision,
            runtime_config.review_model_id, runtime_config.review_model_revision, runtime_config.prompt_sha256,
            runtime_config.schema_sha256, "pending", now, now,
        ),
    )
    chunk_ids: dict[int, str] = {}
    for chunk in plan:
        chunk_id = str(uuid.uuid4())
        chunk_ids[int(chunk["chunk_index"])] = chunk_id
        connection.execute(
            """INSERT INTO native_video_chunks(
                chunk_id,attempt_id,clip_id,chunk_index,start_seconds,end_seconds,overlap_before_seconds,
                overlap_after_seconds,plan_json,plan_sha256,status
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                chunk_id, attempt_id, identity.clip_id, chunk["chunk_index"], chunk["start_seconds"], chunk["end_seconds"],
                chunk["overlap_before_seconds"], chunk["overlap_after_seconds"], canonical_json(chunk),
                runtime_config.segment_plan_sha256, "pending",
            ),
        )
    return attempt_id, chunk_ids


def _attempt_matches(row: sqlite3.Row, identity: ClipIdentity, config: RuntimeConfig) -> bool:
    try:
        return (
            row["source_sha256"] == identity.source_sha256
            and int(row["source_size"]) == identity.source_size
            and abs(float(row["source_duration"]) - identity.duration_seconds) <= 1e-5
            and row["relative_path"] == identity.relative_path
            and row["source_root_id"] == identity.source_root_id
            and row["segment_plan_sha256"] == config.segment_plan_sha256
            and float(row["fps"]) == config.fps
            and int(row["max_tokens"]) == config.max_tokens
            and float(row["temperature"]) == config.temperature
            and row["thinking_mode"] == config.thinking_mode
            and row["backend_entrypoint"] == config.backend_entrypoint
            and row["backend_version"] == config.backend_version
            and row["python_version"] == config.python_version
            and row["primary_model_id"] == config.primary_model_id
            and row["primary_model_revision"] == config.primary_model_revision
            and row["review_model_id"] == config.review_model_id
            and row["review_model_revision"] == config.review_model_revision
            # Partial attempts follow the same explicit prompt compatibility
            # policy as completed cached generations.
            and _generation_prompt_compatible(
                str(row["prompt_sha256"]),
                config.prompt_sha256,
            )
            and row["schema_sha256"] == config.schema_sha256
        )
    except (TypeError, ValueError):
        return False


def _role_model_for_attempt(attempt: sqlite3.Row, role: str) -> tuple[str, str]:
    if role == "generator":
        return str(attempt["primary_model_id"]), str(attempt["primary_model_revision"])
    return str(attempt["review_model_id"]), str(attempt["review_model_revision"])


def _current_generation_profile_errors(
    connection: sqlite3.Connection,
    attempt: sqlite3.Row,
    chunks: list[sqlite3.Row],
    config: RuntimeConfig,
    *,
    require_complete: bool = True,
) -> list[str]:
    errors: list[str] = []
    review_mode = config.review_mode
    expected_roles = _base_roles_for_review_mode(review_mode)
    for chunk in chunks:
        roles = list(expected_roles)
        adjudicator_run_id = _run_id_for_role(chunk, "adjudicator")
        if review_mode in {"fast", "standard"} and adjudicator_run_id:
            errors.append(
                f"chunk {chunk['chunk_index']} adjudicator: unexpected run pointer for {review_mode} mode"
            )
        if review_mode == "legacy_full" or adjudicator_run_id:
            roles.append("adjudicator")
        for role in roles:
            run_id = _run_id_for_role(chunk, role)
            if not run_id:
                if require_complete:
                    errors.append(f"chunk {chunk['chunk_index']} {role}: missing run pointer")
                continue
            row = connection.execute(
                """
                SELECT model_id,model_revision,backend_entrypoint,backend_version,runtime_config_json
                FROM native_video_runs
                WHERE run_id=?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                errors.append(f"chunk {chunk['chunk_index']} {role}: run {run_id} is missing")
                continue
            try:
                runtime = strict_json_loads(row["runtime_config_json"] or "{}")
                if not isinstance(runtime, dict):
                    raise TypeError("runtime_config_json must be an object")
                actual = _runtime_generation_profile(
                    runtime,
                    str(row["backend_version"]),
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                errors.append(f"chunk {chunk['chunk_index']} {role}: runtime_config_json is invalid")
                continue
            stored_mode = _runtime_review_mode(runtime)
            if stored_mode != review_mode:
                errors.append(
                    f"chunk {chunk['chunk_index']} {role}: review mode mismatch "
                    f"({stored_mode!r} != {review_mode!r})"
                )
                continue
            model_id, revision = _role_model_for_attempt(attempt, role)
            expected = _config_generation_profile(
                config,
                role=role,
                model_id=model_id,
                model_revision=revision,
                chunk=chunk,
            )
            if actual != expected:
                errors.append(f"chunk {chunk['chunk_index']} {role}: generation profile mismatch")
    return errors


def _attempt_generation_matches(connection: sqlite3.Connection, row: sqlite3.Row, identity: ClipIdentity, config: RuntimeConfig) -> bool:
    """Match immutable generation inputs while allowing later review-policy upgrades."""
    try:
        matches = (
            row["source_sha256"] == identity.source_sha256
            and int(row["source_size"]) == identity.source_size
            and abs(float(row["source_duration"]) - identity.duration_seconds) <= 1e-5
            and row["relative_path"] == identity.relative_path
            and row["source_root_id"] == identity.source_root_id
            and row["segment_plan_sha256"] == config.segment_plan_sha256
            and float(row["fps"]) == config.fps
            and int(row["max_tokens"]) == config.max_tokens
            and float(row["temperature"]) == config.temperature
            and row["thinking_mode"] == config.thinking_mode
            and row["primary_model_id"] == config.primary_model_id
            and row["primary_model_revision"] == config.primary_model_revision
            and row["review_model_id"] == config.review_model_id
            and row["review_model_revision"] == config.review_model_revision
            and _generation_prompt_compatible(
                str(row["prompt_sha256"]),
                config.prompt_sha256,
            )
            and str(row["schema_sha256"]) == config.schema_sha256
        )
    except (TypeError, ValueError):
        matches = False
    if not matches:
        return False
    chunks = _load_chunks(connection, row["attempt_id"])
    return (
        not _attempt_chunk_plan_errors(row, chunks)
        and not _current_generation_profile_errors(
            connection,
            row,
            chunks,
            config,
        )
    )


def _find_resume_attempt(connection: sqlite3.Connection, identity: ClipIdentity, config: RuntimeConfig) -> sqlite3.Row | None:
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "SELECT * FROM native_video_attempts WHERE clip_id=? ORDER BY created_at DESC",
        (identity.clip_id,),
    ).fetchall()
    for row in rows:
        if (
            _attempt_matches(row, identity, config)
            and not _attempt_chunk_plan_errors(
                row,
                _load_chunks(connection, row["attempt_id"]),
            )
            and not _current_generation_profile_errors(
                connection,
                row,
                _load_chunks(connection, row["attempt_id"]),
                config,
                require_complete=False,
            )
        ):
            return row
    return None


def _find_generation_attempt(connection: sqlite3.Connection, identity: ClipIdentity, config: RuntimeConfig) -> sqlite3.Row | None:
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "SELECT * FROM native_video_attempts WHERE clip_id=? ORDER BY created_at DESC",
        (identity.clip_id,),
    ).fetchall()
    for row in rows:
        if _attempt_generation_matches(connection, row, identity, config):
            return row
    return None


def _attempt_chunk_plan_errors(
    attempt: sqlite3.Row,
    chunks: list[sqlite3.Row],
) -> list[str]:
    errors: list[str] = []
    try:
        plan = strict_json_loads(attempt["segment_plan_json"])
        if not isinstance(plan, list):
            raise TypeError("segment_plan_json must be an array")
        validate_chunk_plan(plan, float(attempt["source_duration"]))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return [f"attempt segment plan is invalid: {type(exc).__name__}: {exc}"]
    if json_sha256(plan) != str(attempt["segment_plan_sha256"]):
        errors.append("attempt segment_plan_sha256 does not match segment_plan_json")
    if len(plan) != len(chunks):
        errors.append(
            f"attempt chunk count mismatch ({len(chunks)} rows != {len(plan)} planned)"
        )
    for index, (expected, chunk) in enumerate(zip(plan, chunks)):
        checks = {
            "attempt_id": attempt["attempt_id"],
            "clip_id": attempt["clip_id"],
            "chunk_index": expected.get("chunk_index"),
            "plan_sha256": attempt["segment_plan_sha256"],
        }
        for field, expected_value in checks.items():
            if str(chunk[field]) != str(expected_value):
                errors.append(
                    f"chunk {index} {field} mismatch "
                    f"({chunk[field]!r} != {expected_value!r})"
                )
        numeric_checks = {
            "start_seconds": expected.get("start_seconds"),
            "end_seconds": expected.get("end_seconds"),
            "overlap_before_seconds": expected.get("overlap_before_seconds"),
            "overlap_after_seconds": expected.get("overlap_after_seconds"),
        }
        for field, expected_value in numeric_checks.items():
            try:
                if abs(float(chunk[field]) - float(expected_value)) > 1e-6:
                    errors.append(
                        f"chunk {index} {field} does not match segment plan"
                    )
            except (TypeError, ValueError):
                errors.append(f"chunk {index} {field} is not numeric")
        try:
            chunk_plan = strict_json_loads(chunk["plan_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(f"chunk {index} plan_json is invalid")
        else:
            if chunk_plan != expected:
                errors.append(f"chunk {index} plan_json does not match attempt plan")
    return errors


def _current_report_for_prompt(
    connection: sqlite3.Connection,
    run_id: str | None,
) -> dict[str, Any] | None:
    if not run_id:
        return None
    row = connection.execute(
        "SELECT parsed_output_json,status FROM native_video_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None or row["status"] != "parsed" or not row["parsed_output_json"]:
        return None
    try:
        value = strict_json_loads(row["parsed_output_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _expected_base_prompt_for_role(
    connection: sqlite3.Connection,
    chunk: sqlite3.Row,
    role: str,
    duration: float,
    context: ChunkPromptContext,
) -> str:
    if role != "adjudicator":
        return prompt_for_report(
            duration,
            sample_manifest=context.sample_manifest,
            canvas_layout=context.canvas_layout,
            canvas_version=context.canvas_version,
            role=role,
            global_start=float(chunk["start_seconds"]),
            global_end=float(chunk["end_seconds"]),
        )
    generator = _current_report_for_prompt(connection, chunk["generator_run_id"])
    reviewer = _current_report_for_prompt(connection, chunk["reviewer_run_id"])
    if generator is None or reviewer is None:
        raise ValueError("adjudicator base prompt inputs are missing")
    conflicts = compare_reports(
        generator,
        reviewer,
        "same-source",
        "same-source",
    )
    return prompt_for_adjudication(
        duration,
        generator,
        reviewer,
        conflicts,
        sample_manifest=context.sample_manifest,
        canvas_layout=context.canvas_layout,
        canvas_version=context.canvas_version,
        global_start=float(chunk["start_seconds"]),
        global_end=float(chunk["end_seconds"]),
    )


def _prompt_identity_errors(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    run_id: str,
    role: str,
    chunk_index: int,
    base_prompt: str,
    runtime: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    base_sha = hashlib.sha256(base_prompt.encode("utf-8")).hexdigest()
    correction = runtime.get("corrective_inference")
    if correction is None:
        if str(row["prompt_sha256"]) != base_sha:
            errors.append(f"chunk {chunk_index}: {role} exact prompt identity mismatch")
        return errors
    if not isinstance(correction, dict):
        return [f"chunk {chunk_index}: {role} corrective provenance is invalid"]
    expected_keys = {
        "version",
        "attempt",
        "previous_run_id",
        "base_prompt_sha256",
        "validation_errors",
        "previous_output_sha256",
    }
    if set(correction) != expected_keys:
        errors.append(f"chunk {chunk_index}: {role} corrective provenance keys are invalid")
        return errors
    correction_version = correction.get("version")
    if correction_version not in {
        CORRECTIVE_INFERENCE_VERSION,
        TARGETED_CORRECTIVE_INFERENCE_VERSION,
        EXPLICIT_CORRECTIVE_INFERENCE_VERSION,
        PREVIOUS_CORRECTIVE_INFERENCE_VERSION,
        LEGACY_CORRECTIVE_INFERENCE_VERSION,
    }:
        errors.append(f"chunk {chunk_index}: {role} corrective provenance version mismatch")
    try:
        attempt = int(correction.get("attempt"))
    except (TypeError, ValueError):
        attempt = 0
    if not 1 <= attempt <= MAX_CORRECTIVE_INFERENCE_ATTEMPTS:
        errors.append(f"chunk {chunk_index}: {role} corrective attempt is out of range")
    if correction.get("base_prompt_sha256") != base_sha:
        errors.append(f"chunk {chunk_index}: {role} corrective base prompt identity mismatch")
    validation_errors = correction.get("validation_errors")
    if (
        not isinstance(validation_errors, list)
        or not validation_errors
        or any(not isinstance(item, str) or not item.strip() for item in validation_errors)
    ):
        errors.append(f"chunk {chunk_index}: {role} corrective validation errors are invalid")
        validation_errors = []
    previous_run_id = correction.get("previous_run_id")
    if not isinstance(previous_run_id, str) or not previous_run_id:
        errors.append(f"chunk {chunk_index}: {role} corrective predecessor is invalid")
        return errors
    previous = connection.execute(
        """
        SELECT run_id,attempt_id,chunk_id,clip_id,role,status,raw_output_json,
               parsed_output_json,runtime_config_json,model_id,model_revision,
               source_sha256,source_size,source_duration,relative_path,source_root_id,
               segment_plan_sha256,prompt_sha256
        FROM native_video_runs WHERE run_id=?
        """,
        (previous_run_id,),
    ).fetchone()
    if previous is None:
        errors.append(f"chunk {chunk_index}: {role} corrective predecessor is missing")
        return errors
    for field, expected in {
        "attempt_id": row["attempt_id"],
        "chunk_id": row["chunk_id"],
        "clip_id": row["clip_id"],
        "role": role,
        "model_id": row["model_id"],
        "model_revision": row["model_revision"],
        "source_sha256": row["source_sha256"],
        "source_size": row["source_size"],
        "source_duration": row["source_duration"],
        "relative_path": row["relative_path"],
        "source_root_id": row["source_root_id"],
        "segment_plan_sha256": row["segment_plan_sha256"],
    }.items():
        if field == "source_duration":
            try:
                mismatch = abs(float(previous[field]) - float(expected)) > 1e-5
            except (TypeError, ValueError):
                mismatch = True
        else:
            mismatch = str(previous[field]) != str(expected)
        if mismatch:
            errors.append(f"chunk {chunk_index}: {role} corrective predecessor {field} mismatch")
    if previous["status"] != "failed" or previous["parsed_output_json"] is not None:
        errors.append(f"chunk {chunk_index}: {role} corrective predecessor is not a failed unparsed run")
    try:
        previous_runtime = strict_json_loads(previous["runtime_config_json"] or "{}")
        if not isinstance(previous_runtime, dict):
            raise TypeError("runtime config must be an object")
        previous_correction = previous_runtime.get("corrective_inference")
    except (TypeError, ValueError, json.JSONDecodeError):
        previous_correction = None
    expected_attempt = 1
    if isinstance(previous_correction, dict):
        try:
            expected_attempt = int(previous_correction.get("attempt")) + 1
        except (TypeError, ValueError):
            expected_attempt = 0
        previous_correction_version = previous_correction.get("version")
        if previous_correction_version not in {
            CORRECTIVE_INFERENCE_VERSION,
            TARGETED_CORRECTIVE_INFERENCE_VERSION,
            EXPLICIT_CORRECTIVE_INFERENCE_VERSION,
            PREVIOUS_CORRECTIVE_INFERENCE_VERSION,
            LEGACY_CORRECTIVE_INFERENCE_VERSION,
        }:
            errors.append(f"chunk {chunk_index}: {role} corrective predecessor version mismatch")
        if previous_correction.get("base_prompt_sha256") != base_sha:
            errors.append(f"chunk {chunk_index}: {role} corrective predecessor base prompt identity mismatch")
    if attempt != expected_attempt:
        errors.append(f"chunk {chunk_index}: {role} corrective attempt chain mismatch")
    if previous_correction is None:
        if str(previous["prompt_sha256"]) != base_sha:
            errors.append(f"chunk {chunk_index}: {role} initial predecessor prompt identity mismatch")
    else:
        try:
            previous_attempt = int(previous_correction.get("attempt"))
            previous_errors = previous_correction.get("validation_errors")
            previous_previous_id = previous_correction.get("previous_run_id")
            if not 1 <= previous_attempt < attempt:
                raise ValueError("previous corrective attempt is invalid")
            if (
                not isinstance(previous_errors, list)
                or not previous_errors
                or any(not isinstance(item, str) or not item.strip() for item in previous_errors)
                or not isinstance(previous_previous_id, str)
                or not previous_previous_id
            ):
                raise ValueError("previous corrective metadata is invalid")
            previous_previous = connection.execute(
                "SELECT prompt_sha256,raw_output_json,status,parsed_output_json FROM native_video_runs WHERE run_id=?",
                (previous_previous_id,),
            ).fetchone()
            if previous_previous is None:
                raise ValueError("previous corrective predecessor is missing")
            if previous_previous["status"] != "failed" or previous_previous["parsed_output_json"] is not None:
                raise ValueError("previous corrective predecessor is not an unparsed failure")
            previous_previous_raw = strict_json_loads(previous_previous["raw_output_json"] or "{}")
            if not isinstance(previous_previous_raw, dict) or not isinstance(previous_previous_raw.get("stdout"), str):
                raise ValueError("previous corrective predecessor raw output is invalid")
            expected_previous_prompt = _corrective_prompt_for_version(
                str(previous_correction.get("version")),
                base_prompt,
                str(previous_previous_raw["stdout"]),
                previous_errors,
                attempt=previous_attempt,
            )
            if str(previous["prompt_sha256"]) != hashlib.sha256(expected_previous_prompt.encode("utf-8")).hexdigest():
                errors.append(f"chunk {chunk_index}: {role} corrective predecessor prompt identity mismatch")
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(f"chunk {chunk_index}: {role} corrective predecessor prompt provenance is invalid")
    try:
        previous_raw = strict_json_loads(previous["raw_output_json"] or "{}")
        if not isinstance(previous_raw, dict) or not isinstance(previous_raw.get("stdout"), str):
            raise TypeError("previous raw output is invalid")
        previous_stdout = str(previous_raw["stdout"])
    except (TypeError, ValueError, json.JSONDecodeError):
        previous_stdout = ""
        errors.append(f"chunk {chunk_index}: {role} corrective predecessor raw output is invalid")
    if correction.get("previous_output_sha256") != hashlib.sha256(previous_stdout.encode("utf-8")).hexdigest():
        errors.append(f"chunk {chunk_index}: {role} corrective predecessor output hash mismatch")
    if not errors:
        try:
            expected_prompt = _corrective_prompt_for_version(
                str(correction_version),
                base_prompt,
                previous_stdout,
                validation_errors,
                attempt=attempt,
            )
        except ValueError as exc:
            errors.append(f"chunk {chunk_index}: {role} corrective prompt is invalid: {exc}")
        else:
            expected_sha = hashlib.sha256(expected_prompt.encode("utf-8")).hexdigest()
            if str(row["prompt_sha256"]) != expected_sha:
                errors.append(f"chunk {chunk_index}: {role} corrective prompt identity mismatch")
    return errors


def _current_role_pointer_errors(
    connection: sqlite3.Connection,
    attempt: sqlite3.Row,
    chunks: list[sqlite3.Row],
    *,
    require_complete: bool = True,
    allow_failed: bool = False,
    review_mode: str | None = None,
) -> tuple[list[str], dict[tuple[str, str], str]]:
    errors: list[str] = []
    run_ids: dict[tuple[str, str], str] = {}
    mode = (
        normalize_review_mode(review_mode, legacy_default=True)
        if review_mode is not None
        else _attempt_review_mode(connection, attempt, chunks)
    )
    expectations = {
        "generator": ("generator_run_id", attempt["primary_model_id"], attempt["primary_model_revision"]),
        "blind_reviewer": ("reviewer_run_id", attempt["review_model_id"], attempt["review_model_revision"]),
        "adjudicator": ("adjudicator_run_id", attempt["review_model_id"], attempt["review_model_revision"]),
    }
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        roles = list(_base_roles_for_review_mode(mode))
        adjudicator_pointer = chunk["adjudicator_run_id"]
        if mode == LEGACY_REVIEW_MODE or adjudicator_pointer:
            roles.append("adjudicator")
        if mode in {"fast", "standard"} and adjudicator_pointer:
            errors.append(
                f"chunk {chunk['chunk_index']}: unexpected current adjudicator pointer for {mode} mode"
            )
        for role in roles:
            column, model_id, revision = expectations[role]
            run_id = chunk[column]
            if not run_id:
                if require_complete:
                    errors.append(f"chunk {chunk['chunk_index']}: missing current {role} pointer")
                continue
            row = connection.execute(
                """
                SELECT run_id,attempt_id,chunk_id,clip_id,role,source_sha256,source_size,source_duration,
                       relative_path,source_root_id,model_id,model_revision,segment_plan_sha256,
                       backend_entrypoint,backend_version,python_version,prompt_sha256,schema_sha256,
                       runtime_config_json,raw_output_json,status
                FROM native_video_runs
                WHERE run_id=?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                errors.append(f"chunk {chunk['chunk_index']}: current {role} run {run_id} is missing")
                continue
            error_count_before = len(errors)
            checks = {
                "attempt_id": attempt["attempt_id"],
                "chunk_id": chunk_id,
                "clip_id": attempt["clip_id"],
                "role": role,
                "source_sha256": attempt["source_sha256"],
                "source_size": int(attempt["source_size"]),
                "relative_path": attempt["relative_path"],
                "source_root_id": attempt["source_root_id"],
                "model_id": model_id,
                "model_revision": revision,
                "segment_plan_sha256": attempt["segment_plan_sha256"],
                "backend_entrypoint": attempt["backend_entrypoint"],
                "backend_version": attempt["backend_version"],
                "python_version": attempt["python_version"],
            }
            for key, expected in checks.items():
                actual = row[key]
                if str(actual) != str(expected):
                    errors.append(f"chunk {chunk['chunk_index']}: {role} {key} mismatch ({actual!r} != {expected!r})")
            try:
                duration_mismatch = (
                    abs(
                        float(row["source_duration"])
                        - float(attempt["source_duration"])
                    )
                    > 1e-5
                )
            except (TypeError, ValueError):
                duration_mismatch = True
            if duration_mismatch:
                errors.append(f"chunk {chunk['chunk_index']}: {role} source_duration mismatch")
            try:
                runtime = strict_json_loads(row["runtime_config_json"] or "{}")
                if not isinstance(runtime, dict):
                    raise TypeError("runtime config must be an object")
            except (TypeError, ValueError, json.JSONDecodeError):
                errors.append(
                    f"chunk {chunk['chunk_index']}: {role} runtime_config_json is invalid"
                )
                runtime = None
            if runtime is not None:
                stored_mode = _runtime_review_mode(runtime)
                if stored_mode != mode:
                    errors.append(
                        f"chunk {chunk['chunk_index']}: {role} review mode mismatch "
                        f"({stored_mode!r} != {mode!r})"
                    )
                runtime_text_checks = {
                    "role": role,
                    "model_id": model_id,
                    "model_revision": revision,
                    "segment_plan_sha256": attempt["segment_plan_sha256"],
                    "backend_entrypoint": attempt["backend_entrypoint"],
                    "backend_version": attempt["backend_version"],
                    "python_version": attempt["python_version"],
                    "thinking_mode": attempt["thinking_mode"],
                    "segment_policy": attempt["segment_policy"],
                }
                for key, expected in runtime_text_checks.items():
                    if str(runtime.get(key)) != str(expected):
                        errors.append(
                            f"chunk {chunk['chunk_index']}: {role} runtime {key} mismatch"
                        )
                runtime_integer_checks = {
                    "max_tokens": attempt["max_tokens"],
                    "chunk_index": chunk["chunk_index"],
                }
                for key, expected in runtime_integer_checks.items():
                    try:
                        actual = int(runtime.get(key))
                        expected_integer = int(expected)
                    except (TypeError, ValueError):
                        errors.append(
                            f"chunk {chunk['chunk_index']}: {role} runtime {key} is invalid"
                        )
                    else:
                        if actual != expected_integer:
                            errors.append(
                                f"chunk {chunk['chunk_index']}: {role} runtime {key} mismatch"
                            )
                try:
                    runtime_max_edge = int(runtime.get("model_input_max_edge"))
                except (TypeError, ValueError):
                    runtime_max_edge = 0
                if not 64 <= runtime_max_edge <= MAX_MODEL_INPUT_EDGE:
                    errors.append(
                        f"chunk {chunk['chunk_index']}: {role} runtime model_input_max_edge is invalid"
                    )
                runtime_float_checks = {
                    "fps": attempt["fps"],
                    "temperature": attempt["temperature"],
                    "chunk_start_seconds": chunk["start_seconds"],
                    "chunk_end_seconds": chunk["end_seconds"],
                }
                for key, expected in runtime_float_checks.items():
                    try:
                        mismatch = abs(
                            float(runtime.get(key)) - float(expected)
                        ) > 1e-6
                    except (TypeError, ValueError):
                        mismatch = True
                    if mismatch:
                        errors.append(
                            f"chunk {chunk['chunk_index']}: {role} runtime {key} mismatch"
                        )
                try:
                    prompt_context = _prompt_context_from_runtime(runtime)
                except (TypeError, ValueError) as exc:
                    errors.append(
                        f"chunk {chunk['chunk_index']}: {role} prompt context invalid: {exc}"
                    )
                else:
                    if str(row["schema_sha256"]) != prompt_context.role_schema_sha256:
                        errors.append(
                            f"chunk {chunk['chunk_index']}: {role} dynamic schema identity mismatch"
                        )
                    if str(runtime.get("rendered_prompt_sha256", "")) != str(row["prompt_sha256"]):
                        errors.append(
                            f"chunk {chunk['chunk_index']}: {role} rendered prompt identity mismatch"
                        )
                    try:
                        expected_base_prompt = _expected_base_prompt_for_role(
                            connection,
                            chunk,
                            role,
                            float(chunk["end_seconds"]) - float(chunk["start_seconds"]),
                            prompt_context,
                        )
                    except (TypeError, ValueError, json.JSONDecodeError) as exc:
                        errors.append(
                            f"chunk {chunk['chunk_index']}: {role} base prompt cannot be reconstructed: {exc}"
                        )
                    else:
                        errors.extend(
                            _prompt_identity_errors(
                                connection,
                                row,
                                run_id=str(run_id),
                                role=role,
                                chunk_index=int(chunk["chunk_index"]),
                                base_prompt=expected_base_prompt,
                                runtime=runtime,
                            )
                        )
            if row["status"] != "parsed":
                if not (allow_failed and row["status"] == "failed"):
                    errors.append(
                        f"chunk {chunk['chunk_index']}: {role} status mismatch "
                        f"({row['status']!r} != 'parsed')"
                    )
                continue
            if len(errors) == error_count_before:
                run_ids[(chunk_id, role)] = str(run_id)
    return errors, run_ids


def _latest_policy_application(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row | None:
    connection.row_factory = sqlite3.Row
    row = connection.execute(
        """
        SELECT *
        FROM native_video_policy_applications
        WHERE attempt_id=? AND review_policy_sha256=? AND contract_schema_version=?
        ORDER BY applied_at DESC
        LIMIT 1
        """,
        (attempt_id, review_policy_sha256(), SCHEMA_VERSION),
    ).fetchone()
    return row


def _policy_application_integrity_errors(
    connection: sqlite3.Connection,
    *,
    attempt: sqlite3.Row,
    identity: ClipIdentity,
    chunks: list[sqlite3.Row],
    current_status: str,
) -> list[str]:
    row = _latest_policy_application(connection, attempt["attempt_id"])
    if row is None:
        return ["missing current review-policy application"]
    errors: list[str] = []
    checks = {
        "clip_id": identity.clip_id,
        "attempt_id": attempt["attempt_id"],
        "source_sha256": identity.source_sha256,
        "relative_path": identity.relative_path,
        "review_policy_sha256": review_policy_sha256(),
        "contract_schema_version": SCHEMA_VERSION,
        "conflict_policy_version": CONFLICT_POLICY_VERSION,
        "generation_prompt_sha256": attempt["prompt_sha256"],
        "generation_schema_sha256": attempt["schema_sha256"],
        "status_after": current_status,
    }
    for key, expected in checks.items():
        if str(row[key]) != str(expected):
            errors.append(f"policy application {key} mismatch ({row[key]!r} != {expected!r})")
    run_count = _attempt_run_count(connection, attempt["attempt_id"])
    pointer_hash = _current_pointer_parsed_outputs_sha256(connection, chunks)
    _, _, _, current_final_report = _recompute_current_review(
        connection,
        attempt,
        chunks,
    )
    current_final_report_sha = (
        json_sha256(current_final_report)
        if current_final_report is not None
        else None
    )
    report_row = connection.execute(
        """
        SELECT final_report_json
        FROM native_video_reports
        WHERE clip_id=? AND attempt_id=? AND is_current=1
        """,
        (identity.clip_id, attempt["attempt_id"]),
    ).fetchone()
    published_final_report_sha: str | None = None
    if report_row is None:
        errors.append("current report is missing")
    elif report_row["final_report_json"]:
        try:
            published_final_report_sha = json_sha256(
                strict_json_loads(report_row["final_report_json"])
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append("current final_report_json is invalid")
    if published_final_report_sha != current_final_report_sha:
        errors.append("current final report does not match current adjudicator pointers")
    if int(row["model_run_count_after"]) != run_count:
        errors.append("policy application model_run_count_after does not match current run count")
    if str(row["parsed_outputs_sha256_after"]) != pointer_hash:
        errors.append("policy application parsed_outputs_sha256_after does not match current pointer parsed outputs")
    if row["application_kind"] == "cached_rejudge":
        if int(row["model_run_count_before"]) != int(row["model_run_count_after"]):
            errors.append("cached rejudge changed model run count")
        if str(row["parsed_outputs_sha256_before"]) != str(row["parsed_outputs_sha256_after"]):
            errors.append("cached rejudge changed parsed output hash")
    try:
        validation = strict_json_loads(row["validation_json"] or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        errors.append("policy application validation_json is invalid")
        validation = {}
    stored_conflicts = _stored_conflicts(connection, attempt["attempt_id"])
    expected_validation = {
        "hard_conflicts": sum(1 for _, conflict in stored_conflicts if conflict.kind == "hard"),
        "soft_conflicts": sum(1 for _, conflict in stored_conflicts if conflict.kind == "soft"),
        "provenance_conflicts": sum(1 for _, conflict in stored_conflicts if conflict.kind == "provenance"),
        "conflict_fingerprint_sha256": _conflict_fingerprint(stored_conflicts),
        "current_pointer_parsed_outputs_sha256": pointer_hash,
        "generation_compatibility_version": GENERATION_COMPATIBILITY_VERSION,
        "policy_application_integrity_version": POLICY_APPLICATION_INTEGRITY_VERSION,
        "source_identity_sha256": json_sha256(_source_identity_payload(identity)),
        "published_final_report_sha256": published_final_report_sha,
        "current_adjudicator_report_sha256": current_final_report_sha,
        "final_report_matches_current_adjudicators": (
            published_final_report_sha == current_final_report_sha
        ),
        "status_after": current_status,
    }
    for key, expected in expected_validation.items():
        if validation.get(key) != expected:
            errors.append(f"policy application validation {key} mismatch")
    return errors


def _load_chunks(connection: sqlite3.Connection, attempt_id: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return connection.execute(
        "SELECT * FROM native_video_chunks WHERE attempt_id=? ORDER BY chunk_index",
        (attempt_id,),
    ).fetchall()


def _load_attempt(connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row:
    connection.row_factory = sqlite3.Row
    row = connection.execute(
        "SELECT * FROM native_video_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"attempt is missing: {attempt_id}")
    return row


def _load_cached_runs(
    connection: sqlite3.Connection,
    attempt: sqlite3.Row,
    chunks: list[sqlite3.Row],
    config: RuntimeConfig,
) -> dict[tuple[str, str], tuple[str, dict[str, Any], ChunkPromptContext]]:
    """Load only validated runs referenced by each chunk's current pointers."""
    plan_errors = _attempt_chunk_plan_errors(attempt, chunks)
    pointer_errors, run_ids = _current_role_pointer_errors(
        connection,
        attempt,
        chunks,
        require_complete=False,
        allow_failed=True,
        review_mode=config.review_mode,
    )
    profile_errors = _current_generation_profile_errors(
        connection,
        attempt,
        chunks,
        config,
        require_complete=False,
    )
    if plan_errors or pointer_errors or profile_errors:
        details = "; ".join(
            (plan_errors + pointer_errors + profile_errors)[:5]
        )
        raise RuntimeError(f"current cached run validation failed: {details}")

    cached: dict[tuple[str, str], tuple[str, dict[str, Any], ChunkPromptContext]] = {}
    chunks_by_id = {str(row["chunk_id"]): row for row in chunks}
    for key, run_id in run_ids.items():
        row = connection.execute(
            """
            SELECT parsed_output_json,raw_output_json,runtime_config_json,prompt_sha256,schema_sha256
            FROM native_video_runs
            WHERE run_id=? AND status='parsed'
            """,
            (run_id,),
        ).fetchone()
        if row is None or not row["parsed_output_json"]:
            raise RuntimeError(f"current cached run {run_id} has no parsed output")
        chunk = chunks_by_id[key[0]]
        duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
        try:
            runtime = strict_json_loads(row["runtime_config_json"] or "{}")
            if not isinstance(runtime, dict):
                raise TypeError("runtime config must be an object")
            context = _prompt_context_from_runtime(runtime)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"current cached run {run_id} prompt context is invalid: {exc}"
            ) from exc
        try:
            report = strict_json_loads(row["parsed_output_json"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"current cached run {run_id} contains invalid JSON") from exc
        try:
            raw_output = strict_json_loads(row["raw_output_json"] or "{}")
            if not isinstance(raw_output, dict):
                raise TypeError("raw output must be an object")
            reparsed_raw = parse_response(str(raw_output["stdout"])).report
            reparsed, raw_canonicalization = canonicalize_role_report(
                reparsed_raw,
                frame_ids=context.frame_ids,
                duration_seconds=duration,
            )
        except (
            ContractError,
            KeyError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            raise RuntimeError(
                f"current cached run {run_id} raw stdout is not reproducible"
            ) from exc
        if reparsed != report:
            raise RuntimeError(
                f"current cached run {run_id} parsed JSON differs from raw stdout"
            )
        try:
            canonicalization = runtime.get("canonicalization")
            if raw_canonicalization:
                if not canonicalization_provenance_matches(
                    canonicalization,
                    raw_canonicalization,
                ):
                    raise ValueError("canonicalization provenance does not match raw output")
            elif canonicalization is not None:
                raise ValueError("unexpected canonicalization provenance")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"current cached run {run_id} canonicalization provenance is invalid: {exc}"
            ) from exc
        if str(row["schema_sha256"]) != context.role_schema_sha256:
            raise RuntimeError(f"current cached run {run_id} dynamic schema identity differs")
        errors = validate_role_report(
            report,
            duration,
            frame_ids=context.frame_ids,
            deterministic_canvas_layout=context.canvas_layout,
        )
        if errors:
            raise RuntimeError(
                f"current cached run {run_id} violates the report contract: {errors[0]}"
            )
        cached[key] = (run_id, report, context)
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        a_value = cached.get((chunk_id, "generator"))
        b_value = cached.get((chunk_id, "blind_reviewer"))
        chunk_contexts = [
            value[2]
            for role in ROLE_ORDER
            if (value := cached.get((chunk_id, role))) is not None
        ]
        if chunk_contexts and any(
            context.runtime_payload() != chunk_contexts[0].runtime_payload()
            for context in chunk_contexts[1:]
        ):
            raise RuntimeError(
                f"chunk {chunk['chunk_index']} current role prompt contexts differ"
            )
        local_conflicts = (
            compare_reports(
                a_value[1],
                b_value[1],
                str(attempt["source_sha256"]),
                str(attempt["source_sha256"]),
            )
            if a_value is not None and b_value is not None
            else []
        )
        for role in ROLE_ORDER:
            value = cached.get((chunk_id, role))
            if value is None:
                continue
            run_id, report, context = value
            duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
            expected_prompt = (
                prompt_for_adjudication(
                    duration,
                    a_value[1],
                    b_value[1],
                    local_conflicts,
                    sample_manifest=context.sample_manifest,
                    canvas_layout=context.canvas_layout,
                    canvas_version=context.canvas_version,
                    global_start=float(chunk["start_seconds"]),
                    global_end=float(chunk["end_seconds"]),
                )
                if role == "adjudicator" and a_value is not None and b_value is not None
                else prompt_for_report(
                    duration,
                    sample_manifest=context.sample_manifest,
                    canvas_layout=context.canvas_layout,
                    canvas_version=context.canvas_version,
                    role=role,
                    global_start=float(chunk["start_seconds"]),
                    global_end=float(chunk["end_seconds"]),
                )
            )
            prompt_row = connection.execute(
                """
                SELECT run_id,attempt_id,chunk_id,clip_id,role,model_id,model_revision,
                       source_sha256,source_size,source_duration,relative_path,source_root_id,
                       segment_plan_sha256,prompt_sha256,runtime_config_json
                FROM native_video_runs WHERE run_id=?
                """,
                (run_id,),
            ).fetchone()
            if prompt_row is None:
                raise RuntimeError(f"current cached run {run_id} is missing")
            try:
                prompt_runtime = strict_json_loads(prompt_row["runtime_config_json"] or "{}")
                if not isinstance(prompt_runtime, dict):
                    raise TypeError("runtime config must be an object")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"current cached run {run_id} runtime is invalid") from exc
            prompt_errors = _prompt_identity_errors(
                connection,
                prompt_row,
                run_id=str(run_id),
                role=role,
                chunk_index=int(chunk["chunk_index"]),
                base_prompt=expected_prompt,
                runtime=prompt_runtime,
            )
            if prompt_errors:
                raise RuntimeError(f"current cached run {run_id} prompt identity differs: {prompt_errors[0]}")
    return cached


def _recompute_current_review(
    connection: sqlite3.Connection,
    attempt: sqlite3.Row,
    chunks: list[sqlite3.Row],
) -> tuple[
    str,
    list[tuple[str | None, Conflict]],
    list[str],
    dict[str, Any] | None,
]:
    reports: dict[tuple[str, str], dict[str, Any]] = {}
    run_ids: dict[tuple[str, str], str] = {}
    prompt_contexts: dict[str, ChunkPromptContext] = {}
    conflicts: list[tuple[str | None, Conflict]] = []
    errors: list[str] = []
    identity = ClipIdentity(
        clip_id=attempt["clip_id"],
        source_sha256=attempt["source_sha256"],
        source_size=int(attempt["source_size"]),
        duration_seconds=float(attempt["source_duration"]),
        relative_path=attempt["relative_path"],
        source_root_id=attempt["source_root_id"],
    )
    plan_errors = _attempt_chunk_plan_errors(attempt, chunks)
    for detail in plan_errors:
        errors.append(detail)
        conflicts.append(
            (None, Conflict("provenance", "segment_plan", detail))
        )
    review_mode = _attempt_review_mode(connection, attempt, chunks)
    pointer_errors, validated_run_ids = _current_role_pointer_errors(
        connection,
        attempt,
        chunks,
        review_mode=review_mode,
    )
    for detail in pointer_errors:
        errors.append(detail)
        conflicts.append(
            (None, Conflict("provenance", "run_pointer", detail))
        )
    if plan_errors:
        return "unverified", conflicts, errors, None
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        local_duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
        roles = list(_base_roles_for_review_mode(review_mode))
        if review_mode == LEGACY_REVIEW_MODE or _run_id_for_role(chunk, "adjudicator"):
            roles.append("adjudicator")
        for role in roles:
            run_id = validated_run_ids.get((chunk_id, role))
            if not run_id:
                continue
            row = connection.execute(
                """
                SELECT parsed_output_json,raw_output_json,runtime_config_json
                FROM native_video_runs
                WHERE run_id=? AND status='parsed'
                """,
                (run_id,),
            ).fetchone()
            if row is None or not row["parsed_output_json"]:
                detail = f"missing parsed {role} run"
                errors.append(f"chunk {chunk['chunk_index']} {role}: {detail}")
                conflicts.append((chunk_id, Conflict("provenance", "missing_role", detail)))
                continue
            try:
                parsed = strict_json_loads(row["parsed_output_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                detail = f"{role}: parsed JSON invalid"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append((chunk_id, Conflict("provenance", "parsed_contract", detail)))
                continue
            try:
                runtime = strict_json_loads(row["runtime_config_json"] or "{}")
                if not isinstance(runtime, dict):
                    raise TypeError("runtime config must be an object")
                context = _prompt_context_from_runtime(runtime)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                detail = f"{role}: prompt context invalid: {exc}"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append((chunk_id, Conflict("provenance", "prompt_context", detail)))
                continue
            try:
                raw_output = strict_json_loads(row["raw_output_json"] or "{}")
                if not isinstance(raw_output, dict):
                    raise TypeError("raw output must be an object")
                reparsed_raw = parse_response(str(raw_output["stdout"])).report
                reparsed, raw_canonicalization = canonicalize_role_report(
                    reparsed_raw,
                    frame_ids=context.frame_ids,
                    duration_seconds=local_duration,
                )
            except (
                ContractError,
                KeyError,
                TypeError,
                ValueError,
                json.JSONDecodeError,
            ):
                detail = f"{role}: raw stdout is not reproducible"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append(
                    (chunk_id, Conflict("provenance", "parsed_contract", detail))
                )
                continue
            try:
                runtime_for_provenance = strict_json_loads(row["runtime_config_json"] or "{}")
                if not isinstance(runtime_for_provenance, dict):
                    raise TypeError("runtime config must be an object")
                canonicalization = runtime_for_provenance.get("canonicalization")
                if raw_canonicalization:
                    if not canonicalization_provenance_matches(
                        canonicalization,
                        raw_canonicalization,
                    ):
                        raise ValueError("canonicalization provenance does not match raw output")
                elif canonicalization is not None:
                    raise ValueError("unexpected canonicalization provenance")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                detail = f"{role}: canonicalization provenance is invalid: {exc}"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append((chunk_id, Conflict("provenance", "parsed_contract", detail)))
                continue
            if reparsed != parsed:
                detail = f"{role}: parsed JSON differs from raw stdout"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append(
                    (chunk_id, Conflict("provenance", "parsed_contract", detail))
                )
                continue
            contract_errors = validate_role_report(
                parsed,
                local_duration,
                frame_ids=context.frame_ids,
                deterministic_canvas_layout=context.canvas_layout,
            )
            if contract_errors:
                detail = f"{role}: {contract_errors[0]}"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append((chunk_id, Conflict("provenance", "parsed_contract", detail)))
                continue
            reports[(chunk_id, role)] = parsed
            run_ids[(chunk_id, role)] = run_id
            existing_context = prompt_contexts.get(chunk_id)
            if existing_context is not None and existing_context.runtime_payload() != context.runtime_payload():
                detail = f"{role}: prompt contexts differ across current role runs"
                errors.append(f"chunk {chunk['chunk_index']} {detail}")
                conflicts.append((chunk_id, Conflict("provenance", "prompt_context", detail)))
            else:
                prompt_contexts[chunk_id] = context
        a_key, b_key = (chunk_id, "generator"), (chunk_id, "blind_reviewer")
        if a_key in reports and b_key in reports:
            local_conflicts = compare_reports(
                reports[a_key],
                reports[b_key],
                identity.source_sha256,
                identity.source_sha256,
            )
            conflicts.extend((chunk_id, conflict) for conflict in local_conflicts)
            if review_mode == "conflict_review" and _chunk_needs_adjudication(
                reports[a_key],
                reports[b_key],
                local_conflicts,
            ) and (chunk_id, "adjudicator") not in reports:
                detail = "conflict-review adjudicator is required for this chunk"
                errors.append(f"chunk {chunk['chunk_index']}: {detail}")
                conflicts.append(
                    (chunk_id, Conflict("provenance", "role_completeness", detail))
                )
    required_keys: list[tuple[str, str]] = []
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        required_keys.extend(
            (chunk_id, role)
            for role in _base_roles_for_review_mode(review_mode)
        )
        if review_mode == LEGACY_REVIEW_MODE:
            required_keys.append((chunk_id, "adjudicator"))
        elif review_mode == "conflict_review":
            a_value = reports.get((chunk_id, "generator"))
            b_value = reports.get((chunk_id, "blind_reviewer"))
            if _chunk_needs_adjudication(
                a_value,
                b_value,
                [
                    conflict
                    for conflict_chunk_id, conflict in conflicts
                    if conflict_chunk_id == chunk_id
                    and conflict.kind in {"provenance", "hard", "soft"}
                ],
            ):
                required_keys.append((chunk_id, "adjudicator"))
    all_complete = all(key in reports for key in required_keys)
    if not all_complete:
        return "unverified", conflicts, errors, None
    final_status, final_report, conflicts = _reduce_completed_review(
        connection,
        identity=identity,
        chunks=chunks,
        reports=reports,
        run_ids=run_ids,
        prompt_contexts=prompt_contexts,
        conflicts=conflicts,
        review_mode=review_mode,
    )
    errors.extend(
        f"{conflict.field}: {conflict.detail}"
        for _chunk_id, conflict in conflicts
        if conflict.kind == "provenance"
    )
    return final_status, conflicts, errors, final_report


def _shift_report(report: dict[str, Any], offset: float, duration: float) -> dict[str, Any]:
    value = json.loads(json.dumps(report))
    for key in ("temporal_segments", "camera_movement"):
        for item in value.get(key, []):
            if isinstance(item, dict):
                item["start_seconds"] = round(max(0.0, min(duration, float(item["start_seconds"]) + offset)), 6)
                item["end_seconds"] = round(max(0.0, min(duration, float(item["end_seconds"]) + offset)), 6)
    return value


def _shift_owned_report(
    report: dict[str, Any],
    chunk: dict[str, Any] | sqlite3.Row,
    duration: float,
) -> dict[str, Any]:
    """Globalize a chunk report after assigning each overlap to one owner."""
    value = json.loads(json.dumps(report))
    offset = float(chunk["start_seconds"])
    owner_start = offset + float(chunk["overlap_before_seconds"]) / 2.0
    owner_end = float(chunk["end_seconds"]) - float(chunk["overlap_after_seconds"]) / 2.0
    for key in ("temporal_segments", "camera_movement"):
        owned = []
        for item in value.get(key, []):
            if not isinstance(item, dict):
                continue
            start = max(owner_start, offset + float(item["start_seconds"]))
            end = min(owner_end, offset + float(item["end_seconds"]))
            if end <= start + 1e-6:
                continue
            shifted = dict(item)
            shifted["start_seconds"] = round(max(0.0, min(duration, start)), 6)
            shifted["end_seconds"] = round(max(0.0, min(duration, end)), 6)
            owned.append(shifted)
        value[key] = owned
    return value


def _unique_values(values: Iterable[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for value in values:
        key = canonical_json(value)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _bounded_unique_values(
    values: Iterable[Any],
    *,
    limit: int = 5,
) -> list[Any]:
    if limit <= 0:
        raise ValueError("unique-value limit must be positive")
    unique = _unique_values(values)
    if len(unique) <= limit:
        return unique
    if limit == 1:
        return unique[:1]
    indexes = [
        index * (len(unique) - 1) // (limit - 1)
        for index in range(limit)
    ]
    return [unique[index] for index in indexes]


def _merge_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build one deterministic, non-overlapping aggregate timeline.

    Role reports each own a complete local timeline.  Appending both timelines
    verbatim makes ordinary wording differences look like invalid temporal
    overlap.  Preserve the first evidence timeline and let later reports fill
    only uncovered intervals; the original per-role reports remain unchanged
    and continue to drive conflict/review decisions.
    """

    def signature(segment: Mapping[str, Any]) -> tuple[Any, ...]:
        if "visible_event" in segment:
            return (
                "event",
                tuple(sorted(str(value).strip().lower() for value in segment.get("subjects", []))),
                tuple(sorted(str(value).strip().lower() for value in segment.get("actions", []))),
                str(segment.get("visible_event", "")).strip().lower(),
            )
        return (
            "movement",
            str(segment.get("type", "")).strip().lower(),
            str(segment.get("direction", "")).strip().lower(),
        )

    selected: list[dict[str, Any]] = []
    for source in segments:
        start = float(source["start_seconds"])
        end = float(source["end_seconds"])
        uncovered = [(start, end)]
        for existing in sorted(
            selected,
            key=lambda item: (float(item["start_seconds"]), float(item["end_seconds"])),
        ):
            e_start = float(existing["start_seconds"])
            e_end = float(existing["end_seconds"])
            next_uncovered: list[tuple[float, float]] = []
            for part_start, part_end in uncovered:
                if e_end <= part_start or e_start >= part_end:
                    next_uncovered.append((part_start, part_end))
                    continue
                if part_start < e_start:
                    next_uncovered.append((part_start, min(part_end, e_start)))
                if e_end < part_end:
                    next_uncovered.append((max(part_start, e_end), part_end))
            uncovered = next_uncovered
            if not uncovered:
                break
        for part_start, part_end in uncovered:
            if part_end <= part_start:
                continue
            piece = dict(source)
            piece["start_seconds"] = part_start
            piece["end_seconds"] = part_end
            selected.append(piece)

    merged: list[dict[str, Any]] = []
    for segment in sorted(
        selected,
        key=lambda item: (
            float(item["start_seconds"]),
            float(item["end_seconds"]),
            canonical_json(item),
        ),
    ):
        if merged:
            previous = merged[-1]
            adjacent = abs(
                float(previous["end_seconds"]) - float(segment["start_seconds"])
            ) <= 1e-4
            if adjacent and signature(previous) == signature(segment):
                previous["end_seconds"] = float(segment["end_seconds"])
                continue
        merged.append(segment)
    return merged


def _aggregate_reports(reports: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not reports:
        return None

    def distinct_text(values: Iterable[Any], *, limit: int) -> str:
        ordered: list[str] = []
        seen: set[str] = set()
        for value in values:
            text = str(value).strip()
            if text and text not in seen:
                seen.add(text)
                ordered.append(text)
        joined = "; ".join(ordered)
        if len(joined) <= limit:
            return joined
        return joined[: max(0, limit - 3)].rstrip(" ,.;:") + "..."

    aggregate: dict[str, Any] = {}
    list_fields = (
        "subjects",
        "actions",
        "lighting",
        "visible_text",
        "quality_issues",
        "best_moments",
        "editorial_uses",
        "uncertainties",
    )
    lists = {
        key: _bounded_unique_values(
            item for report in reports for item in report.get(key, [])
        )
        for key in list_fields
    }
    subject_text = ", ".join(
        str(value).strip() for value in lists["subjects"] if str(value).strip()
    )
    action_text = ", ".join(
        str(value).strip() for value in lists["actions"] if str(value).strip()
    )
    summary_parts: list[str] = []
    if subject_text:
        summary_parts.append(f"Video shows {subject_text}.")
    if action_text:
        summary_parts.append(f"Visible actions include {action_text}.")
    visible_claims = [
        str(report.get("claims", {}).get("visual_content_presence", "unknown"))
        for report in reports
        if isinstance(report.get("claims"), dict)
    ]
    if summary_parts:
        summary = " ".join(summary_parts)
    elif visible_claims and all(value == "absent" for value in visible_claims):
        summary = "no visible content"
    elif "present" in visible_claims:
        summary = "Visible content is described in the temporal segments."
    else:
        summary = "Visible content is uncertain in the supplied sparse frames."
    if len(summary) > 140:
        summary = summary[:137].rstrip(" ,.;:") + "..."
    aggregate["summary"] = summary
    aggregate["subjects"] = lists["subjects"]
    aggregate["actions"] = lists["actions"]

    def reduced_claim(field: str) -> str:
        values = [
            str(report.get("claims", {}).get(field, "unknown"))
            for report in reports
            if isinstance(report.get("claims"), dict)
        ]
        concrete = [value for value in values if value not in {"unknown", "mixed"}]
        if not concrete:
            return "mixed" if "mixed" in values else "unknown"
        return concrete[0] if all(value == concrete[0] for value in concrete) and "mixed" not in values else "mixed"

    aggregate["scene"] = {
        "setting": distinct_text(
            (report.get("scene", {}).get("setting", "") for report in reports),
            limit=80,
        ),
        "indoor_outdoor": reduced_claim("indoor_outdoor"),
        "day_night": reduced_claim("day_night"),
        "weather": distinct_text(
            (report.get("scene", {}).get("weather", "") for report in reports),
            limit=80,
        ),
    }
    aggregate["temporal_segments"] = _merge_segments(
        [item for report in reports for item in report.get("temporal_segments", [])]
    )
    aggregate["composition"] = {
        key: distinct_text(
            (report.get("composition", {}).get(key, "") for report in reports),
            limit=80,
        )
        for key in ("shot_scale", "camera_angle", "framing", "depth")
    }
    aggregate["camera_movement"] = _merge_segments(
        [item for report in reports for item in report.get("camera_movement", [])]
    )
    for key in (
        "lighting",
        "visible_text",
        "quality_issues",
        "best_moments",
        "editorial_uses",
    ):
        aggregate[key] = lists[key]
    aggregate["audio_status"] = "audio_not_reviewed"
    aggregate["uncertainties"] = lists["uncertainties"]
    if tuple(aggregate) != NARRATIVE_KEYS:
        raise RuntimeError("aggregate report key order is not canonical")
    return aggregate


def _reduce_nonlegacy_review(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    chunks: list[sqlite3.Row],
    reports: dict[tuple[str, str], dict[str, Any]],
    run_ids: dict[tuple[str, str], str],
    prompt_contexts: Mapping[str, ChunkPromptContext],
    conflicts: list[tuple[str | None, Conflict]],
    review_mode: str,
) -> tuple[str, dict[str, Any] | None, list[tuple[str | None, Conflict]]]:
    """Reduce fast/standard/conflict-review evidence without a third vote."""

    output_conflicts = list(conflicts)
    base_roles = _base_roles_for_review_mode(review_mode)
    required_keys: list[tuple[str, str]] = []
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        required_keys.extend((chunk_id, role) for role in base_roles)
        if review_mode == "conflict_review":
            generator = reports.get((chunk_id, "generator"))
            reviewer = reports.get((chunk_id, "blind_reviewer"))
            local_conflicts = [
                conflict
                for conflict_id, conflict in output_conflicts
                if conflict_id == chunk_id
            ]
            if _chunk_needs_adjudication(generator, reviewer, local_conflicts):
                required_keys.append((chunk_id, "adjudicator"))
    missing = [key for key in required_keys if key not in reports]
    if missing:
        for chunk_id, role in missing:
            output_conflicts.append(
                (
                    chunk_id,
                    Conflict(
                        "provenance",
                        "role_completeness",
                        f"current {role} report is missing for {review_mode} mode",
                    ),
                )
            )
        return "unverified", None, output_conflicts

    receipt_errors = _sample_receipt_errors(
        connection,
        identity=identity,
        chunks=chunks,
        run_ids=run_ids,
        review_mode=review_mode,
    )
    receipt_error_chunks = {chunk_id for chunk_id, _detail in receipt_errors}
    output_conflicts.extend(
        (chunk_id, Conflict("provenance", "sample_receipt", detail))
        for chunk_id, detail in receipt_errors
    )
    statuses: list[str] = []
    aggregate_inputs: list[dict[str, Any]] = []
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        context = prompt_contexts.get(chunk_id)
        if context is None:
            output_conflicts.append(
                (
                    chunk_id,
                    Conflict("provenance", "prompt_context", "current prompt context is missing"),
                )
            )
            statuses.append("unverified")
            continue
        generator = reports.get((chunk_id, "generator"))
        reviewer = reports.get((chunk_id, "blind_reviewer"))
        if generator is None:
            statuses.append("unverified")
            continue
        duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
        generator_errors = validate_role_report(
            generator,
            duration,
            frame_ids=context.frame_ids,
            deterministic_canvas_layout=context.canvas_layout,
        )
        reviewer_errors = (
            validate_role_report(
                reviewer,
                duration,
                frame_ids=context.frame_ids,
                deterministic_canvas_layout=context.canvas_layout,
            )
            if reviewer is not None
            else ()
        )
        local_conflicts = [
            conflict
            for conflict_id, conflict in output_conflicts
            if conflict_id == chunk_id
        ]
        needs_adjudication = (
            review_mode == "conflict_review"
            and _chunk_needs_adjudication(generator, reviewer, local_conflicts)
        )
        adjudicator = reports.get((chunk_id, "adjudicator"))
        adjudicator_errors: list[str] = []
        if adjudicator is not None:
            adjudicator_errors.extend(
                validate_role_report(
                    adjudicator,
                    duration,
                    frame_ids=context.frame_ids,
                    deterministic_canvas_layout=context.canvas_layout,
                )
            )
            if reviewer is not None:
                adjudicator_errors.extend(
                    adjudicator_consistency_errors(generator, reviewer, adjudicator)
                )
        for detail in adjudicator_errors:
            if "cannot override agreed" in detail:
                conflict = Conflict("provenance", "adjudicator_consistency", detail)
                output_conflicts.append((chunk_id, conflict))
                local_conflicts.append(conflict)
        decision = reduce_review_decision(
            generator,
            reviewer,
            local_conflicts,
            generator_errors=generator_errors,
            reviewer_errors=reviewer_errors,
            adjudicator=adjudicator,
            adjudicator_errors=adjudicator_errors,
            require_reviewer=review_mode != "fast",
            require_adjudicator=needs_adjudication,
            review_mode=review_mode,
            receipt_match=chunk_id not in receipt_error_chunks,
            prompt_identity_valid=True,
            schema_identity_valid=True,
            deterministic_canvas_layout=context.canvas_layout,
        )
        statuses.append("unverified" if review_mode == "fast" else decision.status)
        aggregate_inputs.append(
            _shift_owned_report(
                generator,
                chunk,
                identity.duration_seconds,
            )
        )
        if reviewer is not None:
            aggregate_inputs.append(
                _shift_owned_report(
                    reviewer,
                    chunk,
                    identity.duration_seconds,
                )
            )
    if not statuses or not aggregate_inputs:
        return "unverified", None, output_conflicts
    precedence = {
        "machine_reviewed": 0,
        "needs_review": 1,
        "rejected_machine_conflict": 2,
        "unverified": 3,
    }
    final_status = max(statuses, key=lambda status: precedence[status])
    # The adjudicator is deliberately absent from this aggregate.  It is an
    # auditable conflict-review run, never a third fact vote or replacement for
    # either original report.
    final_report = _aggregate_reports(aggregate_inputs)
    aggregate_errors = validate_aggregate_report(final_report, identity.duration_seconds)
    if aggregate_errors:
        final_status = "unverified"
        output_conflicts.extend(
            (None, Conflict("provenance", "aggregate_contract", detail))
            for detail in aggregate_errors
        )
    return final_status, final_report, output_conflicts


def _reduce_completed_review(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    chunks: list[sqlite3.Row],
    reports: dict[tuple[str, str], dict[str, Any]],
    run_ids: dict[tuple[str, str], str],
    prompt_contexts: Mapping[str, ChunkPromptContext],
    conflicts: list[tuple[str | None, Conflict]],
    review_mode: str | None = None,
) -> tuple[str, dict[str, Any] | None, list[tuple[str | None, Conflict]]]:
    mode = normalize_review_mode(review_mode, legacy_default=True)
    if mode != LEGACY_REVIEW_MODE:
        return _reduce_nonlegacy_review(
            connection,
            identity=identity,
            chunks=chunks,
            reports=reports,
            run_ids=run_ids,
            prompt_contexts=prompt_contexts,
            conflicts=conflicts,
            review_mode=mode,
        )
    output_conflicts = list(conflicts)
    all_complete = all(
        (str(chunk["chunk_id"]), role) in reports
        for chunk in chunks
        for role in ROLE_ORDER
    )
    if not all_complete:
        output_conflicts.append(
            (None, Conflict("provenance", "role_completeness", "one or more current role reports are missing"))
        )
        return "unverified", None, output_conflicts
    receipt_errors = _sample_receipt_errors(
        connection,
        identity=identity,
        chunks=chunks,
        run_ids=run_ids,
    )
    receipt_error_chunks = {chunk_id for chunk_id, _detail in receipt_errors}
    output_conflicts.extend(
        (chunk_id, Conflict("provenance", "sample_receipt", detail))
        for chunk_id, detail in receipt_errors
    )
    statuses: list[str] = []
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        context = prompt_contexts.get(chunk_id)
        if context is None:
            output_conflicts.append(
                (chunk_id, Conflict("provenance", "prompt_context", "current prompt context is missing"))
            )
            statuses.append("unverified")
            continue
        generator = reports[(chunk_id, "generator")]
        reviewer = reports[(chunk_id, "blind_reviewer")]
        adjudicator = reports[(chunk_id, "adjudicator")]
        duration = float(chunk["end_seconds"]) - float(chunk["start_seconds"])
        generator_errors = validate_role_report(
            generator,
            duration,
            frame_ids=context.frame_ids,
            deterministic_canvas_layout=context.canvas_layout,
        )
        reviewer_errors = validate_role_report(
            reviewer,
            duration,
            frame_ids=context.frame_ids,
            deterministic_canvas_layout=context.canvas_layout,
        )
        adjudicator_errors = validate_role_report(
            adjudicator,
            duration,
            frame_ids=context.frame_ids,
            deterministic_canvas_layout=context.canvas_layout,
        )
        adjudicator_errors.extend(
            adjudicator_consistency_errors(generator, reviewer, adjudicator)
        )
        local_conflicts = [
            conflict
            for conflict_chunk_id, conflict in output_conflicts
            if conflict_chunk_id == chunk_id
        ]
        for detail in adjudicator_errors:
            if "cannot override agreed" in detail:
                conflict = Conflict("provenance", "adjudicator_consistency", detail)
                output_conflicts.append((chunk_id, conflict))
                local_conflicts.append(conflict)
        decision = reduce_review_decision(
            generator,
            reviewer,
            local_conflicts,
            generator_errors=generator_errors,
            reviewer_errors=reviewer_errors,
            adjudicator=adjudicator,
            adjudicator_errors=adjudicator_errors,
            receipt_match=chunk_id not in receipt_error_chunks,
            prompt_identity_valid=True,
            schema_identity_valid=True,
            deterministic_canvas_layout=context.canvas_layout,
        )
        statuses.append(decision.status)
    precedence = {
        "machine_reviewed": 0,
        "needs_review": 1,
        "rejected_machine_conflict": 2,
        "unverified": 3,
    }
    final_status = max(statuses, key=lambda status: precedence[status])
    final_report = _aggregate_reports(
        [
            _shift_owned_report(
                reports[(str(chunk["chunk_id"]), "adjudicator")],
                chunk,
                identity.duration_seconds,
            )
            for chunk in chunks
        ]
    )
    aggregate_errors = (
        validate_aggregate_report(final_report, identity.duration_seconds)
        if final_report is not None
        else ["aggregate report is missing"]
    )
    if aggregate_errors:
        final_status = "unverified"
        output_conflicts.extend(
            (None, Conflict("provenance", "aggregate_contract", detail))
            for detail in aggregate_errors
        )
    return final_status, final_report, output_conflicts


def _record_run(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    chunk_row: sqlite3.Row,
    role: str,
    model_id: str,
    revision: str,
    prompt: str,
    config: RuntimeConfig,
    prompt_context: ChunkPromptContext,
    backend_name: str,
    result: BackendResult,
    parsed: dict[str, Any] | None,
    status: str,
    error: str | None,
    parser_wrapper: str | None = None,
    canonicalization: Sequence[str] = (),
    corrective_inference: Mapping[str, Any] | None = None,
) -> str:
    config_payload = {
        **config.as_dict(
            role=role,
            model_id=model_id,
            model_revision=revision,
            chunk=dict(chunk_row),
        ),
        **prompt_context.runtime_payload(),
        "rendered_prompt_sha256": hashlib.sha256(
            prompt.encode("utf-8")
        ).hexdigest(),
    }
    if canonicalization:
        config_payload["canonicalization"] = {
            "version": ROLE_CANONICALIZATION_VERSION,
            "operations": list(canonicalization),
        }
    if corrective_inference is not None:
        config_payload["corrective_inference"] = dict(corrective_inference)
    runtime = {
        "backend_name": backend_name,
        "backend_entrypoint": config.backend_entrypoint,
        "backend_version": config.backend_version,
        "python_version": config.python_version,
        "review_mode": config.review_mode,
        "review_mode_version": REVIEW_MODE_VERSION,
        "schema_sha256": prompt_context.role_schema_sha256,
        "segment_plan_sha256": config.segment_plan_sha256,
        "config": config_payload,
    }
    with connection:
        run_id = _insert_run(
            connection, identity=identity, attempt_id=attempt_id, chunk_id=chunk_row["chunk_id"], chunk=dict(chunk_row),
            role=role, model_id=model_id, revision=revision, prompt=prompt, runtime=runtime, result=result,
            parsed=parsed, status=status, error=error,
        )
        chunk_update = {
            "generator": (
                "UPDATE native_video_chunks SET generator_run_id=?, "
                "status=?, error_json=? WHERE chunk_id=?"
            ),
            "blind_reviewer": (
                "UPDATE native_video_chunks SET reviewer_run_id=?, "
                "status=?, error_json=? WHERE chunk_id=?"
            ),
            "adjudicator": (
                "UPDATE native_video_chunks SET adjudicator_run_id=?, "
                "status=?, error_json=? WHERE chunk_id=?"
            ),
        }[role]
        chunk_status = {"generator": "generator_complete", "blind_reviewer": "reviewer_complete", "adjudicator": "complete"}[role] if parsed else "failed"
        if parser_wrapper:
            connection.execute("UPDATE native_video_runs SET raw_output_json=json_set(raw_output_json, '$.parser_wrapper', ?) WHERE run_id=?", (parser_wrapper, run_id))
        connection.execute(
            chunk_update,
            (
                run_id,
                chunk_status,
                json.dumps({"error": error}) if error else None,
                chunk_row["chunk_id"],
            ),
        )
        attempt_update = {
            "generator": (
                "UPDATE native_video_attempts SET current_generator_run_id=?, "
                "status=?, updated_at=? WHERE attempt_id=?"
            ),
            "blind_reviewer": (
                "UPDATE native_video_attempts SET current_reviewer_run_id=?, "
                "status=?, updated_at=? WHERE attempt_id=?"
            ),
            "adjudicator": (
                "UPDATE native_video_attempts SET current_adjudicator_run_id=?, "
                "status=?, updated_at=? WHERE attempt_id=?"
            ),
        }[role]
        connection.execute(
            attempt_update,
            (
                run_id,
                "running" if parsed else "failed",
                utc_now(),
                attempt_id,
            ),
        )
    return run_id


def _sample_receipt_errors(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    chunks: list[sqlite3.Row],
    run_ids: dict[tuple[str, str], str],
    review_mode: str | None = None,
) -> list[tuple[str, str]]:
    """Return per-chunk receipt failures; no receipt means unverified."""
    errors: list[tuple[str, str]] = []
    mode = normalize_review_mode(review_mode, legacy_default=True)
    connection.row_factory = sqlite3.Row
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        try:
            chunk_start = float(chunk["start_seconds"])
            chunk_end = float(chunk["end_seconds"])
            if (
                not math.isfinite(chunk_start)
                or not math.isfinite(chunk_end)
                or chunk_end <= chunk_start
            ):
                raise ValueError("invalid chunk range")
        except (TypeError, ValueError):
            errors.append((chunk_id, "chunk range is invalid for sample receipt"))
            continue
        receipts: list[tuple[str, tuple[Any, ...]]] = []
        expected_roles = list(_base_roles_for_review_mode(mode))
        if mode == LEGACY_REVIEW_MODE:
            # ROLE_ORDER is already the exact historical order.
            expected_roles = list(ROLE_ORDER)
        elif mode == "conflict_review":
            generator_id = run_ids.get((chunk_id, "generator"))
            reviewer_id = run_ids.get((chunk_id, "blind_reviewer"))
            if generator_id and reviewer_id:
                try:
                    generator_row = connection.execute(
                        "SELECT parsed_output_json FROM native_video_runs WHERE run_id=?",
                        (generator_id,),
                    ).fetchone()
                    reviewer_row = connection.execute(
                        "SELECT parsed_output_json FROM native_video_runs WHERE run_id=?",
                        (reviewer_id,),
                    ).fetchone()
                    generator_report = strict_json_loads(
                        generator_row[0] if generator_row else ""
                    )
                    reviewer_report = strict_json_loads(
                        reviewer_row[0] if reviewer_row else ""
                    )
                    local_conflicts = compare_reports(
                        generator_report,
                        reviewer_report,
                        identity.source_sha256,
                        identity.source_sha256,
                    )
                    if _chunk_needs_adjudication(
                        generator_report,
                        reviewer_report,
                        local_conflicts,
                    ):
                        expected_roles.append("adjudicator")
                except (ContractError, TypeError, ValueError, json.JSONDecodeError):
                    # The report/pointer validators below provide the precise
                    # failure; do not guess that an adjudicator is required.
                    pass
        for role in expected_roles:
            role_error_count = len(errors)
            run_id = run_ids.get((chunk_id, role))
            if not run_id:
                errors.append((chunk_id, f"missing {role} run for sample receipt"))
                continue
            row = connection.execute(
                """SELECT source_sha256,chunk_id,runtime_config_json,status,
                          sample_count,sample_times_json,
                          sample_fps,sample_plan_sha256,sample_width,sample_height,sample_pixels_sha256,
                          decode_ms,preprocess_ms,generate_ms,output_tokens,peak_vram_mb,
                          gpu_utilization_percent,model_load_count,raw_output_json
                   FROM native_video_runs WHERE run_id=?""",
                (run_id,),
            ).fetchone()
            if row is None:
                errors.append((chunk_id, f"run {run_id} is missing from sample receipt lookup"))
                continue
            try:
                times = strict_json_loads(row["sample_times_json"] or "null")
                runtime = strict_json_loads(row["runtime_config_json"] or "{}")
                raw_output = strict_json_loads(row["raw_output_json"] or "{}")
                if (
                    not isinstance(times, list)
                    or not isinstance(runtime, dict)
                    or not isinstance(raw_output, dict)
                ):
                    raise TypeError("receipt JSON has the wrong type")
                sample_count = int(row["sample_count"])
                sample_fps = float(row["sample_fps"])
                sample_width = int(row["sample_width"])
                sample_height = int(row["sample_height"])
                runtime_fps = float(runtime["fps"])
                runtime_start = float(runtime["chunk_start_seconds"])
                runtime_end = float(runtime["chunk_end_seconds"])
                runtime_max_edge = int(runtime["model_input_max_edge"])
                numeric_times = tuple(float(value) for value in times)
                decoder = raw_output.get("decoder")
                prompt_context = _prompt_context_from_runtime(runtime)
            except (
                KeyError,
                TypeError,
                ValueError,
                json.JSONDecodeError,
            ):
                errors.append((chunk_id, f"{role} sample receipt is not valid JSON"))
                continue
            if (
                not row["sample_plan_sha256"]
                or not row["sample_pixels_sha256"]
                or not decoder
            ):
                errors.append((chunk_id, f"{role} sample receipt is incomplete"))
                continue
            if row["status"] != "parsed" or raw_output.get("returncode") != 0:
                errors.append(
                    (chunk_id, f"{role} parsed run has a non-success raw returncode")
                )
            raw_receipt_checks = {
                "sample_count": sample_count,
                "sample_plan_sha256": row["sample_plan_sha256"],
                "sample_width": sample_width,
                "sample_height": sample_height,
                "sample_pixels_sha256": row["sample_pixels_sha256"],
                "decode_ms": row["decode_ms"],
                "preprocess_ms": row["preprocess_ms"],
                "generate_ms": row["generate_ms"],
                "output_tokens": row["output_tokens"],
                "peak_vram_mb": row["peak_vram_mb"],
                "gpu_utilization_percent": row["gpu_utilization_percent"],
                "model_load_count": row["model_load_count"],
            }
            for key, expected in raw_receipt_checks.items():
                if raw_output.get(key) != expected:
                    errors.append(
                        (chunk_id, f"{role} raw receipt {key} differs from its run column")
                    )
            try:
                raw_times = tuple(
                    float(value)
                    for value in raw_output.get("sample_times", [])
                )
                raw_sample_fps = float(raw_output.get("sample_fps"))
            except (TypeError, ValueError):
                errors.append(
                    (chunk_id, f"{role} raw receipt timing values are invalid")
                )
            else:
                if (
                    len(raw_times) != len(numeric_times)
                    or any(
                        abs(actual - expected) > 1e-9
                        for actual, expected in zip(raw_times, numeric_times)
                    )
                    or abs(raw_sample_fps - sample_fps) > 1e-9
                ):
                    errors.append(
                        (chunk_id, f"{role} raw receipt timing differs from its run columns")
                    )
            if (
                sample_count <= 0
                or sample_count > MODEL_VISIBLE_FRAME_LIMIT
                or sample_count != len(numeric_times)
            ):
                errors.append((chunk_id, f"{role} sample_count does not match sample_times"))
            manifest_source_times = tuple(
                float(item["source_seconds"])
                for item in prompt_context.sample_manifest
            )
            manifest_local_times = tuple(
                float(item["local_seconds"])
                for item in prompt_context.sample_manifest
            )
            if (
                len(manifest_source_times) != len(numeric_times)
                or any(
                    abs(actual - expected) > 1e-9
                    for actual, expected in zip(manifest_source_times, numeric_times)
                )
                or any(
                    abs(local - (source - chunk_start)) > 1e-9
                    for local, source in zip(manifest_local_times, numeric_times)
                )
            ):
                errors.append((chunk_id, f"{role} sample manifest differs from receipt timing"))
            timing_invalid = (
                not math.isfinite(sample_fps)
                or sample_fps <= 0
                or not math.isfinite(runtime_fps)
                or runtime_fps <= 0
                or not math.isfinite(runtime_start)
                or not math.isfinite(runtime_end)
                or any(
                    not math.isfinite(value) or value < 0
                    for value in numeric_times
                )
                or any(
                    current <= previous
                    for previous, current in zip(
                        numeric_times,
                        numeric_times[1:],
                    )
                )
            )
            if timing_invalid:
                errors.append((chunk_id, f"{role} sample timing values are invalid"))
                continue
            calculated = sampling_plan_sha256(numeric_times, sample_fps)
            if calculated != row["sample_plan_sha256"]:
                errors.append((chunk_id, f"{role} sample_plan_sha256 does not match sample_times/sample_fps"))
            if (
                len(str(row["sample_plan_sha256"])) != 64
                or any(
                    character not in "0123456789abcdef"
                    for character in str(row["sample_plan_sha256"]).lower()
                )
            ):
                errors.append((chunk_id, f"{role} sample_plan_sha256 is not SHA-256"))
            if (
                len(str(row["sample_pixels_sha256"])) != 64
                or any(
                    character not in "0123456789abcdef"
                    for character in str(row["sample_pixels_sha256"]).lower()
                )
            ):
                errors.append((chunk_id, f"{role} sample_pixels_sha256 is not SHA-256"))
            if row["source_sha256"] != identity.source_sha256 or row["chunk_id"] != chunk_id:
                errors.append((chunk_id, f"{role} source or chunk identity differs"))
            if (
                abs(runtime_start - chunk_start) > 1e-6
                or abs(runtime_end - chunk_end) > 1e-6
            ):
                errors.append((chunk_id, f"{role} runtime chunk range differs"))
            try:
                (
                    expected_count,
                    expected_times,
                    expected_effective_fps,
                ) = _expected_sample_plan(
                    chunk_start,
                    chunk_end,
                    runtime_fps,
                )
            except ValueError as exc:
                errors.append(
                    (chunk_id, f"{role} expected sample plan is invalid: {exc}")
                )
                continue
            if (
                sample_count != expected_count
                or len(numeric_times) != len(expected_times)
                or any(
                    abs(actual - expected) > 1e-6
                    for actual, expected in zip(
                        numeric_times,
                        expected_times,
                    )
                )
            ):
                errors.append(
                    (chunk_id, f"{role} sample_times do not match the chunk sampling plan")
                )
            if abs(sample_fps - expected_effective_fps) > 1e-5:
                errors.append(
                    (chunk_id, f"{role} sample_fps does not match the chunk sampling plan")
                )
            if (
                not 64 <= runtime_max_edge <= MAX_MODEL_INPUT_EDGE
                or sample_width < 2
                or sample_height < 2
                or max(sample_width, sample_height) > runtime_max_edge
            ):
                errors.append((chunk_id, f"{role} sample dimensions are invalid"))
            if len(errors) == role_error_count:
                receipts.append((role, (
                    row["source_sha256"],
                    round(runtime_fps, 9),
                    sample_count,
                    tuple(round(value, 9) for value in numeric_times),
                    round(sample_fps, 9),
                    row["sample_plan_sha256"],
                    sample_width,
                    sample_height,
                    row["sample_pixels_sha256"],
                    prompt_context.canvas_layout,
                    prompt_context.canvas_per_frame,
                    prompt_context.canvas_version,
                    prompt_context.role_schema_sha256,
                )))
        if len(receipts) == len(expected_roles):
            first = receipts[0][1]
            for role, receipt in receipts[1:]:
                if receipt != first:
                    errors.append((chunk_id, f"{role} sample receipt differs from {receipts[0][0]}"))
    return errors


def _call_backend(backend: Any, **kwargs: Any) -> BackendResult:
    try:
        return backend.run(**kwargs)
    except Exception as exc:
        return _failed_result(exc)


def _execute_pass(backend: Any, requests: list[dict[str, Any]]) -> list[BackendResult]:
    """Use one persistent model worker per pass when the backend provides it."""
    if not requests:
        return []
    run_pass = getattr(backend, "run_pass", None)
    if callable(run_pass):
        try:
            results = list(run_pass(requests))
        except Exception as exc:
            return [_failed_result(exc) for _ in requests]
        if len(results) != len(requests):
            error = RuntimeError(
                "backend pass response count mismatch: "
                f"expected {len(requests)}, got {len(results)}"
            )
            return [_failed_result(error) for _ in requests]
        return results
    return [_call_backend(backend, **request) for request in requests]


def _request_id(attempt_id: str, chunk_id: str, role: str) -> str:
    return f"{attempt_id}:{chunk_id}:{role}"


def _estimate_decoded_cache_bytes(plan: list[dict[str, Any]], *, fps: float, max_edge: int) -> int:
    total = 0
    for chunk in plan:
        samples, _, _ = _expected_sample_plan(
            float(chunk["start_seconds"]),
            float(chunk["end_seconds"]),
            fps,
        )
        total += samples * int(max_edge) * int(max_edge) * 3
    return total


def _cohort_paths(
    path_plans: list[tuple[Path, list[dict[str, Any]]]],
    *,
    fps: float,
    max_edge: int,
    max_videos: int,
    max_cache_bytes: int,
) -> list[list[Path]]:
    if max_videos <= 0 or max_cache_bytes <= 0:
        raise ValueError("cohort video and cache limits must be positive")
    cohorts: list[list[Path]] = []
    current: list[Path] = []
    current_bytes = 0
    for path, plan in path_plans:
        estimate = _estimate_decoded_cache_bytes(plan, fps=fps, max_edge=max_edge)
        if estimate > max_cache_bytes:
            raise ValueError(f"single video decoded-cache estimate exceeds cohort limit: {path.name}")
        if current and (len(current) >= max_videos or current_bytes + estimate > max_cache_bytes):
            cohorts.append(current)
            current = []
            current_bytes = 0
        current.append(path)
        current_bytes += estimate
    if current:
        cohorts.append(current)
    return cohorts


def _database_run_dir(connection: sqlite3.Connection) -> Path:
    row = connection.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        return Path.cwd() / "results"
    return Path(str(row[2])).resolve().parent


def _canonical_attempt_id(attempt_id: str) -> str:
    try:
        parsed = uuid.UUID(str(attempt_id))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("attempt_id must be a canonical UUID") from exc
    canonical = str(parsed)
    if str(attempt_id) != canonical:
        raise ValueError("attempt_id must be a lowercase canonical UUID")
    return canonical


def _path_is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", lambda: False)
    return path.is_symlink() or bool(is_junction())


def _sample_cache_root(
    connection: sqlite3.Connection,
    *,
    create: bool = False,
) -> Path:
    database_dir = _database_run_dir(connection).resolve()
    raw_root = database_dir / ".native-video-cache"
    if _path_is_link(raw_root):
        raise RuntimeError("sample cache root must not be a link or junction")
    if create:
        raw_root.mkdir(parents=False, exist_ok=True)
        if _path_is_link(raw_root):
            raise RuntimeError("sample cache root became a link or junction")
    if raw_root.exists():
        if not raw_root.is_dir():
            raise RuntimeError("sample cache root is not a directory")
        resolved = raw_root.resolve(strict=True)
    else:
        resolved = raw_root.absolute()
    if resolved.parent != database_dir:
        raise RuntimeError("sample cache root escaped the database directory")
    return resolved


def _sample_cache_dir(connection: sqlite3.Connection, attempt_id: str) -> Path:
    canonical_attempt_id = _canonical_attempt_id(attempt_id)
    cache_root = _sample_cache_root(connection, create=True)
    cache_dir = cache_root / canonical_attempt_id
    if cache_dir.parent != cache_root:
        raise RuntimeError("sample cache path escaped its fixed root")
    return cache_dir


def _sample_cache_receipt_expectation(cache_path: Path) -> dict[str, Any]:
    metadata_path = cache_path.with_suffix(cache_path.suffix + ".json")
    if (
        not metadata_path.is_file()
        or metadata_path.stat().st_size > 64 * 1024
    ):
        raise RuntimeError("sample cache receipt metadata is missing or oversized")
    metadata = strict_json_loads(metadata_path.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise RuntimeError("sample cache receipt metadata must be an object")
    shape = metadata.get("shape")
    if (
        not isinstance(shape, list)
        or len(shape) != 4
        or any(isinstance(value, bool) or not isinstance(value, int) for value in shape)
    ):
        raise RuntimeError("sample cache receipt shape is invalid")
    expectation = {
        "sample_count": shape[0],
        "sample_times": metadata.get("sample_times"),
        "sample_fps": metadata.get("sample_fps"),
        "sample_plan_sha256": metadata.get("sample_plan_sha256"),
        "sample_width": shape[3],
        "sample_height": shape[2],
        "sample_pixels_sha256": metadata.get("sample_pixels_sha256"),
    }
    if (
        not isinstance(expectation["sample_times"], list)
        or len(expectation["sample_times"]) != expectation["sample_count"]
        or not isinstance(expectation["sample_plan_sha256"], str)
        or not isinstance(expectation["sample_pixels_sha256"], str)
    ):
        raise RuntimeError("sample cache receipt metadata is incomplete")
    return expectation


def _chunk_prompt_context(
    cache_path: Path,
    chunk: Mapping[str, Any],
) -> ChunkPromptContext:
    import numpy as np

    expectation = _sample_cache_receipt_expectation(cache_path)
    sample_times = tuple(float(value) for value in expectation["sample_times"])
    frame_ids = frame_ids_for_count(int(expectation["sample_count"]))
    chunk_start = float(chunk["start_seconds"])
    manifest = tuple(
        {
            "frame_id": frame_id,
            "sample_index": index,
            "local_seconds": round(source_seconds - chunk_start, 9),
            "source_seconds": round(source_seconds, 9),
        }
        for index, (frame_id, source_seconds) in enumerate(zip(frame_ids, sample_times))
    )
    cache = np.load(cache_path, allow_pickle=False)
    canvas = classify_canvas_layout(cache)
    if len(canvas.per_frame) != len(frame_ids):
        raise RuntimeError("canvas preflight frame count differs from sample receipt")
    schema, schema_sha = _validated_dynamic_role_schema(
        frame_ids,
        canvas_layout=canvas.aggregate,
    )
    return ChunkPromptContext(
        frame_ids=frame_ids,
        sample_manifest=manifest,
        canvas_layout=canvas.aggregate,
        canvas_per_frame=canvas.per_frame,
        canvas_version=canvas.version,
        role_schema=schema,
        role_schema_sha256=schema_sha,
    )


def _validated_dynamic_role_schema(
    frame_ids: tuple[str, ...],
    *,
    canvas_layout: str | None = None,
) -> tuple[dict[str, Any], str]:
    schema = role_report_json_schema(frame_ids, canvas_layout=canvas_layout)
    schema_sha = json_sha256(schema)
    if schema_sha not in _VALIDATED_DYNAMIC_SCHEMA_SHA256:
        Draft202012Validator.check_schema(schema)
        _VALIDATED_DYNAMIC_SCHEMA_SHA256.add(schema_sha)
    return schema, schema_sha


def _planned_prompt_context(
    chunk: Mapping[str, Any],
    fps: float,
) -> ChunkPromptContext:
    _, sample_times, _ = _expected_sample_plan(
        float(chunk["start_seconds"]),
        float(chunk["end_seconds"]),
        fps,
    )
    frame_ids = frame_ids_for_count(len(sample_times))
    chunk_start = float(chunk["start_seconds"])
    manifest = tuple(
        {
            "frame_id": frame_id,
            "sample_index": index,
            "local_seconds": round(source_seconds - chunk_start, 9),
            "source_seconds": round(source_seconds, 9),
        }
        for index, (frame_id, source_seconds) in enumerate(zip(frame_ids, sample_times))
    )
    schema, schema_sha = _validated_dynamic_role_schema(frame_ids)
    return ChunkPromptContext(
        frame_ids=frame_ids,
        sample_manifest=manifest,
        canvas_layout="unknown",
        canvas_per_frame=tuple("unknown" for _ in frame_ids),
        canvas_version=CANVAS_LAYOUT_VERSION,
        role_schema=schema,
        role_schema_sha256=schema_sha,
    )


def _attempt_schema_bundle(
    plan: Sequence[Mapping[str, Any]],
    fps: float,
    review_mode: str | None = None,
) -> dict[str, Any]:
    chunks: list[dict[str, Any]] = []
    for chunk in sorted(plan, key=lambda item: int(item["chunk_index"])):
        frame_count, _, _ = _expected_sample_plan(
            float(chunk["start_seconds"]),
            float(chunk["end_seconds"]),
            fps,
        )
        frame_ids = frame_ids_for_count(frame_count)
        schema, schema_sha = _validated_dynamic_role_schema(frame_ids)
        chunks.append(
            {
                "chunk_index": int(chunk["chunk_index"]),
                "frame_ids": list(frame_ids),
                "role_schema_sha256": schema_sha,
            }
        )
    bundle = {
        "contract_version": SCHEMA_VERSION,
        "role_schema_template": ROLE_REPORT_JSON_SCHEMA_TEMPLATE,
        "aggregate_schema": AGGREGATE_REPORT_JSON_SCHEMA,
        "chunks": chunks,
    }
    # Keep the historical attempt identity byte-for-byte compatible for old
    # callers/rows.  Explicit new modes get their own immutable attempt hash,
    # so resume cannot silently reuse a differently reviewed artifact.
    mode = normalize_review_mode(review_mode, legacy_default=True)
    if mode != LEGACY_REVIEW_MODE:
        bundle["review_mode"] = mode
        bundle["review_mode_version"] = REVIEW_MODE_VERSION
    return bundle


def current_generation_freshness_errors(
    connection: sqlite3.Connection,
    *,
    require_current_reports: bool = True,
) -> list[str]:
    """Validate the immutable generation identity used by cached rejudge/build.

    This is the single freshness gate shared by ``rejudge_native_video_v8``
    and the standalone Retrieval v2 builder.  It deliberately evaluates the
    current report/attempt cohort from the database itself instead of trusting
    a caller-supplied summary.  In particular, the dynamic schema hash must be
    reconstructed with the persisted review mode; omitting that mode would
    incorrectly reject valid ``fast``/``standard``/``conflict_review`` rows.

    The gate is read-only.  Callers decide whether to fail closed with
    ``requires_fresh_inference`` and must run their receipt/audit/database-SHA
    gates alongside this check before publishing output.
    """

    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        """
        SELECT a.*
        FROM native_video_reports r
        JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
        WHERE r.is_current=1
        ORDER BY a.relative_path,a.attempt_id
        """
    ).fetchall()
    errors: list[str] = []
    if require_current_reports and not rows:
        errors.append("no current report/attempt cohort")
    for row in rows:
        identity = str(row["relative_path"])
        attempt_id = str(row["attempt_id"])
        try:
            chunks = _load_chunks(connection, attempt_id)
        except (sqlite3.Error, TypeError, ValueError) as exc:
            errors.append(f"{identity}: current attempt chunks cannot be loaded: {exc}")
            continue
        try:
            plan = strict_json_loads(row["segment_plan_json"])
            if not isinstance(plan, list):
                raise TypeError("segment_plan_json must be an array")
            review_mode = _attempt_review_mode(connection, row, chunks)
            expected_schema_sha = json_sha256(
                _attempt_schema_bundle(plan, float(row["fps"]), review_mode)
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"{identity}: current dynamic schema cannot be reconstructed: {exc}")
            continue
        if str(row["prompt_sha256"]) != PROMPT_SHA256:
            errors.append(
                f"{identity}: stale generation prompt (requires current PROMPT_SHA256)"
            )
        if str(row["schema_sha256"]) != expected_schema_sha:
            errors.append(
                f"{identity}: stale dynamic schema bundle (requires current schema SHA)"
            )
        try:
            max_tokens = int(row["max_tokens"])
        except (TypeError, ValueError):
            max_tokens = None
        if max_tokens != DEFAULT_MAX_TOKENS:
            errors.append(
                f"{identity}: stale max-token generation profile "
                f"({max_tokens!r} != {DEFAULT_MAX_TOKENS})"
            )

        # A persisted run may carry a forged or stale profile even when the
        # attempt columns above still look current.  Reuse the existing
        # profile comparison so backend/decoder/fps/temperature/segment plan
        # and role identity remain closed under the same gate.
        try:
            # The attempt table intentionally stores immutable source/model
            # identity while each run carries the complete generation profile
            # (decoder, backend, geometry, and model-input limits).  Reuse the
            # persisted profile for fields that are explicitly configurable by
            # callers, but anchor the production max-token gate to the current
            # DEFAULT_MAX_TOKENS.  Prompt/schema are likewise anchored above.
            reference_run = connection.execute(
                """
                SELECT runtime_config_json
                FROM native_video_runs
                WHERE attempt_id=?
                ORDER BY CASE role WHEN 'generator' THEN 0
                                   WHEN 'blind_reviewer' THEN 1
                                   ELSE 2 END, run_id
                LIMIT 1
                """,
                (attempt_id,),
            ).fetchone()
            if reference_run is None:
                raise ValueError("current attempt has no model run")
            reference_runtime = strict_json_loads(
                reference_run["runtime_config_json"] or "{}"
            )
            if not isinstance(reference_runtime, dict):
                raise TypeError("runtime_config_json must be an object")
            # SQLite stores ``runtime["config"]`` as the run's canonical JSON
            # payload (not the outer runtime envelope).
            profile = reference_runtime
            config = RuntimeConfig(
                fps=float(profile["fps"]),
                max_tokens=DEFAULT_MAX_TOKENS,
                temperature=float(profile["temperature"]),
                thinking_mode=str(profile["thinking_mode"]),
                backend_entrypoint=str(profile["backend_entrypoint"]),
                backend_version=str(profile["backend_version"]),
                decoder_policy=str(profile["decoder_policy"]),
                python_version=str(profile["python_version"]),
                segment_policy=str(profile["segment_policy"]),
                chunk_seconds=float(profile["chunk_seconds"]),
                overlap_seconds=float(profile["overlap_seconds"]),
                segment_plan_sha256=chunk_plan_sha256(plan),
                primary_model_id=str(row["primary_model_id"]),
                primary_model_revision=str(row["primary_model_revision"]),
                review_model_id=str(row["review_model_id"]),
                review_model_revision=str(row["review_model_revision"]),
                prompt_sha256=PROMPT_SHA256,
                schema_sha256=expected_schema_sha,
                model_input_max_edge=int(profile["model_input_max_edge"]),
                review_mode=review_mode,
            )
            profile_errors = _current_generation_profile_errors(
                connection,
                row,
                chunks,
                config,
                require_complete=True,
            )
            errors.extend(f"{identity}: {detail}" for detail in profile_errors)
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            errors.append(f"{identity}: generation profile cannot be replayed: {exc}")
    return list(dict.fromkeys(errors))


def _remove_sample_cache_dir(connection: sqlite3.Connection, cache_dir: Path) -> None:
    cache_root = _sample_cache_root(connection)
    expected = cache_root / _canonical_attempt_id(cache_dir.name)
    if cache_dir.absolute() != expected.absolute():
        raise RuntimeError("refusing to remove an unrecognized sample cache path")
    if not cache_dir.exists():
        return
    if _path_is_link(cache_dir):
        raise RuntimeError("refusing to recursively remove a linked sample cache directory")
    resolved = cache_dir.resolve(strict=True)
    if resolved.parent != cache_root:
        raise RuntimeError("refusing to remove a sample cache outside its fixed root")
    shutil.rmtree(resolved)


def _cleanup_sample_caches(function: Any) -> Any:
    """Remove caches created by one clip/cohort even when processing raises."""
    @wraps(function)
    def wrapped(connection: sqlite3.Connection, *args: Any, **kwargs: Any) -> Any:
        active = _ACTIVE_SAMPLE_CACHE_DIRS.get()
        owns_scope = active is None
        token = None
        if owns_scope:
            active = set()
            token = _ACTIVE_SAMPLE_CACHE_DIRS.set(active)
        try:
            return function(connection, *args, **kwargs)
        finally:
            if owns_scope:
                if active is None or token is None:
                    raise RuntimeError("sample-cache cleanup scope was not initialized")
                cleanup_error: Exception | None = None
                for cache_dir in tuple(active):
                    try:
                        _remove_sample_cache_dir(connection, cache_dir)
                    except Exception as exc:
                        cleanup_error = cleanup_error or exc
                _ACTIVE_SAMPLE_CACHE_DIRS.reset(token)
                if cleanup_error is not None and sys.exc_info()[0] is None:
                    raise cleanup_error

    return wrapped


def _prepare_sample_caches(
    connection: sqlite3.Connection,
    *,
    attempt_id: str,
    path: Path,
    identity: ClipIdentity,
    chunks: list[sqlite3.Row],
    config: RuntimeConfig,
) -> tuple[dict[str, Path], dict[str, str], Path]:
    try:
        from scripts.native_video_mlx_runner import read_video_interval, write_memory_video_cache
    except ModuleNotFoundError:
        from native_video_mlx_runner import read_video_interval, write_memory_video_cache

    cache_dir = _sample_cache_dir(connection, attempt_id)
    cache_dir.mkdir(parents=True, exist_ok=True)
    if _path_is_link(cache_dir):
        raise RuntimeError("sample cache attempt directory must not be a link or junction")
    resolved_cache_dir = cache_dir.resolve(strict=True)
    if resolved_cache_dir.parent != _sample_cache_root(connection):
        raise RuntimeError("sample cache attempt directory escaped its fixed root")
    cache_dir = resolved_cache_dir
    active = _ACTIVE_SAMPLE_CACHE_DIRS.get()
    if active is not None:
        active.add(cache_dir)
    caches: dict[str, Path] = {}
    errors: dict[str, str] = {}
    if (
        identity.source_fingerprint is not None
        and _source_fingerprint(path) != identity.source_fingerprint
    ):
        detail = "source changed before sample decode"
        return (
            caches,
            {str(row["chunk_id"]): detail for row in chunks},
            cache_dir,
        )
    for chunk_row in chunks:
        chunk_id = str(chunk_row["chunk_id"])
        cache_path = cache_dir / f"chunk-{int(chunk_row['chunk_index']):04d}.rgb24.npy"
        try:
            memory = read_video_interval(
                path,
                start_seconds=float(chunk_row["start_seconds"]),
                end_seconds=float(chunk_row["end_seconds"]),
                fps=config.fps,
                max_edge=config.model_input_max_edge,
            )
            write_memory_video_cache(
                memory,
                cache_path,
                source_sha256=identity.source_sha256,
                clip_id=identity.clip_id,
                chunk_id=chunk_id,
                segment_plan_sha256=config.segment_plan_sha256,
                requested_fps=config.fps,
            )
            caches[chunk_id] = cache_path
        except Exception as exc:
            errors[chunk_id] = f"{type(exc).__name__}: {exc}"
    if (
        identity.source_fingerprint is not None
        and _source_fingerprint(path) != identity.source_fingerprint
    ):
        detail = "source changed during sample decode"
        errors.update({str(row["chunk_id"]): detail for row in chunks})
    return caches, errors, cache_dir


def _runtime_config_for(
    *,
    plan: list[dict[str, Any]],
    backend_entrypoint: str,
    backend_version: str,
    decoder_policy: str,
    python_version: str,
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    fps: float,
    max_tokens: int,
    temperature: float,
    thinking_mode: str,
    segment_policy: str,
    chunk_seconds: float,
    overlap_seconds: float,
    max_edge: int,
    review_mode: str | None = None,
) -> RuntimeConfig:
    normalized_mode = normalize_review_mode(review_mode, legacy_default=True)
    plan_sha = chunk_plan_sha256(plan)
    prompt_sha = PROMPT_SHA256
    schema_bundle = _attempt_schema_bundle(plan, fps, normalized_mode)
    return RuntimeConfig(
        fps=float(fps), max_tokens=int(max_tokens), temperature=float(temperature), thinking_mode=thinking_mode,
        backend_entrypoint=backend_entrypoint, backend_version=backend_version, decoder_policy=decoder_policy,
        python_version=python_version, segment_policy=segment_policy, chunk_seconds=float(chunk_seconds),
        overlap_seconds=float(overlap_seconds), segment_plan_sha256=plan_sha,
        primary_model_id=primary_model[0], primary_model_revision=primary_model[1],
        review_model_id=review_model[0], review_model_revision=review_model[1],
        prompt_sha256=prompt_sha,
        schema_sha256=json_sha256(schema_bundle),
        model_input_max_edge=int(max_edge),
        review_mode=normalized_mode,
    )


def _parse_result(
    result: BackendResult,
    duration: float,
    *,
    context: ChunkPromptContext,
    generator: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
    role: str = "generator",
) -> tuple[
    dict[str, Any] | None,
    str | None,
    str | None,
    tuple[str, ...],
    tuple[str, ...],
]:
    """Parse, canonically normalize safe sets, then strictly validate."""

    canonicalization: tuple[str, ...] = ()
    try:
        if result.returncode:
            detail = _backend_failure_detail(result)
            return None, detail, None, (detail,), canonicalization
        candidate = parse_response(result.stdout)
        report, canonicalization = canonicalize_role_report(
            candidate.report,
            frame_ids=context.frame_ids,
            duration_seconds=duration,
        )
        errors = validate_role_report(
            report,
            duration,
            frame_ids=context.frame_ids,
            deterministic_canvas_layout=context.canvas_layout,
        )
        if role == "adjudicator":
            if generator is None or reviewer is None:
                errors.append("adjudicator inputs are missing")
            else:
                errors.extend(
                    adjudicator_consistency_errors(
                        generator,
                        reviewer,
                        report,
                    )
                )
        if errors:
            return None, "; ".join(errors), None, tuple(errors), canonicalization
        return report, None, candidate.wrapper, (), canonicalization
    except (ContractError, json.JSONDecodeError) as exc:
        return None, str(exc), None, (str(exc),), canonicalization


def _fast_execution_is_complete(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    chunks: list[sqlite3.Row],
    run_ids: Mapping[tuple[str, str], str],
    final_status: str,
    final_report: Mapping[str, Any] | None,
    conflicts: Sequence[tuple[str | None, Conflict]],
) -> bool:
    """Return whether a fast run completed its generator-only execution.

    Fast mode intentionally has no reviewer.  Its semantic result therefore
    remains ``unverified`` and the downstream editing policy keeps the index
    recall-only.  That semantic status must not be confused with execution
    completeness: a successful generator-only run still needs a ``completed``
    attempt so the v9 acceptance gate can consume it.  Keep this gate strict
    and fail closed for malformed or mixed-role state; incomplete runs remain
    ``partial``/``failed`` and cannot be promoted by the standalone builder.
    """

    if (
        final_status != "unverified"
        or not isinstance(final_report, Mapping)
        or not chunks
    ):
        return False
    try:
        attempt = _load_attempt(connection, attempt_id)
        if _attempt_review_mode(connection, attempt, chunks) != "fast":
            return False

        expected = {
            (str(chunk["chunk_id"]), "generator")
            for chunk in chunks
        }
        if set(run_ids) != expected:
            return False
        if attempt["current_reviewer_run_id"] or attempt["current_adjudicator_run_id"]:
            return False
        if any(
            _run_id_for_role(chunk, role)
            for chunk in chunks
            for role in ("blind_reviewer", "adjudicator")
        ):
            return False
        if conflicts:
            return False

        pointer_errors, pointer_run_ids = _current_role_pointer_errors(
            connection,
            attempt,
            chunks,
            review_mode="fast",
        )
        if pointer_errors or set(pointer_run_ids) != expected:
            return False
        if _sample_receipt_errors(
            connection,
            identity=identity,
            chunks=chunks,
            run_ids=dict(run_ids),
            review_mode="fast",
        ):
            return False
    except (
        ContractError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        RuntimeError,
        json.JSONDecodeError,
        sqlite3.Error,
    ):
        return False
    return True


def _publish_report(
    connection: sqlite3.Connection,
    *,
    identity: ClipIdentity,
    attempt_id: str,
    run_ids: dict[tuple[str, str], str],
    final_status: str,
    final_report: dict[str, Any] | None,
    conflicts: list[tuple[str | None, Conflict]],
    update_attempt: bool = True,
    application_kind: str = "inference_publish",
) -> None:
    with connection:
        before_row = connection.execute(
            "SELECT final_status FROM native_video_reports WHERE clip_id=? AND attempt_id=?",
            (identity.clip_id, attempt_id),
        ).fetchone()
        status_before = str(before_row[0]) if before_row else None
        run_count_before = _attempt_run_count(connection, attempt_id)
        parsed_outputs_before = _attempt_parsed_outputs_sha256(connection, attempt_id)
        chunks = _load_chunks(connection, attempt_id)
        first_chunk_id = str(chunks[0]["chunk_id"]) if chunks else ""
        connection.execute("UPDATE native_video_reports SET is_current=0 WHERE clip_id=?", (identity.clip_id,))
        connection.execute(
            """INSERT INTO native_video_reports(
                clip_id,attempt_id,source_sha256,relative_path,generator_run_id,reviewer_run_id,adjudication_run_id,
                final_status,final_report_json,review_policy_sha256,is_current,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(clip_id,attempt_id) DO UPDATE SET source_sha256=excluded.source_sha256,
                relative_path=excluded.relative_path,generator_run_id=excluded.generator_run_id,
                reviewer_run_id=excluded.reviewer_run_id,adjudication_run_id=excluded.adjudication_run_id,
                final_status=excluded.final_status,final_report_json=excluded.final_report_json,
                review_policy_sha256=excluded.review_policy_sha256,
                is_current=1,updated_at=excluded.updated_at""",
            (
                identity.clip_id, attempt_id, identity.source_sha256, identity.relative_path,
                run_ids.get((first_chunk_id, "generator")),
                run_ids.get((first_chunk_id, "blind_reviewer")),
                run_ids.get((first_chunk_id, "adjudicator")),
                final_status, json.dumps(final_report, ensure_ascii=False) if final_report else None,
                review_policy_sha256(), 1, utc_now(), utc_now(),
            ),
        )
        connection.execute(
            """
            UPDATE native_video_editing_indexes
            SET is_current=0
            WHERE clip_id=? AND is_current=1
            """,
            (identity.clip_id,),
        )
        connection.execute("DELETE FROM native_video_segments WHERE clip_id=? AND attempt_id=?", (identity.clip_id, attempt_id))
        connection.execute("DELETE FROM native_video_conflicts WHERE clip_id=? AND attempt_id=?", (identity.clip_id, attempt_id))
        if final_report:
            for index, segment in enumerate(final_report.get("temporal_segments", [])):
                connection.execute("INSERT INTO native_video_segments VALUES (?,?,?,?,?,?)", (identity.clip_id, attempt_id, index, segment["start_seconds"], segment["end_seconds"], json.dumps(segment, ensure_ascii=False),))
        for index, (chunk_id, conflict) in enumerate(conflicts):
            connection.execute("INSERT INTO native_video_conflicts VALUES (?,?,?,?,?,?,?)", (identity.clip_id, attempt_id, chunk_id, index, conflict.kind, conflict.field, conflict.detail))
        run_count_after = _attempt_run_count(connection, attempt_id)
        parsed_outputs_after = _attempt_parsed_outputs_sha256(connection, attempt_id)
        _record_policy_application(
            connection,
            identity=identity,
            attempt_id=attempt_id,
            status_before=status_before,
            status_after=final_status,
            run_count_before=run_count_before,
            run_count_after=run_count_after,
            parsed_outputs_sha256_before=parsed_outputs_before,
            parsed_outputs_sha256_after=parsed_outputs_after,
            final_report=final_report,
            conflicts=conflicts,
            application_kind=application_kind,
            update_attempt=update_attempt,
        )
        if update_attempt:
            # Fast mode is generator-only by contract.  A valid generator
            # report is semantically unverified, but its execution is complete
            # once every chunk has a validated current generator run and
            # receipt.  Preserve the semantic/editing status; only the attempt
            # lifecycle status changes to completed for this strict case.
            fast_complete = _fast_execution_is_complete(
                connection,
                identity=identity,
                attempt_id=attempt_id,
                chunks=chunks,
                run_ids=run_ids,
                final_status=final_status,
                final_report=final_report,
                conflicts=conflicts,
            )
            status = (
                "completed"
                if fast_complete
                else (
                    "completed"
                    if final_report and final_status != "unverified"
                    else ("partial" if run_ids else "failed")
                )
            )
            connection.execute("UPDATE native_video_attempts SET status=?, updated_at=?, finished_at=? WHERE attempt_id=?", (status, utc_now(), utc_now(), attempt_id))


@_cleanup_sample_caches
def process_clip_batch(
    connection: sqlite3.Connection,
    *,
    paths: list[Path],
    root: Path,
    backend: Any,
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    fps: float = DEFAULT_FPS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = 0.0,
    thinking_mode: str = "disabled",
    segment_policy: str = "auto",
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE,
    source_root_id: str | None = None,
    resume: bool = False,
    precomputed_plans: dict[
        Path,
        tuple[float, list[dict[str, Any]], tuple[int, int, int, int]],
    ] | None = None,
    progress_completed_offset: int = 0,
    progress_video_total: int | None = None,
    review_mode: str | None = None,
) -> list[tuple[str, str]]:
    normalized_review_mode = normalize_review_mode(review_mode, legacy_default=True)
    validate_dual_model_identity(primary_model, review_model, normalized_review_mode)
    _validate_runtime_limits(
        fps=fps,
        max_tokens=max_tokens,
        temperature=temperature,
        chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds,
        max_edge=max_edge,
    )
    backend_entrypoint, backend_version, decoder_policy, python_version = _backend_provenance(backend)
    states: list[ClipWorkState] = []
    results: list[tuple[str, str] | None] = [None] * len(paths)
    logical_root_id = _resolve_source_root_id(connection, root, source_root_id)

    for index, path in enumerate(paths):
        precomputed = precomputed_plans.get(path) if precomputed_plans is not None else None
        if precomputed is None:
            probe, source_fingerprint = _stable_ffprobe(path)
            duration = probe["duration_seconds"]
        else:
            duration, _precomputed_plan, source_fingerprint = precomputed
        identity = clip_identity(
            path,
            root,
            duration,
            logical_root_id,
            expected_fingerprint=source_fingerprint,
        )
        plan = (
            precomputed[1]
            if precomputed is not None
            else build_chunk_plan(
                duration,
                policy=segment_policy,
                chunk_seconds=chunk_seconds,
                overlap_seconds=overlap_seconds,
            )
        )
        validate_chunk_plan(plan, duration)
        for chunk in plan:
            try:
                _expected_sample_plan(
                    float(chunk["start_seconds"]),
                    float(chunk["end_seconds"]),
                    fps,
                )
            except ValueError as exc:
                raise ValueError(
                    f"chunk {chunk['chunk_index']} has an invalid sample plan: "
                    f"{exc}; shorten --chunk-seconds or lower --fps"
                ) from exc
        config = _runtime_config_for(
            plan=plan, backend_entrypoint=backend_entrypoint, backend_version=backend_version,
            decoder_policy=decoder_policy, python_version=python_version, primary_model=primary_model,
            review_model=review_model, fps=fps, max_tokens=max_tokens, temperature=temperature,
            thinking_mode=thinking_mode, segment_policy=segment_policy, chunk_seconds=chunk_seconds,
            overlap_seconds=overlap_seconds, max_edge=max_edge,
            review_mode=normalized_review_mode,
        )
        if resume:
            status = _resume_status(
                connection, identity, primary_model, review_model, fps, max_tokens, temperature,
                thinking_mode, segment_policy, chunk_seconds, overlap_seconds, max_edge, backend,
                normalized_review_mode,
            )
            if status is not None:
                results[index] = (path.name, status)
                continue
        with connection:
            _upsert_root(connection, identity=identity, root=root)
        attempt_row = _find_resume_attempt(connection, identity, config) if resume else None
        if attempt_row is None:
            with connection:
                attempt_id, _chunk_ids = _create_attempt(connection, identity=identity, plan=plan, runtime_config=config)
        else:
            attempt_id = attempt_row["attempt_id"]
        chunks = _load_chunks(connection, attempt_id)
        attempt_row = _load_attempt(connection, str(attempt_id))
        cached = _load_cached_runs(connection, attempt_row, chunks, config)
        reports = {key: value[1] for key, value in cached.items()}
        run_ids = {key: value[0] for key, value in cached.items()}
        pending_roles = _base_roles_for_review_mode(normalized_review_mode)
        pending_chunks: list[sqlite3.Row] = []
        for row in chunks:
            chunk_id = str(row["chunk_id"])
            needs_base_role = any(
                (chunk_id, role) not in reports for role in pending_roles
            )
            needs_adjudication = False
            if (
                normalized_review_mode == "conflict_review"
                and (chunk_id, "adjudicator") not in reports
            ):
                generator = reports.get((chunk_id, "generator"))
                reviewer = reports.get((chunk_id, "blind_reviewer"))
                cached_conflicts = (
                    compare_reports(
                        generator,
                        reviewer,
                        identity.source_sha256,
                        identity.source_sha256,
                    )
                    if generator is not None and reviewer is not None
                    else []
                )
                needs_adjudication = _chunk_needs_adjudication(
                    generator,
                    reviewer,
                    cached_conflicts,
                )
            if needs_base_role or needs_adjudication:
                pending_chunks.append(row)
        sample_caches, sample_cache_errors, sample_cache_dir = _prepare_sample_caches(
            connection,
            attempt_id=attempt_id,
            path=path,
            identity=identity,
            chunks=pending_chunks,
            config=config,
        )
        prompt_contexts: dict[str, ChunkPromptContext] = {
            chunk_id: value[2]
            for (chunk_id, _role), value in cached.items()
        }
        for chunk_row in pending_chunks:
            chunk_id = str(chunk_row["chunk_id"])
            interrupted_context = prompt_contexts.get(chunk_id)
            if interrupted_context is None:
                prompt_contexts[chunk_id] = _planned_prompt_context(chunk_row, config.fps)
            cache_path = sample_caches.get(chunk_id)
            if cache_path is None or chunk_id in sample_cache_errors:
                continue
            try:
                decoded_context = _chunk_prompt_context(
                    cache_path,
                    chunk_row,
                )
                if (
                    interrupted_context is not None
                    and any(
                        (chunk_id, role) in reports for role in pending_roles
                    )
                    and interrupted_context.runtime_payload() != decoded_context.runtime_payload()
                ):
                    raise RuntimeError(
                        "decoded prompt context differs from the interrupted current runs"
                    )
                prompt_contexts[chunk_id] = decoded_context
            except Exception as exc:
                sample_cache_errors[chunk_id] = (
                    f"canvas/sample-manifest preflight failed: {type(exc).__name__}: {exc}"
                )
        states.append(
            ClipWorkState(
                path=path,
                identity=identity,
                attempt_id=attempt_id,
                chunks=chunks,
                config=config,
                reports=reports,
                run_ids=run_ids,
                conflicts=[],
                sample_caches=sample_caches,
                sample_cache_errors=sample_cache_errors,
                sample_cache_dir=sample_cache_dir,
                prompt_contexts=prompt_contexts,
            )
        )

    try:
        generation_pass = [("generator", primary_model)]
        if normalized_review_mode != "fast":
            generation_pass.append(("blind_reviewer", review_model))
        for role, model in generation_pass:
            pending: list[tuple[ClipWorkState, sqlite3.Row, str, dict[str, Any]]] = []
            for state in states:
                for chunk_row in state.chunks:
                    chunk_id = str(chunk_row["chunk_id"])
                    key = (chunk_id, role)
                    if key in state.reports:
                        continue
                    local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
                    context = state.prompt_contexts[chunk_id]
                    prompt = prompt_for_report(
                        local_duration,
                        sample_manifest=context.sample_manifest,
                        canvas_layout=context.canvas_layout,
                        canvas_version=context.canvas_version,
                        role=role,
                        global_start=float(chunk_row["start_seconds"]),
                        global_end=float(chunk_row["end_seconds"]),
                    )
                    cache_error = state.sample_cache_errors.get(chunk_id)
                    if cache_error:
                        result = _failed_result(RuntimeError(f"sample decode failed: {cache_error}"))
                        _record_run(
                            connection, identity=state.identity, attempt_id=state.attempt_id, chunk_row=chunk_row, role=role,
                            model_id=model[0], revision=model[1], prompt=prompt, config=state.config, backend_name=backend.__class__.__name__,
                            prompt_context=context,
                            result=result, parsed=None, status="failed", error=f"sample decode failed: {cache_error}",
                        )
                        continue
                    pending.append((state, chunk_row, prompt, {
                        "request_id": _request_id(state.attempt_id, chunk_id, role),
                        "role": role, "model_id": model[0], "revision": model[1], "video_path": state.path, "prompt": prompt,
                        "fps": state.config.fps, "max_tokens": state.config.max_tokens, "temperature": state.config.temperature,
                        "max_edge": state.config.model_input_max_edge, "thinking_mode": state.config.thinking_mode,
                        "chunk_id": chunk_id, "chunk_index": chunk_row["chunk_index"], "start_seconds": chunk_row["start_seconds"],
                        "end_seconds": chunk_row["end_seconds"], "source_sha256": state.identity.source_sha256,
                        "segment_plan_sha256": state.config.segment_plan_sha256, "clip_id": state.identity.clip_id,
                        "sample_cache_path": str(state.sample_caches[chunk_id]), "json_schema": context.role_schema,
                        "expected_sample_receipt": _sample_cache_receipt_expectation(
                            state.sample_caches[chunk_id]
                        ),
                    }))
            for (state, chunk_row, prompt, request), result in zip(pending, _execute_pass(backend, [item[3] for item in pending])):
                chunk_id = str(chunk_row["chunk_id"])
                key = (chunk_id, role)
                local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
                context = state.prompt_contexts[chunk_id]
                parsed, error, parser_wrapper, validation_errors, canonicalization = _parse_result(
                    result,
                    local_duration,
                    context=context,
                    role=role,
                )
                run_id = _record_run(
                    connection, identity=state.identity, attempt_id=state.attempt_id, chunk_row=chunk_row, role=role,
                    model_id=model[0], revision=model[1], prompt=prompt, config=state.config, backend_name=backend.__class__.__name__,
                    prompt_context=context,
                    result=result, parsed=parsed, status="parsed" if parsed else "failed", error=error, parser_wrapper=parser_wrapper,
                    canonicalization=canonicalization,
                )
                previous_run_id = run_id
                previous_output = result.stdout
                previous_errors = validation_errors
                for correction_attempt in range(1, MAX_CORRECTIVE_INFERENCE_ATTEMPTS + 1):
                    if parsed is not None or result.returncode != 0 or not previous_errors:
                        break
                    try:
                        correction_prompt = corrective_prompt_for_report(
                            prompt,
                            previous_output,
                            previous_errors,
                            attempt=correction_attempt,
                        )
                    except ValueError:
                        break
                    correction_request = dict(request)
                    correction_request["request_id"] = (
                        f"{request['request_id']}:correction:{correction_attempt}"
                    )
                    correction_request["prompt"] = correction_prompt
                    correction_result = _execute_pass(backend, [correction_request])[0]
                    (
                        correction_parsed,
                        correction_error,
                        correction_wrapper,
                        correction_errors,
                        correction_canonicalization,
                    ) = _parse_result(
                        correction_result,
                        local_duration,
                        context=context,
                        role=role,
                    )
                    correction_provenance = {
                        "version": CORRECTIVE_INFERENCE_VERSION,
                        "attempt": correction_attempt,
                        "previous_run_id": previous_run_id,
                        "base_prompt_sha256": hashlib.sha256(
                            prompt.encode("utf-8")
                        ).hexdigest(),
                        "validation_errors": list(previous_errors),
                        "previous_output_sha256": hashlib.sha256(
                            previous_output.encode("utf-8")
                        ).hexdigest(),
                    }
                    correction_run_id = _record_run(
                        connection,
                        identity=state.identity,
                        attempt_id=state.attempt_id,
                        chunk_row=chunk_row,
                        role=role,
                        model_id=model[0],
                        revision=model[1],
                        prompt=correction_prompt,
                        config=state.config,
                        backend_name=backend.__class__.__name__,
                        prompt_context=context,
                        result=correction_result,
                        parsed=correction_parsed,
                        status="parsed" if correction_parsed else "failed",
                        error=correction_error,
                        parser_wrapper=correction_wrapper,
                        canonicalization=correction_canonicalization,
                        corrective_inference=correction_provenance,
                    )
                    run_id = correction_run_id
                    parsed = correction_parsed
                    result = correction_result
                    previous_run_id = correction_run_id
                    previous_output = correction_result.stdout
                    previous_errors = correction_errors
                if parsed:
                    state.reports[key] = parsed
                    state.run_ids[key] = run_id

        for state in states:
            for chunk_row in state.chunks:
                chunk_id = str(chunk_row["chunk_id"])
                a_key, b_key = (chunk_id, "generator"), (chunk_id, "blind_reviewer")
                if a_key in state.reports and b_key in state.reports:
                    state.conflicts.extend(
                        (chunk_id, conflict)
                        for conflict in compare_reports(
                            state.reports[a_key], state.reports[b_key],
                            state.identity.source_sha256, state.identity.source_sha256,
                        )
                    )

        pending_adjudication: list[tuple[ClipWorkState, sqlite3.Row, str, dict[str, Any]]] = []
        for state in states:
            for chunk_row in state.chunks:
                chunk_id = str(chunk_row["chunk_id"])
                a_key, b_key, c_key = (chunk_id, "generator"), (chunk_id, "blind_reviewer"), (chunk_id, "adjudicator")
                if c_key in state.reports or a_key not in state.reports or b_key not in state.reports:
                    continue
                local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
                local_conflicts = [conflict for conflict_id, conflict in state.conflicts if conflict_id == chunk_id]
                if normalized_review_mode == "standard" or normalized_review_mode == "fast":
                    continue
                if normalized_review_mode == "conflict_review" and not _chunk_needs_adjudication(
                    state.reports[a_key],
                    state.reports[b_key],
                    local_conflicts,
                ):
                    continue
                context = state.prompt_contexts[chunk_id]
                prompt = prompt_for_adjudication(
                    local_duration, state.reports[a_key], state.reports[b_key], local_conflicts,
                    sample_manifest=context.sample_manifest,
                    canvas_layout=context.canvas_layout,
                    canvas_version=context.canvas_version,
                    global_start=float(chunk_row["start_seconds"]), global_end=float(chunk_row["end_seconds"]),
                )
                cache_error = state.sample_cache_errors.get(chunk_id)
                if cache_error:
                    result = _failed_result(RuntimeError(f"sample decode failed: {cache_error}"))
                    _record_run(
                        connection, identity=state.identity, attempt_id=state.attempt_id, chunk_row=chunk_row, role="adjudicator",
                        model_id=review_model[0], revision=review_model[1], prompt=prompt, config=state.config, backend_name=backend.__class__.__name__,
                        prompt_context=context,
                        result=result, parsed=None, status="failed", error=f"sample decode failed: {cache_error}",
                    )
                    continue
                pending_adjudication.append((state, chunk_row, prompt, {
                    "request_id": _request_id(state.attempt_id, chunk_id, "adjudicator"),
                    "role": "adjudicator", "model_id": review_model[0], "revision": review_model[1], "video_path": state.path,
                    "prompt": prompt, "fps": state.config.fps, "max_tokens": state.config.max_tokens,
                    "temperature": state.config.temperature, "max_edge": state.config.model_input_max_edge,
                    "thinking_mode": state.config.thinking_mode, "chunk_id": chunk_id, "chunk_index": chunk_row["chunk_index"],
                    "start_seconds": chunk_row["start_seconds"], "end_seconds": chunk_row["end_seconds"],
                    "source_sha256": state.identity.source_sha256, "segment_plan_sha256": state.config.segment_plan_sha256,
                    "clip_id": state.identity.clip_id, "sample_cache_path": str(state.sample_caches[chunk_id]),
                    "json_schema": context.role_schema,
                    "expected_sample_receipt": _sample_cache_receipt_expectation(
                        state.sample_caches[chunk_id]
                    ),
                }))
        for (state, chunk_row, prompt, request), result in zip(pending_adjudication, _execute_pass(backend, [item[3] for item in pending_adjudication])):
            chunk_id = str(chunk_row["chunk_id"])
            c_key = (chunk_id, "adjudicator")
            local_duration = float(chunk_row["end_seconds"]) - float(chunk_row["start_seconds"])
            context = state.prompt_contexts[chunk_id]
            parsed, error, parser_wrapper, validation_errors, canonicalization = _parse_result(
                result,
                local_duration,
                context=context,
                generator=state.reports.get((chunk_id, "generator")),
                reviewer=state.reports.get((chunk_id, "blind_reviewer")),
                role="adjudicator",
            )
            run_id = _record_run(
                connection, identity=state.identity, attempt_id=state.attempt_id, chunk_row=chunk_row, role="adjudicator",
                model_id=review_model[0], revision=review_model[1], prompt=prompt, config=state.config, backend_name=backend.__class__.__name__,
                prompt_context=context,
                result=result, parsed=parsed, status="parsed" if parsed else "failed", error=error, parser_wrapper=parser_wrapper,
                canonicalization=canonicalization,
            )
            previous_run_id = run_id
            previous_output = result.stdout
            previous_errors = validation_errors
            for correction_attempt in range(1, MAX_CORRECTIVE_INFERENCE_ATTEMPTS + 1):
                if parsed is not None or result.returncode != 0 or not previous_errors:
                    break
                try:
                    correction_prompt = corrective_prompt_for_report(
                        prompt,
                        previous_output,
                        previous_errors,
                        attempt=correction_attempt,
                    )
                except ValueError:
                    break
                correction_request = dict(request)
                correction_request["request_id"] = (
                    f"{request['request_id']}:correction:{correction_attempt}"
                )
                correction_request["prompt"] = correction_prompt
                correction_result = _execute_pass(backend, [correction_request])[0]
                (
                    correction_parsed,
                    correction_error,
                    correction_wrapper,
                    correction_errors,
                    correction_canonicalization,
                ) = _parse_result(
                    correction_result,
                    local_duration,
                    context=context,
                    generator=state.reports.get((chunk_id, "generator")),
                    reviewer=state.reports.get((chunk_id, "blind_reviewer")),
                    role="adjudicator",
                )
                correction_provenance = {
                    "version": CORRECTIVE_INFERENCE_VERSION,
                    "attempt": correction_attempt,
                    "previous_run_id": previous_run_id,
                    "base_prompt_sha256": hashlib.sha256(
                        prompt.encode("utf-8")
                    ).hexdigest(),
                    "validation_errors": list(previous_errors),
                    "previous_output_sha256": hashlib.sha256(
                        previous_output.encode("utf-8")
                    ).hexdigest(),
                }
                correction_run_id = _record_run(
                    connection,
                    identity=state.identity,
                    attempt_id=state.attempt_id,
                    chunk_row=chunk_row,
                    role="adjudicator",
                    model_id=review_model[0],
                    revision=review_model[1],
                    prompt=correction_prompt,
                    config=state.config,
                    backend_name=backend.__class__.__name__,
                    prompt_context=context,
                    result=correction_result,
                    parsed=correction_parsed,
                    status="parsed" if correction_parsed else "failed",
                    error=correction_error,
                    parser_wrapper=correction_wrapper,
                    canonicalization=correction_canonicalization,
                    corrective_inference=correction_provenance,
                )
                run_id = correction_run_id
                parsed = correction_parsed
                result = correction_result
                previous_run_id = correction_run_id
                previous_output = correction_result.stdout
                previous_errors = correction_errors
            if parsed:
                state.reports[c_key] = parsed
                state.run_ids[c_key] = run_id

        state_by_path = {state.path: state for state in states}
        video_total = progress_video_total or len(paths)
        for index, path in enumerate(paths):
            if results[index] is not None:
                emit_progress_marker(stage="semantic_analysis", role="video", completed=progress_completed_offset + index + 1, total=video_total, wall_time_ms=0, current_file=path.name, chunk_index=None)
                continue
            state = state_by_path[path]
            final_status, final_report, state.conflicts = _reduce_completed_review(
                connection,
                identity=state.identity,
                chunks=state.chunks,
                reports=state.reports,
                run_ids=state.run_ids,
                prompt_contexts=state.prompt_contexts,
                conflicts=state.conflicts,
                review_mode=normalized_review_mode,
            )
            _publish_report(
                connection, identity=state.identity, attempt_id=state.attempt_id, run_ids=state.run_ids,
                final_status=final_status, final_report=final_report, conflicts=state.conflicts,
            )
            results[index] = (path.name, final_status)
            emit_progress_marker(stage="semantic_analysis", role="video", completed=progress_completed_offset + index + 1, total=video_total, wall_time_ms=0, current_file=path.name, chunk_index=None)
    finally:
        for state in states:
            _remove_sample_cache_dir(connection, state.sample_cache_dir)

    return [item for item in results if item is not None]


@_cleanup_sample_caches
def process_clip(
    connection: sqlite3.Connection,
    *,
    path: Path,
    root: Path,
    backend: Any,
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    fps: float = DEFAULT_FPS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = 0.0,
    thinking_mode: str = "disabled",
    segment_policy: str = "auto",
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE,
    source_root_id: str | None = None,
    resume: bool = False,
    expected_source_fingerprint: tuple[int, int, int, int] | None = None,
    review_mode: str | None = None,
) -> str:
    probe, source_fingerprint = _stable_ffprobe(
        path,
        expected_fingerprint=expected_source_fingerprint,
    )
    duration = float(probe["duration_seconds"])
    plan = build_chunk_plan(
        duration,
        policy=segment_policy,
        chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds,
    )
    result = process_clip_batch(
        connection,
        paths=[path],
        root=root,
        backend=backend,
        primary_model=primary_model,
        review_model=review_model,
        fps=fps,
        max_tokens=max_tokens,
        temperature=temperature,
        thinking_mode=thinking_mode,
        segment_policy=segment_policy,
        chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds,
        max_edge=max_edge,
        source_root_id=source_root_id,
        resume=resume,
        precomputed_plans={path: (duration, plan, source_fingerprint)},
        review_mode=review_mode,
    )
    if len(result) != 1:
        raise RuntimeError("single-clip batch returned an unexpected result count")
    return result[0][1]

def _resume_status(connection: sqlite3.Connection, identity: ClipIdentity, primary_model: tuple[str, str], review_model: tuple[str, str], fps: float, max_tokens: int = DEFAULT_MAX_TOKENS, temperature: float = 0.0, thinking_mode: str = "disabled", segment_policy: str = "auto", chunk_seconds: float = DEFAULT_CHUNK_SECONDS, overlap_seconds: float = DEFAULT_OVERLAP_SECONDS, max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE, backend: Any | None = None, review_mode: str | None = None) -> str | None:
    """Return only the current matching attempt's status, never all historical runs."""
    backend = backend or _default_runtime_backend()
    plan = build_chunk_plan(identity.duration_seconds, policy=segment_policy, chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds)
    entrypoint, version, decoder_policy, python_version = _backend_provenance(backend)
    normalized_mode = normalize_review_mode(review_mode, legacy_default=True)
    schema_sha = json_sha256(_attempt_schema_bundle(plan, fps, normalized_mode))
    config = RuntimeConfig(
        fps=float(fps),
        max_tokens=int(max_tokens),
        temperature=float(temperature),
        thinking_mode=thinking_mode,
        backend_entrypoint=entrypoint,
        backend_version=version,
        decoder_policy=decoder_policy,
        python_version=python_version,
        segment_policy=segment_policy,
        chunk_seconds=float(chunk_seconds),
        overlap_seconds=float(overlap_seconds),
        segment_plan_sha256=chunk_plan_sha256(plan),
        primary_model_id=primary_model[0],
        primary_model_revision=primary_model[1],
        review_model_id=review_model[0],
        review_model_revision=review_model[1],
        prompt_sha256=PROMPT_SHA256,
        schema_sha256=schema_sha,
        model_input_max_edge=int(max_edge),
        review_mode=normalized_mode,
    )
    attempt = _find_resume_attempt(connection, identity, config)
    if attempt is None:
        attempt = _find_generation_attempt(connection, identity, config)
    if attempt is None:
        return None
    connection.row_factory = sqlite3.Row
    report = connection.execute(
        """
        SELECT final_status,final_report_json,review_policy_sha256
        FROM native_video_reports
        WHERE clip_id=? AND attempt_id=? AND is_current=1
        """,
        (identity.clip_id, attempt["attempt_id"]),
    ).fetchone()
    if not report or report["review_policy_sha256"] != review_policy_sha256():
        return None
    if str(report["final_status"]) in {"unverified", "verified"}:
        return None
    if str(attempt["status"]) != "completed":
        return None
    chunks = _load_chunks(connection, attempt["attempt_id"])
    pointer_errors, run_ids = _current_role_pointer_errors(
        connection,
        attempt,
        chunks,
        review_mode=normalized_mode,
    )
    if pointer_errors:
        return None
    receipt_errors = _sample_receipt_errors(
        connection,
        identity=identity,
        chunks=chunks,
        run_ids=run_ids,
        review_mode=normalized_mode,
    )
    if receipt_errors:
        return None
    policy_errors = _policy_application_integrity_errors(
        connection,
        attempt=attempt,
        identity=identity,
        chunks=chunks,
        current_status=str(report["final_status"]),
    )
    if policy_errors:
        return None
    recomputed_status, recomputed_conflicts, recompute_errors, recomputed_report = _recompute_current_review(
        connection,
        attempt,
        chunks,
    )
    if recompute_errors or recomputed_status != str(report["final_status"]):
        return None
    try:
        stored_report = (
            strict_json_loads(report["final_report_json"])
            if report["final_report_json"]
            else None
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if stored_report != recomputed_report:
        return None
    if _conflict_fingerprint(recomputed_conflicts) != _conflict_fingerprint(_stored_conflicts(connection, attempt["attempt_id"])):
        return None
    return str(report["final_status"])


def run_directory(
    input_dir: str | Path,
    output_db: str | Path,
    *,
    backend: Any | None = None,
    primary_model: tuple[str, str],
    review_model: tuple[str, str],
    fps: float = DEFAULT_FPS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = 0.0,
    thinking_mode: str = "disabled",
    segment_policy: str = "auto",
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    max_edge: int = DEFAULT_MODEL_INPUT_MAX_EDGE,
    source_root_id: str | None = None,
    resume: bool = False,
    media_file: str | Path | None = None,
    selection_manifest: str | Path | None = None,
    selection_manifest_sha256: str | None = None,
    max_videos: int | None = None,
    max_cohort_videos: int = DEFAULT_MAX_COHORT_VIDEOS,
    max_cohort_cache_bytes: int = DEFAULT_MAX_COHORT_CACHE_BYTES,
    max_discovered_videos: int = DEFAULT_MAX_DISCOVERED_VIDEOS,
    review_mode: str | None = None,
) -> list[tuple[str, str]]:
    normalized_review_mode = normalize_review_mode(review_mode, legacy_default=True)
    validate_dual_model_identity(primary_model, review_model, normalized_review_mode)
    _validate_runtime_limits(
        fps=fps,
        max_tokens=max_tokens,
        temperature=temperature,
        chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds,
        max_edge=max_edge,
        max_cohort_videos=max_cohort_videos,
        max_cohort_cache_bytes=max_cohort_cache_bytes,
    )
    if max_videos is not None and max_videos <= 0:
        raise ValueError("max_videos must be positive")
    if max_discovered_videos <= 0:
        raise ValueError("max_discovered_videos must be positive")
    root = Path(input_dir).expanduser().resolve()
    output = Path(output_db).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"input directory does not exist: {root}")
    if output.name != "semantic-index.sqlite" and output.suffix != ".sqlite":
        raise ValueError("output must be a SQLite database")
    if any(
        part.casefold() == "semantic_databases"
        for part in output.parts
    ):
        raise ValueError("native-video benchmark/pipeline output cannot be inside formal semantic_databases")
    if root in output.parents:
        raise ValueError("output must not be inside input directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    if media_file is not None and selection_manifest is not None:
        raise ValueError("media_file and selection_manifest are mutually exclusive")
    if (selection_manifest is None) != (selection_manifest_sha256 is None):
        raise ValueError(
            "selection_manifest and selection_manifest_sha256 must be provided together"
        )
    if selection_manifest is not None and max_videos is not None:
        raise ValueError("max_videos and selection_manifest are mutually exclusive")
    if media_file is not None:
        selected = Path(media_file).expanduser()
        if not selected.is_absolute():
            selected = root / selected
        selected = selected.resolve()
        if not selected.is_file() or selected.suffix.lower() not in VIDEO_SUFFIXES:
            raise ValueError(f"media file does not exist or is not a supported video: {selected}")
        try:
            selected.relative_to(root)
        except ValueError as exc:
            raise ValueError("media file must be inside the source root") from exc
        videos = [selected]
    elif selection_manifest is not None:
        selected_inventory = _load_selection_manifest(
            selection_manifest,
            root,
            max_discovered_videos=max_discovered_videos,
            expected_sha256=selection_manifest_sha256,
        )
        videos = [path for path, _fingerprint in selected_inventory]
        selected_fingerprints = dict(selected_inventory)
    else:
        videos = _discover_videos(
            root,
            max_videos=max_videos,
            max_discovered_videos=max_discovered_videos,
        )
    if selection_manifest is None:
        selected_fingerprints: dict[Path, tuple[int, int, int, int]] = {}
    backend = backend or _default_runtime_backend()
    connection = sqlite3.connect(output, timeout=30)
    try:
        create_schema(connection)
        results = []
        logical_root_id = _resolve_source_root_id(connection, root, source_root_id)
        if len(videos) > 1:
            path_plans = []
            precomputed_plans: dict[
                Path,
                tuple[
                    float,
                    list[dict[str, Any]],
                    tuple[int, int, int, int],
                ],
            ] = {}
            for path in videos:
                probe, source_fingerprint = _stable_ffprobe(
                    path,
                    expected_fingerprint=selected_fingerprints.get(path),
                )
                duration = probe["duration_seconds"]
                plan = build_chunk_plan(
                    duration,
                    policy=segment_policy,
                    chunk_seconds=chunk_seconds,
                    overlap_seconds=overlap_seconds,
                )
                path_plans.append((path, plan))
                precomputed_plans[path] = (
                    duration,
                    plan,
                    source_fingerprint,
                )
            for cohort in _cohort_paths(
                path_plans,
                fps=fps,
                max_edge=max_edge,
                max_videos=max_cohort_videos,
                max_cache_bytes=max_cohort_cache_bytes,
            ):
                completed_offset = len(results)
                results.extend(process_clip_batch(
                    connection,
                    paths=cohort,
                    root=root,
                    backend=backend,
                    primary_model=primary_model,
                    review_model=review_model,
                    fps=fps,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    thinking_mode=thinking_mode,
                    segment_policy=segment_policy,
                    chunk_seconds=chunk_seconds,
                    overlap_seconds=overlap_seconds,
                    max_edge=max_edge,
                    source_root_id=logical_root_id,
                    resume=resume,
                    precomputed_plans=precomputed_plans,
                    progress_completed_offset=completed_offset,
                    progress_video_total=len(videos),
                    review_mode=normalized_review_mode,
                ))
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
            return results
        for path in videos:
            status = process_clip(
                connection, path=path, root=root, backend=backend, primary_model=primary_model, review_model=review_model,
                fps=fps, max_tokens=max_tokens, temperature=temperature, thinking_mode=thinking_mode,
                segment_policy=segment_policy, chunk_seconds=chunk_seconds, overlap_seconds=overlap_seconds,
                max_edge=max_edge,
                source_root_id=logical_root_id, resume=resume,
                expected_source_fingerprint=selected_fingerprints.get(path),
                review_mode=normalized_review_mode,
            )
            results.append((path.name, status))
            emit_progress_marker(stage="semantic_analysis", role="video", completed=len(results), total=len(videos), wall_time_ms=0, current_file=path.name, chunk_index=None)
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        return results
    finally:
        connection.close()
        close_backend = getattr(backend, "close", None)
        if callable(close_backend):
            close_backend()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backend",
        choices=("cuda", "mlx"),
        default="cuda" if sys.platform == "win32" else "mlx",
    )
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--source-root-id", default=None, help="Stable logical root name/UUID; host path is stored only as a mapping")
    parser.add_argument("--primary-model", default=None)
    parser.add_argument("--primary-revision", required=True)
    parser.add_argument("--review-model", default=None)
    parser.add_argument("--review-revision", required=True)
    parser.add_argument(
        "--review-mode",
        choices=REVIEW_MODES,
        default=DEFAULT_REVIEW_MODE,
        help="审核级别：fast 仅生成、standard 默认双审、conflict_review 仅复核真实分歧",
    )
    parser.add_argument(
        "--legacy-full",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--fps", type=float, default=DEFAULT_FPS)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--thinking-mode", choices=("enabled", "disabled", "adaptive"), default="disabled")
    parser.add_argument("--segment-policy", choices=("full", "segmented", "auto"), default="auto")
    parser.add_argument("--chunk-seconds", type=float, default=DEFAULT_CHUNK_SECONDS)
    parser.add_argument("--overlap-seconds", type=float, default=DEFAULT_OVERLAP_SECONDS)
    parser.add_argument("--max-edge", type=int, default=DEFAULT_MODEL_INPUT_MAX_EDGE)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--media-file", default=None, help="Process only this file, as an absolute path or path relative to --input")
    parser.add_argument("--selection-manifest", default=None, help="Strict include-only JSON manifest created from a validated folder inspection")
    parser.add_argument("--selection-manifest-sha256", default=None, help="Trusted SHA-256 of the exact selection manifest bytes")
    parser.add_argument("--max-videos", type=int, default=None, help="Process only the first N videos in deterministic path order")
    parser.add_argument("--max-cohort-videos", type=int, default=DEFAULT_MAX_COHORT_VIDEOS, help="Maximum videos decoded into one shared cache cohort")
    parser.add_argument("--max-cohort-cache-bytes", type=int, default=DEFAULT_MAX_COHORT_CACHE_BYTES, help="Maximum estimated decoded RGB24 cache bytes per cohort")
    parser.add_argument("--max-discovered-videos", type=int, default=DEFAULT_MAX_DISCOVERED_VIDEOS, help="Hard directory discovery limit when --max-videos is omitted")
    args = parser.parse_args()
    if args.backend == "cuda":
        primary_model = args.primary_model or "Qwen/Qwen3.5-9B"
        review_model = args.review_model or "google/gemma-4-12B-it"
    else:
        primary_model = args.primary_model or "mlx-community/Qwen3.5-9B-MLX-4bit"
        review_model = args.review_model or "mlx-community/gemma-4-12B-it-4bit"
    results = run_directory(
        args.input, args.output, backend=_named_runtime_backend(args.backend),
        primary_model=(primary_model, args.primary_revision),
        review_model=(review_model, args.review_revision),
        fps=args.fps, max_tokens=args.max_tokens, temperature=args.temperature, thinking_mode=args.thinking_mode,
        segment_policy=args.segment_policy, chunk_seconds=args.chunk_seconds, overlap_seconds=args.overlap_seconds,
        max_edge=args.max_edge,
        source_root_id=args.source_root_id, resume=args.resume,
        media_file=args.media_file,
        selection_manifest=args.selection_manifest,
        selection_manifest_sha256=args.selection_manifest_sha256,
        max_videos=args.max_videos,
        max_cohort_videos=args.max_cohort_videos,
        max_cohort_cache_bytes=args.max_cohort_cache_bytes,
        max_discovered_videos=args.max_discovered_videos,
        review_mode=LEGACY_REVIEW_MODE if args.legacy_full else args.review_mode,
    )
    print(json.dumps({"results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
