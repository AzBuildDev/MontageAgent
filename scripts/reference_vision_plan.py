"""Deterministic planning and assembly for local reference-frame review.

The mechanical reference analyzer is deliberately ignorant of image content.
This module is the small boundary between that mechanical artifact and a
provider which is allowed to read the supplied frames.  It has two jobs:

* project the canonical shot order into deterministic 8--15 shot batches;
* validate provider observations and reduce them to the exact per-shot rows
  accepted by ``reference_frame_review_commit``.

No model is called and no artifact is written here.  A plan is an ephemeral
projection, so it carries the existing mechanical/source bindings but has no
additional plan self-hash.  Frame indices are local to a shot: two shots may
both legitimately contain frame ``1``.

The provider-facing observation row is intentionally closed.  It contains
the two existing trust anchors, the shot/frame identity, exact mechanical
frame evidence for every supplied frame, one concrete read for every supplied
frame, and the eight canonical reference visual fields.  Binding fields and
frame evidence are removed when assembling ``interpretations``; those rows
therefore have exactly the shape expected by the existing commit and Phase 17
validators.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    from .editing_blueprint import BlueprintError
    from .phase17_contracts import validate_reference_mechanical_analysis
except ImportError:  # pragma: no cover - standalone script compatibility
    from editing_blueprint import BlueprintError
    from phase17_contracts import validate_reference_mechanical_analysis


SCHEMA_VERSION = 1
MODULE_VERSION = "reference-vision-plan-v1"
DEFAULT_BATCH_SIZE = 15
MIN_NORMAL_BATCH_SIZE = 8
MAX_BATCH_SIZE = 15
MAX_FIELD_CHARS = 128 * 1024
MODEL_TEXT_MAX_CHARS = 320
MODEL_FRAME_READ_MAX_CHARS = 512
MODEL_EDITORIAL_USE_MAX_CHARS = 160
MODEL_EDITORIAL_USE_VALUES = frozenset(
    ("establishing_shot", "transition", "mood_insert", "character_beat", "detail_insert", "connective_beat")
)
MODEL_COMPOSITION_VALUES = frozenset(
    ("wide", "medium_wide", "medium", "medium_close_up", "close_up", "detail", "mixed", "unknown")
)
MAX_OBSERVATION_BYTES = 8 * 1024 * 1024

VISUAL_FIELDS = (
    "subject",
    "action",
    "timing",
    "composition",
    "movement",
    "lighting",
    "quality_control",
    "editorial_use",
)
FRAME_FIELDS = ("index", "time_seconds", "absolute_path", "bytes_sha256")
READ_FIELDS = ("index", "read", "observation")
MODEL_READ_FIELDS = ("frame_id", "observation")
MODEL_CLAIM_FIELDS = (
    "indoor_outdoor",
    "day_night",
    "people_presence",
    "camera_motion",
    "subject_motion",
    "canvas_layout",
    "burned_in_text",
    "severe_quality_issue",
)
MODEL_OUTPUT_KEYS = frozenset(("frame_reads", "claims", *VISUAL_FIELDS))
MODEL_READ_KEYS = frozenset(MODEL_READ_FIELDS)
MODEL_CLAIM_KEYS = frozenset(MODEL_CLAIM_FIELDS)
MODEL_CLAIM_VALUES = {
    "indoor_outdoor": frozenset(("indoor", "outdoor", "mixed", "unknown")),
    "day_night": frozenset(("day", "night", "mixed", "unknown")),
    "people_presence": frozenset(("present", "absent", "unknown")),
    "camera_motion": frozenset(("static", "moving", "mixed", "unknown")),
    "subject_motion": frozenset(("static", "moving", "mixed", "unknown")),
    "canvas_layout": frozenset(("full_frame", "portrait_insert", "other_matted", "unknown")),
    "burned_in_text": frozenset(("present", "absent", "unknown")),
    "severe_quality_issue": frozenset(("present", "absent", "unknown")),
}

# These are public so a provider adapter can construct its closed payload
# without copying a second, potentially divergent list of canonical fields.
OBSERVATION_KEYS = frozenset(
    (
        "mechanical_analysis_sha256",
        "reference_file_sha256",
        "shot_id",
        "frame_evidence",
        "frame_indices",
        "frame_reads",
        *VISUAL_FIELDS,
    )
)
INTERPRETATION_KEYS = frozenset(("shot_id", "frame_indices", "frame_reads", *VISUAL_FIELDS))
PLAN_KEYS = frozenset(
    (
        "schema_version",
        "mechanical_analysis_sha256",
        "reference_file_sha256",
        "total_shots",
        "batch_count",
        "batches",
    )
)
BATCH_KEYS = frozenset(("batch_id", "batch_size", "is_tail_batch", "shot_ids", "shots"))
SHOT_TASK_KEYS = frozenset(("shot_id", "in_seconds", "out_seconds", "frames"))
FRAME_KEYS = frozenset(FRAME_FIELDS)
READ_KEYS = frozenset(READ_FIELDS)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SUMMARY_NORMALIZE_RE = re.compile(r"[^a-z0-9\u3400-\u9fff]+")
_AUDIO_CLAIM_RE = re.compile(
    r"\b(?:audio|dialogue|spoken\s+words?|speech|voice(?:over)?|sound(?:track)?|"
    r"silence|ambience|ambient\s+sound|music)\b",
    re.IGNORECASE,
)
_PLACEHOLDER_RE = re.compile(
    r"\b(?:placeholder|todo|tbd|not[\s_]+provided|fill[\s_]+in|describe[\s_]+here)\b",
    re.IGNORECASE,
)
_NON_VISUAL_EDITORIAL_RE = re.compile(
    r"\b(?:licen[cs](?:e|ed|ing)|copyright|commercial\s+use|terms\s+and\s+conditions|"
    r"permission|content\s+safety|usage\s+policy)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_DEVICE_STATE_RE = re.compile(
    r"\b(?:recording\s+light|active\s+recording|camera\s+is\s+recording|captured\s+image)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_SPECULATION_RE = re.compile(
    r"\b(?:likely|possibly|perhaps|probably|appears?\s+to\s+be|seems?\s+to\s+be|"
    r"ready\s+to(?:\s+be)?|prepar(?:e|es|ed|ing)\s+to)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_INTENT_ACTION_RE = re.compile(
    r"\b(?:wait(?:s|ed|ing)?|rest(?:s|ed|ing)?|explain(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_SUN_DIRECTION_RE = re.compile(
    r"\b(?:sunrise|sunset|rising\s+sun|setting\s+sun|"
    r"sun\s+(?:is\s+(?:rising|setting)|(?:has\s+|had\s+)?(?:risen|rose|set)))\b",
    re.IGNORECASE,
)
_UNSUPPORTED_SUN_MOTION_RE = re.compile(
    r"\bsun\b.{0,40}\b(?:move[ds]?|moving|higher|lower)\b|"
    r"\b(?:higher|lower)\b.{0,40}\bsun\b|"
    r"\b(?:lighting|light)\b.{0,20}\b(?:change[ds]?|changing)\b.{0,50}\bsun\b",
    re.IGNORECASE,
)
_LOOK_ACTION_RE = re.compile(r"\blook(?:s|ed|ing)?\b", re.IGNORECASE)
_FOCUS_CHANGE_RE = re.compile(
    r"\bcamera\b.{0,40}\b(?:transitions?|moves?)\b.{0,50}\bout\s+of\s+focus\b.{0,40}\bin\s+focus\b",
    re.IGNORECASE,
)
_BURNED_TEXT_EVIDENCE_RE = re.compile(
    r"\b(?:burned[- ]in(?:\s+(?:text|subtitle|caption))?|subtitles?|captions?|"
    r"overlaid?\s+(?:text|title)|text.{0,32}\bat\s+the\s+(?:top|bottom))\b",
    re.IGNORECASE,
)
_CANONICAL_PLACEHOLDERS = (
    "b-roll shot",
    "winter atmosphere",
    "suitable for montage",
    "check start stability",
    "check end stability",
)
_NON_SUBSTANTIVE_FIELD_SUMMARIES = frozenset(("none", "unknown", "n a", "not applicable"))

_SOLAR_FRAME_FALLBACK = (
    "A low sun and warm light are visible; sunrise versus sunset and solar movement "
    "are not established from sparse frames."
)
_NO_ACTION_FALLBACK = "No action is established from the supplied frames."
_UNKNOWN_SUBJECT_FALLBACK = "Visible subject identity is not established from the supplied frames."
_HEDGED_SUBJECT_CLAUSE_RE = re.compile(
    r",?\s*\b(?:likely|possibly|perhaps|probably)\b[^,.;!?]*(?:,\s*|(?=[.;!?]|$))",
    re.IGNORECASE,
)


def _normalize_solar_frame_read(observation: str) -> str:
    """Replace only unsupported solar-inference sentences with visible evidence."""
    parts = re.split(r"(?<=[.!?])\s+", observation.strip())
    normalized: list[str] = []
    replaced = False
    for part in parts:
        if _UNSUPPORTED_SUN_DIRECTION_RE.search(part) or _UNSUPPORTED_SUN_MOTION_RE.search(part):
            if not replaced:
                normalized.append(_SOLAR_FRAME_FALLBACK)
                replaced = True
            continue
        normalized.append(part)
    return " ".join(part for part in normalized if part).strip()


def _normalize_solar_visual_field(field: str) -> str:
    if field == "subject":
        return "A low sun is visible over the landscape."
    if field in {"action", "timing", "movement"}:
        return "No solar movement is established from the supplied frames."
    if field == "lighting":
        return "Low sunlight is visible; sunrise versus sunset is not established."
    _fail(f"unsupported solar inference is not valid in {field}")


def _normalize_speculative_subject(text: str) -> str:
    cleaned = _HEDGED_SUBJECT_CLAUSE_RE.sub(" ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
    if cleaned and not _UNSUPPORTED_SPECULATION_RE.search(cleaned):
        return cleaned
    return _UNKNOWN_SUBJECT_FALLBACK


def _normalize_repeated_motion_fields(
    output: dict[str, Any],
    claims: Mapping[str, str],
) -> None:
    summaries = [_normalize_summary(output[field]) for field in ("action", "timing", "movement")]
    if len(set(summaries)) != 1 or summaries[0] in _NON_SUBSTANTIVE_FIELD_SUMMARIES:
        return
    camera = claims["camera_motion"]
    subject = claims["subject_motion"]
    output["timing"] = (
        "The visible motion progresses across the ordered frames."
        if "moving" in {camera, subject}
        else "No visible progression is established from the supplied frames."
    )
    movement_text = {
        ("moving", "moving"): "Both camera and subject movement are visible across the ordered frames.",
        ("moving", "static"): "Camera movement is visible while the subject remains static.",
        ("static", "moving"): "The camera is static while the subject moves across the ordered frames.",
        ("static", "static"): "No camera or subject movement is established from the supplied frames.",
    }.get((camera, subject))
    output["movement"] = movement_text or "Camera and subject movement are not separately resolved."


def _bound_composition(layout: str, composition: str) -> str:
    geometry = {
        "full_frame": "Deterministic outer-canvas geometry is full_frame; scene pixels reach the outer edges.",
        "portrait_insert": (
            "Deterministic outer-canvas geometry is portrait_insert; a taller-than-wide image sits inside side mattes."
        ),
        "other_matted": (
            "Deterministic outer-canvas geometry is other_matted; a square or landscape image sits inside mattes."
        ),
        "unknown": "Outer-canvas geometry is unresolved.",
    }[layout]
    return f"{geometry} Model-observed shot scale is {composition}."


class ReferenceVisionPlanError(BlueprintError):
    """Raised when a reference plan or provider observation is unsafe."""


def _fail(message: str) -> None:
    raise ReferenceVisionPlanError(message)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        _fail(f"{name} must be finite")
    return result


def _nonblank_string(value: Any, name: str, *, max_chars: int = MAX_FIELD_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{name} must be a nonblank string")
    if "\x00" in value:
        _fail(f"{name} must not contain NUL bytes")
    if len(value) > max_chars:
        _fail(f"{name} exceeds the field size cap")
    return value


def _load_mechanical(value: Any) -> dict[str, Any]:
    """Load and fully validate an existing mechanical artifact.

    The validator is intentionally run with ``verify_files=True``.  A plan
    must not be issued for a source/frame set whose bytes no longer match the
    mechanical receipts.
    """
    if isinstance(value, Mapping):
        if not isinstance(value, dict):
            mechanical = dict(value)
        else:
            mechanical = value
    elif isinstance(value, (str, Path)):
        path = Path(value).expanduser()
        try:
            raw = path.read_text(encoding="utf-8")
            mechanical = json.loads(raw)
        except (OSError, UnicodeError, json.JSONDecodeError):
            _fail("mechanical analysis path must contain a readable JSON object")
        if not isinstance(mechanical, dict):
            _fail("mechanical analysis JSON must be an object")
    else:
        _fail("mechanical analysis must be an object or JSON path")

    try:
        validate_reference_mechanical_analysis(mechanical, verify_files=True)
    except ReferenceVisionPlanError:
        raise
    except Exception as exc:
        # Do not surface source paths or raw JSON in this sidecar boundary.
        _fail(f"mechanical analysis is not valid ({type(exc).__name__})")
    _validate_mechanical_order(mechanical)
    return mechanical


def _validate_mechanical_order(mechanical: dict[str, Any]) -> None:
    shots = mechanical.get("detected_shots")
    if not isinstance(shots, list) or not shots:
        _fail("mechanical analysis needs at least one shot")

    seen_shots: set[str] = set()
    previous_in: float | None = None
    previous_out: float | None = None
    for shot_position, shot in enumerate(shots, 1):
        if not isinstance(shot, dict):
            _fail("mechanical shot must be an object")
        shot_id = shot.get("id")
        if not isinstance(shot_id, str) or not shot_id.strip():
            _fail("mechanical shot id must be a nonblank string")
        if shot_id in seen_shots:
            _fail("mechanical shots must not contain duplicate ids")
        seen_shots.add(shot_id)

        in_seconds = _finite(shot.get("in_seconds"), f"shot {shot_position} in_seconds")
        out_seconds = _finite(shot.get("out_seconds"), f"shot {shot_position} out_seconds")
        if out_seconds <= in_seconds:
            _fail("mechanical shot range must be positive")
        if previous_in is not None and in_seconds < previous_in:
            _fail("mechanical shots must remain in order")
        if previous_out is not None and out_seconds < previous_out:
            _fail("mechanical shot ranges must remain in order")
        previous_in, previous_out = in_seconds, out_seconds

        frames = shot.get("frames")
        if not isinstance(frames, list) or not frames:
            _fail("every mechanical shot needs frame coverage")
        previous_index = 0
        previous_time: float | None = None
        for frame_position, frame in enumerate(frames, 1):
            if not isinstance(frame, dict):
                _fail("mechanical frame must be an object")
            index = frame.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 1:
                _fail("mechanical frame index must be a positive integer")
            if index <= previous_index:
                _fail("mechanical frame indices must be unique and ordered within each shot")
            previous_index = index
            timestamp = _finite(frame.get("time_seconds"), f"shot {shot_id} frame {frame_position} time_seconds")
            if previous_time is not None and timestamp < previous_time:
                _fail("mechanical frame times must remain in frame order")
            previous_time = timestamp
            _nonblank_string(frame.get("absolute_path"), "mechanical frame absolute_path")
            if not _is_sha256(frame.get("bytes_sha256")):
                _fail("mechanical frame bytes_sha256 must be a lowercase SHA-256")


def _mechanical_rows(mechanical: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the immutable structural projection used by both operations."""
    rows: list[dict[str, Any]] = []
    for shot in mechanical["detected_shots"]:
        rows.append(
            {
                "shot_id": shot["id"],
                "in_seconds": shot["in_seconds"],
                "out_seconds": shot["out_seconds"],
                "frames": [
                    {key: frame[key] for key in FRAME_FIELDS}
                    for frame in shot["frames"]
                ],
            }
        )
    return rows


def _resolve_batch_size(batch_size: Any, max_shots_per_batch: Any | None) -> int:
    if max_shots_per_batch is not None:
        if batch_size != DEFAULT_BATCH_SIZE and batch_size != max_shots_per_batch:
            _fail("batch_size and max_shots_per_batch disagree")
        batch_size = max_shots_per_batch
    if isinstance(batch_size, bool) or not isinstance(batch_size, int):
        _fail("batch size must be an integer")
    if not MIN_NORMAL_BATCH_SIZE <= batch_size <= MAX_BATCH_SIZE:
        _fail("normal reference review batches must contain 8-15 shots")
    return batch_size


def build_reference_vision_plan(
    mechanical_analysis: dict[str, Any] | str | Path,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_shots_per_batch: int | None = None,
) -> dict[str, Any]:
    """Build an ordered, provider-neutral reference visual-review plan.

    ``batch_size`` controls the normal batch size and is restricted to the
    existing 8--15 review contract.  A final remainder below eight is marked
    ``is_tail_batch``; no earlier batch may be short.  The returned mapping has
    no plan self-hash.
    """
    mechanical = _load_mechanical(mechanical_analysis)
    limit = _resolve_batch_size(batch_size, max_shots_per_batch)
    rows = _mechanical_rows(mechanical)
    batches: list[dict[str, Any]] = []
    for offset in range(0, len(rows), limit):
        shot_rows = rows[offset : offset + limit]
        is_tail = offset + len(shot_rows) == len(rows) and len(shot_rows) < MIN_NORMAL_BATCH_SIZE
        batch = {
            "batch_id": f"batch-{len(batches) + 1}",
            "batch_size": len(shot_rows),
            "is_tail_batch": is_tail,
            "shot_ids": [row["shot_id"] for row in shot_rows],
            "shots": shot_rows,
        }
        batches.append(batch)
    return {
        "schema_version": SCHEMA_VERSION,
        "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"],
        "total_shots": len(rows),
        "batch_count": len(batches),
        "batches": batches,
    }


def _validate_frame_task(frame: Any, expected: dict[str, Any], *, context: str) -> None:
    if not isinstance(frame, dict) or set(frame) != FRAME_KEYS:
        _fail(f"{context} frame shape is not closed")
    for key in FRAME_FIELDS:
        if frame[key] != expected[key]:
            _fail(f"{context} frame does not match mechanical evidence")


def validate_reference_vision_plan(
    plan: dict[str, Any],
    mechanical_analysis: dict[str, Any] | str | Path,
) -> dict[str, Any]:
    """Validate a plan against the current mechanical analysis.

    This validator is useful at a provider boundary after a plan has crossed a
    process.  It checks the full ordered projection, not merely the plan's
    counts or trust anchors.
    """
    if not isinstance(plan, dict) or set(plan) != PLAN_KEYS:
        _fail("reference vision plan shape is not closed")
    mechanical = _load_mechanical(mechanical_analysis)
    if plan["schema_version"] != SCHEMA_VERSION:
        _fail("unsupported reference vision plan schema version")
    if plan["mechanical_analysis_sha256"] != mechanical["reference_mechanical_analysis_sha256"]:
        _fail("reference vision plan mechanical binding is stale")
    if plan["reference_file_sha256"] != mechanical["reference_file"]["bytes_sha256"]:
        _fail("reference vision plan source binding is stale")

    expected_rows = _mechanical_rows(mechanical)
    batches = plan.get("batches")
    if not isinstance(batches, list) or not batches:
        _fail("reference vision plan needs ordered batches")
    if plan["total_shots"] != len(expected_rows) or plan["batch_count"] != len(batches):
        _fail("reference vision plan count does not match mechanical coverage")

    flattened: list[dict[str, Any]] = []
    for batch_position, batch in enumerate(batches, 1):
        if not isinstance(batch, dict) or set(batch) != BATCH_KEYS:
            _fail("reference vision batch shape is not closed")
        shots = batch.get("shots")
        shot_ids = batch.get("shot_ids")
        if not isinstance(shots, list) or not isinstance(shot_ids, list):
            _fail("reference vision batch shots and shot_ids must be lists")
        if batch.get("batch_id") != f"batch-{batch_position}":
            _fail("reference vision batches must remain in order")
        if batch.get("batch_size") != len(shots) or shot_ids != [shot.get("shot_id") for shot in shots if isinstance(shot, dict)]:
            _fail("reference vision batch size or shot id coverage is inconsistent")
        if len(shots) < 1 or len(shots) > MAX_BATCH_SIZE:
            _fail("reference vision batch must contain 1-15 shots")
        is_last = batch_position == len(batches)
        expected_tail = is_last and len(shots) < MIN_NORMAL_BATCH_SIZE
        if batch.get("is_tail_batch") is not expected_tail:
            _fail("only the final short reference vision batch may be a tail")
        if len(shots) < MIN_NORMAL_BATCH_SIZE and not expected_tail:
            _fail("normal reference vision batches must contain 8-15 shots")
        flattened.extend(shots)

    if len(flattened) != len(expected_rows):
        _fail("reference vision plan does not cover every mechanical shot")
    for position, (actual, expected) in enumerate(zip(flattened, expected_rows), 1):
        if not isinstance(actual, dict) or set(actual) != SHOT_TASK_KEYS:
            _fail("reference vision shot task shape is not closed")
        if actual["shot_id"] != expected["shot_id"]:
            _fail("reference vision shot tasks must remain in mechanical order")
        if actual["in_seconds"] != expected["in_seconds"] or actual["out_seconds"] != expected["out_seconds"]:
            _fail("reference vision shot timing does not match mechanical evidence")
        frames = actual.get("frames")
        expected_frames = expected["frames"]
        if not isinstance(frames, list) or len(frames) != len(expected_frames):
            _fail("reference vision shot frame coverage is incomplete")
        for frame_position, (frame, expected_frame) in enumerate(zip(frames, expected_frames), 1):
            _validate_frame_task(frame, expected_frame, context=f"shot {position} frame {frame_position}")
    return plan


def _normalize_summary(value: str) -> str:
    return _SUMMARY_NORMALIZE_RE.sub(" ", value.lower()).strip()


def reference_frame_id(shot_id: str, frame_index: int) -> str:
    """Return the caller identity shown to a frame model for one shot frame."""
    return f"{shot_id}:frame-{frame_index}"


def reference_output_has_burned_text_evidence(value: Mapping[str, Any]) -> bool:
    """Return whether frame reads contain a positive subtitle/title observation."""
    reads = value.get("frame_reads")
    if not isinstance(reads, list):
        return False
    for read in reads:
        if not isinstance(read, Mapping) or not isinstance(read.get("observation"), str):
            continue
        text = read["observation"]
        for match in _BURNED_TEXT_EVIDENCE_RE.finditer(text):
            prefix = text[max(0, match.start() - 32) : match.start()]
            if re.search(r"\b(?:no|not|without)\b[^.!?]{0,28}$", prefix, re.IGNORECASE):
                continue
            return True
    return False


def reference_model_output_schema(frame_ids: Sequence[str]) -> dict[str, Any]:
    """Build the fixed structured-output schema for one reference shot.

    The schema fixes the row count and vocabulary.  Exact frame order is
    validated after generation because every array item intentionally shares
    one simple schema supported by the pinned MLX-VLM runtime.
    """
    identities = list(frame_ids)
    if not identities or any(not isinstance(value, str) or not value for value in identities):
        _fail("reference model frame identities must be nonblank strings")
    if len(set(identities)) != len(identities):
        _fail("reference model frame identities must be unique")
    properties: dict[str, Any] = {
        "frame_reads": {
            "type": "array",
            "minItems": len(identities),
            "maxItems": len(identities),
            "items": {
                "type": "object",
                "properties": {
                    "frame_id": {"type": "string", "enum": identities},
                    "observation": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MODEL_FRAME_READ_MAX_CHARS,
                    },
                },
                "required": list(MODEL_READ_FIELDS),
                "additionalProperties": False,
            },
        },
        "claims": {
            "type": "object",
            "properties": {
                field: {
                    "type": "string",
                    "enum": sorted(MODEL_CLAIM_VALUES[field]),
                    "description": {
                        "canvas_layout": (
                            "Inspect the outermost canvas, not an inner door, window, screen, or frame. "
                            "full_frame has scene pixels at the outer edges; portrait_insert has a taller-than-wide "
                            "inset bounded by post-production mattes; other_matted is a square or landscape inset."
                        ),
                        "burned_in_text": (
                            "present only for subtitles, titles, or captions composited over the canvas; "
                            "signs and device UI are not burned-in text."
                        ),
                        "subject_motion": "Use moving only for visible position or pose change across ordered frames.",
                        "camera_motion": "Use moving only for visible reframing across ordered frames.",
                    }.get(field, "Use only visible evidence from the supplied ordered frames."),
                }
                for field in MODEL_CLAIM_FIELDS
            },
            "required": list(MODEL_CLAIM_FIELDS),
            "additionalProperties": False,
        },
    }
    properties.update(
        {
            field: {
                "type": "string",
                "minLength": 1,
                "maxLength": (
                    MODEL_EDITORIAL_USE_MAX_CHARS
                    if field == "editorial_use"
                    else MODEL_TEXT_MAX_CHARS
                ),
                "description": {
                    "subject": "Name only visibly established subjects, without guessing identity, venue type, or purpose.",
                    "action": "Describe only directly visible action; do not infer waiting, resting, explaining, or intent.",
                    "timing": "Describe visible progression across ordered frames, never sunrise versus sunset.",
                    "composition": "Choose one closed shot-scale class; deterministic outer-canvas geometry is bound separately.",
                    "movement": "Describe camera motion and subject motion separately from visible inter-frame change.",
                    "lighting": "Describe visible color, direction, and intensity without claiming sunrise versus sunset.",
                    "quality_control": "Name concrete visible defects or state that none are visible.",
                    "editorial_use": "Name one visual editing function, without inventing story, intent, genre, rights, or policy.",
                }[field],
            }
            for field in VISUAL_FIELDS
        }
    )
    properties["editorial_use"]["enum"] = sorted(MODEL_EDITORIAL_USE_VALUES)
    properties["composition"]["enum"] = sorted(MODEL_COMPOSITION_VALUES)
    return {
        "type": "object",
        "properties": properties,
        "required": ["frame_reads", "claims", *VISUAL_FIELDS],
        "additionalProperties": False,
    }


def validate_reference_model_output(
    value: Any,
    frame_ids: Sequence[str],
    *,
    context: str = "reference model output",
) -> dict[str, Any]:
    """Validate one model-owned semantic row before trusted bindings are added."""
    identities = list(frame_ids)
    if not isinstance(value, dict) or set(value) != MODEL_OUTPUT_KEYS:
        _fail(f"{context} shape is not closed")
    reads = value.get("frame_reads")
    if not isinstance(reads, list) or len(reads) != len(identities):
        _fail(f"{context} frame reads are incomplete")
    normalized_reads: list[dict[str, str]] = []
    for position, (read, expected_id) in enumerate(zip(reads, identities), 1):
        if not isinstance(read, dict) or set(read) != MODEL_READ_KEYS:
            _fail(f"{context} frame read shape is not closed")
        if read.get("frame_id") != expected_id:
            _fail(f"{context} frame reads are missing, duplicated, or out of order")
        observation = _nonblank_string(
            read.get("observation"),
            f"{context} frame {position} observation",
            max_chars=MODEL_FRAME_READ_MAX_CHARS,
        )
        normalized = _normalize_summary(observation)
        if (
            not normalized
            or _PLACEHOLDER_RE.search(observation)
            or normalized in {"frame", "image", "frame read", "read frame", "image frame", "placeholder"}
            or re.fullmatch(r"(?:frame|image) \d+", normalized) is not None
        ):
            _fail(f"{context} frame {position} needs a concrete observation")
        _reject_audio_claims(observation, f"{context} frame {position} observation")
        if _UNSUPPORTED_DEVICE_STATE_RE.search(observation):
            _fail(f"{context} frame {position} infers a device state from pixels")
        if _UNSUPPORTED_SUN_DIRECTION_RE.search(observation) or _UNSUPPORTED_SUN_MOTION_RE.search(observation):
            observation = _normalize_solar_frame_read(observation)
        if _UNSUPPORTED_SPECULATION_RE.search(observation):
            observation = _normalize_speculative_subject(observation)
        normalized_reads.append({"frame_id": expected_id, "observation": observation})

    claims = value.get("claims")
    if not isinstance(claims, dict) or set(claims) != MODEL_CLAIM_KEYS:
        _fail(f"{context} claims shape is not closed")
    normalized_claims: dict[str, str] = {}
    for field in MODEL_CLAIM_FIELDS:
        claim = claims.get(field)
        if claim not in MODEL_CLAIM_VALUES[field]:
            _fail(f"{context} claim {field} is invalid")
        normalized_claims[field] = claim

    normalized_output: dict[str, Any] = {
        "frame_reads": normalized_reads,
        "claims": normalized_claims,
    }
    for field in VISUAL_FIELDS:
        text = _nonblank_string(
            value.get(field),
            f"{context} {field}",
            max_chars=(
                MODEL_EDITORIAL_USE_MAX_CHARS
                if field == "editorial_use"
                else MODEL_TEXT_MAX_CHARS
            ),
        )
        _reject_audio_claims(text, f"{context} {field}")
        if _UNSUPPORTED_DEVICE_STATE_RE.search(text):
            _fail(f"{context} {field} infers a device state from pixels")
        if _UNSUPPORTED_SUN_DIRECTION_RE.search(text) or _UNSUPPORTED_SUN_MOTION_RE.search(text):
            text = _normalize_solar_visual_field(field)
        if _FOCUS_CHANGE_RE.search(text):
            text = {
                "action": "Focus shifts onto the foreground camera.",
                "timing": "The foreground camera becomes sharper across the ordered frames.",
                "movement": "A focus shift is visible; physical camera movement is not established.",
            }.get(field, text)
        if field in {"subject", "action", "timing", "editorial_use"} and _UNSUPPORTED_SPECULATION_RE.search(text):
            if field == "action":
                text = _NO_ACTION_FALLBACK
            elif field == "subject":
                text = _normalize_speculative_subject(text)
            else:
                _fail(f"{context} {field} contains an unsupported speculative inference")
        if field == "action" and _UNSUPPORTED_INTENT_ACTION_RE.search(text):
            text = _NO_ACTION_FALLBACK
        if field == "action" and _LOOK_ACTION_RE.search(text):
            text = _NO_ACTION_FALLBACK
        if field == "editorial_use" and _NON_VISUAL_EDITORIAL_RE.search(text):
            _fail(f"{context} editorial_use must describe a visual editing function")
        if field == "editorial_use" and text not in MODEL_EDITORIAL_USE_VALUES:
            _fail(f"{context} editorial_use must use the closed visual-function vocabulary")
        if field == "composition" and text not in MODEL_COMPOSITION_VALUES:
            _fail(f"{context} composition must use the closed shot-scale vocabulary")
        if _PLACEHOLDER_RE.search(text):
            _fail(f"{context} contains a placeholder visual field")
        normalized_output[field] = text
    _normalize_repeated_motion_fields(normalized_output, normalized_claims)
    if reference_output_has_burned_text_evidence(normalized_output) and normalized_claims["burned_in_text"] != "present":
        _fail(f"{context} burned_in_text claim contradicts direct positive frame-read evidence")
    normalized_fields = [
        _normalize_summary(normalized_output[field]) for field in VISUAL_FIELDS
    ]
    substantive_fields = [
        value
        for value in normalized_fields
        if value not in _NON_SUBSTANTIVE_FIELD_SUMMARIES
        and re.fullmatch(r"(?:no|not) .{0,80} established(?: from the supplied frames)?", value) is None
    ]
    if any(substantive_fields.count(value) >= 3 for value in set(substantive_fields)):
        _fail(f"{context} repeats one summary across unrelated visual fields")
    description = _normalize_summary(" ".join(normalized_output[field] for field in VISUAL_FIELDS))
    if any(_normalize_summary(token) in description for token in _CANONICAL_PLACEHOLDERS):
        _fail(f"{context} contains a placeholder visual summary")
    return normalized_output


def bind_reference_model_output(
    plan: dict[str, Any],
    shot_id: str,
    model_output: Any,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Bind model-owned prose to the exact trusted shot/frame plan evidence."""
    if not isinstance(plan, dict) or set(plan) != PLAN_KEYS:
        _fail("reference vision plan shape is not closed")
    matches = [
        shot
        for batch in plan.get("batches", [])
        if isinstance(batch, dict)
        for shot in batch.get("shots", [])
        if isinstance(shot, dict) and shot.get("shot_id") == shot_id
    ]
    if len(matches) != 1:
        _fail("reference model output shot binding is missing or ambiguous")
    shot = matches[0]
    frames = shot.get("frames")
    if not isinstance(frames, list) or not frames:
        _fail("reference model output shot has no frame evidence")
    frame_ids = [reference_frame_id(shot_id, frame["index"]) for frame in frames]
    semantic = validate_reference_model_output(model_output, frame_ids, context=f"shot {shot_id}")
    observation = {
        "mechanical_analysis_sha256": plan["mechanical_analysis_sha256"],
        "reference_file_sha256": plan["reference_file_sha256"],
        "shot_id": shot_id,
        "frame_evidence": [dict(frame) for frame in frames],
        "frame_indices": [frame["index"] for frame in frames],
        "frame_reads": [
            {
                "index": frame["index"],
                "read": True,
                "observation": read["observation"],
            }
            for frame, read in zip(frames, semantic["frame_reads"])
        ],
        **{
            field: (
                _bound_composition(semantic["claims"]["canvas_layout"], semantic[field])
                if field == "composition"
                else semantic[field]
            )
            for field in VISUAL_FIELDS
        },
    }
    return observation, dict(semantic["claims"])


def compare_reference_claims(
    shot_id: str,
    generator: Mapping[str, str],
    reviewer: Mapping[str, str],
) -> list[dict[str, str]]:
    """Classify direct opposites from two independent frame reads.

    Subject presence, canvas layout, burned-in text and severe usability are
    consequential visible facts, so concrete contradictions remain hard. A
    burned-in-text presence report also blocks against unknown because silently
    dropping visible subtitle grammar is a coverage failure.
    Day/night, indoor/outdoor, camera motion and sparse subject motion remain
    advisories without choosing a model as the winner.
    """
    if set(generator) != MODEL_CLAIM_KEYS or set(reviewer) != MODEL_CLAIM_KEYS:
        _fail("reference claim comparison requires the closed claim shape")
    policies = {
        "indoor_outdoor": (frozenset(("indoor", "outdoor")), "advisory"),
        "day_night": (frozenset(("day", "night")), "advisory"),
        "people_presence": (frozenset(("present", "absent")), "hard"),
        "camera_motion": (frozenset(("static", "moving")), "advisory"),
        "subject_motion": (frozenset(("static", "moving")), "advisory"),
        "canvas_layout": (
            frozenset(("full_frame", "portrait_insert", "other_matted")),
            "hard",
        ),
        "burned_in_text": (frozenset(("present", "absent")), "hard"),
        "severe_quality_issue": (frozenset(("present", "absent")), "hard"),
    }
    disagreements: list[dict[str, str]] = []
    for field in MODEL_CLAIM_FIELDS:
        concrete_values, kind = policies[field]
        left = generator[field]
        right = reviewer[field]
        presence_gap = field == "burned_in_text" and left != right and "present" in {left, right}
        if presence_gap or (left != right and left in concrete_values and right in concrete_values):
            disagreements.append(
                {
                    "shot_id": shot_id,
                    "kind": kind,
                    "field": field,
                    "generator": left,
                    "reviewer": right,
                }
            )
    return disagreements


def _reject_audio_claims(value: str, name: str) -> None:
    """Reject explicit audio assertions while allowing ordinary visual prose.

    The canonical review has a fixed ``audio_not_reviewed`` field outside the
    provider row.  A provider row may not smuggle an audio result through an
    unknown key (closed-key validation handles that) or through an explicit
    statement in a visual field/read observation.  Ordinary visually grounded
    actions such as ``a person speaks`` are not rejected unless the text makes
    an audio-review assertion.
    """
    match = _AUDIO_CLAIM_RE.search(value)
    if not match:
        return
    context = value[max(0, match.start() - 12) : min(len(value), match.end() + 24)].lower()
    if re.search(
        r"\b(?:audio|dialogue|spoken\s+words?|speech|voice(?:over)?|sound(?:track)?|silence|ambience|ambient\s+sound|music)\b\s*"
        r"(?:(?:is|was|were|sounds?|heard|recorded|present|absent|clear|unclear|reviewed|not\s+reviewed|contains?)\b|[:=])",
        context,
    ):
        _fail(f"{name} must not make an audio claim")


def _validate_frame_read(read: Any, expected_index: int, *, context: str) -> dict[str, Any]:
    if not isinstance(read, dict) or set(read) != READ_KEYS:
        _fail(f"{context} frame read shape is not closed")
    index = read.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or index != expected_index:
        _fail(f"{context} frame read index is missing, duplicated, or out of order")
    if read.get("read") is not True:
        _fail(f"{context} frame must be marked read=true")
    observation = _nonblank_string(read.get("observation"), f"{context} observation")
    normalized = _normalize_summary(observation)
    if (
        not normalized
        or _PLACEHOLDER_RE.search(observation)
        or normalized in {"frame", "image", "frame read", "read frame", "image frame", "placeholder"}
        or re.fullmatch(r"(?:frame|image) \d+", normalized) is not None
    ):
        _fail(f"{context} needs a concrete frame observation")
    _reject_audio_claims(observation, f"{context} observation")
    return {"index": index, "read": True, "observation": observation}


def _validate_observation_row(
    observation: Any,
    expected: dict[str, Any],
    *,
    context: str,
) -> dict[str, Any]:
    if not isinstance(observation, dict) or set(observation) != OBSERVATION_KEYS:
        _fail(f"{context} observation shape is not closed")
    if observation.get("mechanical_analysis_sha256") != expected["mechanical_analysis_sha256"]:
        _fail(f"{context} mechanical binding is stale")
    if observation.get("reference_file_sha256") != expected["reference_file_sha256"]:
        _fail(f"{context} source binding is stale")
    if observation.get("shot_id") != expected["shot_id"]:
        _fail(f"{context} shot is missing, duplicated, or out of order")

    expected_indices = [frame["index"] for frame in expected["frames"]]
    expected_frames = expected["frames"]
    frame_evidence = observation.get("frame_evidence")
    if not isinstance(frame_evidence, list) or len(frame_evidence) != len(expected_frames):
        _fail(f"{context} frame evidence is incomplete")
    normalized_evidence: list[dict[str, Any]] = []
    for position, (evidence, expected_frame) in enumerate(zip(frame_evidence, expected_frames), 1):
        _validate_frame_task(evidence, expected_frame, context=f"{context} frame evidence {position}")
        normalized_evidence.append(dict(evidence))

    frame_indices = observation.get("frame_indices")
    if (
        not isinstance(frame_indices, list)
        or any(isinstance(index, bool) or not isinstance(index, int) for index in frame_indices)
        or frame_indices != expected_indices
    ):
        _fail(f"{context} frame indices are missing, duplicated, or out of order")
    reads = observation.get("frame_reads")
    if not isinstance(reads, list) or len(reads) != len(expected_indices):
        _fail(f"{context} frame reads are incomplete")
    normalized_reads = [
        _validate_frame_read(read, expected_index, context=f"{context} frame {position}")
        for position, (read, expected_index) in enumerate(zip(reads, expected_indices), 1)
    ]

    normalized: dict[str, Any] = {
        "mechanical_analysis_sha256": expected["mechanical_analysis_sha256"],
        "reference_file_sha256": expected["reference_file_sha256"],
        "shot_id": expected["shot_id"],
        "frame_evidence": normalized_evidence,
        "frame_indices": list(frame_indices),
        "frame_reads": normalized_reads,
    }
    visual_values: list[str] = []
    for field in VISUAL_FIELDS:
        value = _nonblank_string(observation.get(field), f"{context} {field}")
        _reject_audio_claims(value, f"{context} {field}")
        if _PLACEHOLDER_RE.search(value):
            _fail(f"{context} contains a placeholder visual field")
        normalized[field] = value
        visual_values.append(value)

    description = " ".join(visual_values).lower()
    normalized_description = _normalize_summary(description)
    if any(_normalize_summary(token) in normalized_description for token in _CANONICAL_PLACEHOLDERS):
        _fail(f"{context} contains a placeholder visual summary")
    return normalized


def _validate_observation_rows(
    mechanical: dict[str, Any],
    observations: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(observations, list):
        _fail("reference vision observations must be an ordered list of shot rows")
    expected_binding = {
        "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"],
    }
    expected_rows = [
        {**row, **expected_binding}
        for row in _mechanical_rows(mechanical)
    ]
    if len(observations) != len(expected_rows):
        _fail("reference vision observations must cover every mechanical shot exactly once")
    try:
        payload = json.dumps(
            observations,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError):
        _fail("reference vision observations must be finite JSON values")
    if len(payload.encode("utf-8")) > MAX_OBSERVATION_BYTES:
        _fail("reference vision observations exceed the size cap")
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for position, (observation, expected) in enumerate(zip(observations, expected_rows), 1):
        if isinstance(observation, dict) and observation.get("shot_id") in seen_ids:
            _fail("reference vision observations contain a duplicate shot")
        if isinstance(observation, dict) and isinstance(observation.get("shot_id"), str):
            seen_ids.add(observation["shot_id"])
        normalized.append(
            _validate_observation_row(observation, expected, context=f"shot {position}")
        )

    fingerprints: set[str] = set()
    for row in normalized:
        fingerprint = _normalize_summary(" ".join(row[field] for field in VISUAL_FIELDS))
        if not fingerprint:
            _fail("reference visual summary must be concrete")
        if fingerprint in fingerprints:
            _fail("reference visual summaries must not repeat")
        fingerprints.add(fingerprint)
    return normalized


def validate_reference_vision_observation(
    observation: dict[str, Any],
    mechanical_analysis: dict[str, Any] | str | Path,
) -> dict[str, Any]:
    """Validate and normalize one provider observation row.

    The row is checked against the mechanical shot named by ``shot_id``.  A
    single row cannot establish whole-review order or duplicate-shot coverage;
    callers should use :func:`assemble_reference_interpretations` for the
    complete set.
    """
    mechanical = _load_mechanical(mechanical_analysis)
    if not isinstance(observation, dict):
        _fail("reference vision observation must be an object")
    shot_id = observation.get("shot_id")
    expected = next((row for row in _mechanical_rows(mechanical) if row["shot_id"] == shot_id), None)
    if expected is None:
        _fail("reference vision observation shot is unknown")
    expected = {
        **expected,
        "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"],
    }
    return _validate_observation_row(observation, expected, context=f"shot {shot_id}")


def validate_reference_vision_observations(
    mechanical_analysis: dict[str, Any] | str | Path,
    observations: list[dict[str, Any]],
    *,
    plan: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Validate the complete ordered provider boundary and retain evidence.

    The returned rows still contain binding fields and frame_evidence.  This
    is the handoff a main integration can retain for audit/provenance;
    assemble_reference_interpretations deliberately strips those fields for
    the canonical commit contract.
    """
    mechanical = _load_mechanical(mechanical_analysis)
    if plan is not None:
        validate_reference_vision_plan(plan, mechanical)
    return _validate_observation_rows(mechanical, observations)


def _canonical_interpretations(normalized: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "shot_id": row["shot_id"],
            "frame_indices": list(row["frame_indices"]),
            "frame_reads": [dict(read) for read in row["frame_reads"]],
            **{field: row[field] for field in VISUAL_FIELDS},
        }
        for row in normalized
    ]


def assemble_reference_interpretations(
    mechanical_analysis: dict[str, Any] | str | Path,
    observations: Sequence[dict[str, Any]],
    *,
    plan: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Assemble complete provider rows into canonical commit interpretations.

    ``observations`` must be flat and in mechanical shot order.  If ``plan``
    is supplied it is validated against the same mechanical artifact before
    assembly, which catches a plan from an older analysis.  The return value
    is a fresh list with exactly ``INTERPRETATION_KEYS`` per row; no provider
    trust/audio fields or plan metadata leak into the canonical input.
    """
    normalized = validate_reference_vision_observations(
        mechanical_analysis,
        observations,
        plan=plan,
    )
    return _canonical_interpretations(normalized)


def assemble_reference_vision_result(
    mechanical_analysis: dict[str, Any] | str | Path,
    observations: list[dict[str, Any]],
    *,
    plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return an audit-ready pure assembly with evidence and interpretations.

    observations is retained in normalized form so callers can persist or
    compare provider evidence at their own boundary.  The nested
    interpretations value remains the exact list accepted by the existing
    reference commit path.  The result has no self-hash and is not a canonical
    file.
    """
    mechanical = _load_mechanical(mechanical_analysis)
    resolved_plan = plan if plan is not None else build_reference_vision_plan(mechanical)
    normalized = validate_reference_vision_observations(
        mechanical,
        observations,
        plan=resolved_plan,
    )
    return {
        "plan": resolved_plan,
        "observations": normalized,
        "interpretations": _canonical_interpretations(normalized),
    }


# Concise aliases make the sidecar usable by provider adapters while keeping
# one implementation and one contract surface.  They do not create alternate
# payload shapes or additional artifacts.
build_plan = build_reference_vision_plan
validate_plan = validate_reference_vision_plan
assemble_observations = assemble_reference_interpretations
assemble_reference_vision_observations = assemble_reference_interpretations


__all__ = [
    "BATCH_KEYS",
    "DEFAULT_BATCH_SIZE",
    "FRAME_FIELDS",
    "INTERPRETATION_KEYS",
    "MAX_BATCH_SIZE",
    "MIN_NORMAL_BATCH_SIZE",
    "MODEL_CLAIM_FIELDS",
    "MODEL_CLAIM_KEYS",
    "MODEL_CLAIM_VALUES",
    "MODEL_OUTPUT_KEYS",
    "MODEL_READ_FIELDS",
    "OBSERVATION_KEYS",
    "PLAN_KEYS",
    "READ_FIELDS",
    "SCHEMA_VERSION",
    "SHOT_TASK_KEYS",
    "VISUAL_FIELDS",
    "ReferenceVisionPlanError",
    "assemble_observations",
    "assemble_reference_interpretations",
    "assemble_reference_vision_result",
    "assemble_reference_vision_observations",
    "bind_reference_model_output",
    "build_plan",
    "build_reference_vision_plan",
    "compare_reference_claims",
    "reference_frame_id",
    "reference_model_output_schema",
    "validate_plan",
    "validate_reference_model_output",
    "validate_reference_vision_observation",
    "validate_reference_vision_observations",
    "validate_reference_vision_plan",
]
