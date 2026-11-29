"""Strict reference-artifact to normalized idea brief planner (remake / hybrid).

This planner is not an LLM and never claims to understand imagery, mood, or
semantics.  It turns one strict, frame-reviewed reference analysis into a
``contracts/normalized_idea_brief.schema.json`` brief that the existing
compilers accept directly:

* ``scripts.intent_compilers.compile_reference_strict`` (the production
  remake path) accepts ``structure``/``slots``/``blueprint_id``/``profile``
  from the planned brief;
* ``scripts.hybrid_compiler.compile_hybrid`` accepts the planned brief as its
  ``brief`` argument together with the same mechanical analysis, frame review,
  and a material inventory.

Product boundaries
------------------
* Only strict Phase 17 evidence is accepted: the planner always calls
  ``validate_reference_mechanical_analysis`` and
  ``validate_reference_frame_review`` first.  That gate requires
  ``status=verified``, complete shot coverage, every supplied frame read with
  an observation, an internally bound review receipt, unchanged source/frame/
  sidecar bytes, and ``audio_status=audio_not_reviewed``.  OpenMontage
  ``unverified_raw`` output or any mechanical-only analysis is rejected
  because it cannot satisfy those receipts/statuses.
* One reference shot becomes exactly one beat and one slot, in mechanical shot
  order.  More shots than ``max_slots`` never truncates: the call fails closed
  and reports actual vs. cap.  Duplicate ids, overlapping, reverse-ordered, or
  non-positive shot ranges are rejected, as are missing/extra frame-review
  mappings (the strict validators already bind review rows 1:1 to shots).
* Visual grammar comes only from the frame review: every slot's
  ``visual_query``/``editorial_role`` embeds the reviewed subject, action,
  timing, composition, movement, lighting, quality control, and editorial use
  verbatim.  Mechanical metadata contributes only timing (ids, ranges, frame
  hashes); it never masquerades as visual content.  Audio is never inferred:
  the strict review contract enforces ``audio_not_reviewed``, so no brief text
  claims dialogue, ambience, or silence.
* Default deliverable duration equals the total content duration of the
  detected shots (``sum(out_seconds - in_seconds)``); time gaps that carry no
  shot and no visual evidence are never disguised as shots.  With an explicit
  ``target_duration_seconds`` each slot is scaled proportionally to its
  reference shot duration at centisecond resolution using a deterministic
  largest-remainder distribution, so ``sum(beats) == sum(slots) ==
  deliverables[0].duration_seconds`` holds exactly and every slot is positive.
  If the target is too short to give every shot at least 0.01 s the call fails
  closed.  Slot count and durations are reference-driven: no shot is ever
  dropped, merged, or re-split, and profile shot-target ceilings do not
  re-shape the reference rhythm.  The overall deliverable is capped at
  3600 s; the existing coverage logic matches production candidates only from
  segments at least as long as the target duration.
* remake: the reference contributes pacing/composition/movement/edit grammar
  only.  The single per-slot semantic requirement is search-only
  (``required=false``, ``eligibility_layer="search_only"``); no stable fact is
  ever manufactured from the reference.
* hybrid: the reference rhythm/shot sequence is preserved (same beats/slots/
  durations, same strict evidence), and ``user_idea`` is added to every slot
  only as search-only recall (query suffix + one search-only requirement).
  The strict reference evidence is never rewritten.
* Every brief carries the local-only capability policy with external
  generation disabled and an empty grant; each call deep-copies the policy so
  no two briefs share mutable state.
* The planner is deterministic: identical inputs produce byte-identical
  canonical JSON, and any change in reference evidence, user idea, or target
  duration changes the derived blueprint id (an explicit ``blueprint_id`` is
  honored as-is).  It is a pure, read-only function: the strict validators
  hash local evidence files, but nothing is written, no subprocess is
  spawned, no network is used, and Resolve/DBs are never touched.
* All 8 ``editing_blueprint.PROFILES`` are supported with per-profile
  deliverable kinds, role sequences, ending kinds, and recall fields aligned
  to ``scripts/idea_planner.PROFILE_STRATEGY`` and the route tables.
  Production (``scripts/production_run.py``) currently opens only
  ``PRODUCTION_OPEN_PROFILES``; the planner itself plans any of the 8.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

try:
    from .contract_schema import ContractSchemaError, validate_schema
    from .editing_blueprint import PROFILES, BlueprintError, canonical_sha256, route
    from .idea_planner import PROFILE_STRATEGY
    from .phase17_contracts import validate_reference_frame_review, validate_reference_mechanical_analysis
except ImportError:  # pragma: no cover - standalone execution fallback
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import PROFILES, BlueprintError, canonical_sha256, route
    from idea_planner import PROFILE_STRATEGY
    from phase17_contracts import validate_reference_frame_review, validate_reference_mechanical_analysis

ROOT = Path(__file__).resolve().parents[1]
IDEA_SCHEMA: dict[str, Any] = json.loads((ROOT / "contracts/normalized_idea_brief.schema.json").read_text(encoding="utf-8"))

BRIEF_VERSION = "mac-intent-brief-1"
COMPILER = "reference-brief-planner-v1"
BLUEPRINT_ID_PREFIX = "reference-brief-"
MODES = {"remake", "hybrid"}
RESOLUTION_SECONDS = 0.01  # every duration is an integer multiple of one centisecond
MIN_SLOT_SECONDS = RESOLUTION_SECONDS  # every slot must give its shot at least 0.01 s
MAX_TOTAL_DURATION_SECONDS = 3600.0
DEFAULT_MAX_SLOTS = 24
MAX_MAX_SLOTS = 24
MAX_IDEA_CHARS = 2000
REQUIREMENT_ID_REFERENCE = "reference-grammar-search-only"
REQUIREMENT_ID_IDEA = "idea-search-only"
AUDIO_STATUS = "audio_not_reviewed"
# Mirrors scripts/production_run.py PROFILES: production currently opens only
# these three profiles, while the planner supports every editing_blueprint
# profile for planning purposes.
PRODUCTION_OPEN_PROFILES = frozenset({"story_montage", "talking_head", "clip_factory"})

_MIN_SLOT_CENTIS = int(round(MIN_SLOT_SECONDS / RESOLUTION_SECONDS))
_MAX_TOTAL_CENTIS = int(round(MAX_TOTAL_DURATION_SECONDS / RESOLUTION_SECONDS))
_QUANTUM_TOLERANCE = 1e-9

CAPABILITY_POLICY: dict[str, Any] = {
    "policy_mode": "local_only",
    "allowed_capabilities": [],
    "external_generation": {"enabled": False},
    "approved_records": [],
}

_VISUAL_QUERY_FIELDS = ("subject", "action", "composition", "movement", "lighting", "quality_control")
_EDITORIAL_FIELDS = ("timing", "editorial_use")


class ReferenceBriefPlannerError(BlueprintError):
    """Raised when reference evidence or a planned brief violates a boundary.

    Subclasses ``BlueprintError`` so callers that already handle the pipeline
    error type keep working; planner-specific failures are catchable as this
    class.
    """


def _finite_number(value: Any, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ReferenceBriefPlannerError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ReferenceBriefPlannerError(f"{name} must be finite")
    return result


def _quantize_seconds(value: Any, name: str) -> int:
    """Round a positive duration to centiseconds, failing below resolution."""
    number = _finite_number(value, name)
    centis = int(round(number / RESOLUTION_SECONDS))
    if centis < _MIN_SLOT_CENTIS:
        raise ReferenceBriefPlannerError(f"{name} is below the {RESOLUTION_SECONDS:g}s resolution")
    if centis > _MAX_TOTAL_CENTIS:
        raise ReferenceBriefPlannerError(f"{name} must be at most {MAX_TOTAL_DURATION_SECONDS:g}s")
    return centis


def _is_centi_quantized(value: float) -> bool:
    return abs(value * 100.0 - round(value * 100.0)) <= _QUANTUM_TOLERANCE


def _clean_idea(idea: Any) -> str:
    if not isinstance(idea, str):
        raise ReferenceBriefPlannerError("user_idea must be a string")
    for char in idea:
        code = ord(char)
        if (code < 32 and char not in "\t\n\r") or code == 127:
            raise ReferenceBriefPlannerError("user_idea must not contain control characters")
        if 0xD800 <= code <= 0xDFFF:
            raise ReferenceBriefPlannerError("user_idea must not contain surrogate code points")
    clean = " ".join(idea.split())
    if not clean:
        raise ReferenceBriefPlannerError("user_idea must be non-empty")
    if len(clean) > MAX_IDEA_CHARS:
        raise ReferenceBriefPlannerError(f"user_idea must be at most {MAX_IDEA_CHARS} characters")
    return clean


def _strategy(profile: str) -> dict[str, Any]:
    if profile not in PROFILE_STRATEGY:
        raise ReferenceBriefPlannerError(f"no planner strategy for production_profile {profile!r}")
    return PROFILE_STRATEGY[profile]


def _role_sequence(strategy: dict[str, Any], count: int) -> list[str]:
    roles = strategy["roles"]
    if count == 1:
        return [roles[0]]
    if count == 2:
        return [roles[0], roles[-1]]
    return [roles[0]] + [roles[1]] * (count - 2) + [roles[-1]]


def _validate_artifacts(mechanical: dict[str, Any], review: dict[str, Any]) -> None:
    """Gate: strict Phase 17 mechanical + frame-review validators run first."""
    try:
        validate_reference_mechanical_analysis(mechanical)
        validate_reference_frame_review(review, mechanical)
    except BlueprintError as exc:
        raise ReferenceBriefPlannerError(f"strict reference evidence rejected: {exc}") from exc


def _check_shot_ordering(shots: list[dict[str, Any]]) -> None:
    """Reference shots must be chronological and non-overlapping.

    The mechanical validator already rejects duplicate ids and non-positive
    ranges; overlap and reverse ordering are planner-level boundaries.
    """
    previous_out: float | None = None
    for shot in shots:
        in_seconds = float(shot["in_seconds"])
        out_seconds = float(shot["out_seconds"])
        if previous_out is not None and in_seconds < previous_out:
            raise ReferenceBriefPlannerError(
                "reference shots must be chronological and non-overlapping; "
                f"shot {shot['id']!r} starts at {in_seconds:g}s before the previous shot ended at {previous_out:g}s"
            )
        previous_out = out_seconds


def _scale_shot_durations(
    shot_durations: list[float], reference_duration: float, target_centis: int
) -> list[int]:
    """Deterministic largest-remainder scaling of shot durations to target.

    Returns centisecond durations whose sum is exactly ``target_centis``.
    Ties in fractional remainders are broken by shot order (earlier shot wins
    the extra centisecond), so the mapping is stable for identical inputs.
    """
    raw: list[tuple[float, int]] = []
    base = 0
    for duration in shot_durations:
        value = duration * target_centis / reference_duration
        floor = int(value)
        raw.append((value, floor))
        base += floor
    raw_sum = sum(value for value, _ in raw)
    if abs(raw_sum - target_centis) > _QUANTUM_TOLERANCE * max(1.0, float(target_centis)):
        raise ReferenceBriefPlannerError("internal duration scaling error: raw shares do not sum to target")
    extra = target_centis - base
    if not 0 <= extra < len(shot_durations):
        raise ReferenceBriefPlannerError(
            "internal duration scaling error: largest-remainder remainder must be within 0..shot_count-1"
        )
    centis = [floor for _, floor in raw]
    if extra:
        order = sorted(range(len(raw)), key=lambda index: (-(raw[index][0] - raw[index][1]), index))
        for index in order[:extra]:
            centis[index] += 1
    if sum(centis) != target_centis:
        raise ReferenceBriefPlannerError("internal duration scaling error: scaled slots do not sum exactly to target")
    if any(centi < _MIN_SLOT_CENTIS for centi in centis):
        raise ReferenceBriefPlannerError(
            f"target_duration_seconds is too short for {len(shot_durations)} reference shots: "
            f"every shot needs at least {MIN_SLOT_SECONDS:g}s, minimum {len(shot_durations) * MIN_SLOT_SECONDS:g}s"
        )
    return centis


def _grammar_text(row: dict[str, Any]) -> str:
    return (
        f"reference shot {row['shot_id']}: "
        + "; ".join(f"{field} {row[field]}" for field in _VISUAL_QUERY_FIELDS)
    )


def _editorial_role_text(row: dict[str, Any], beat_role: str, mode: str) -> str:
    text = (
        f"{beat_role} beat; reference shot {row['shot_id']}: "
        + "; ".join(f"{field} {row[field]}" for field in _EDITORIAL_FIELDS)
        + f"; reference grammar only; no stable facts; audio_status {AUDIO_STATUS}"
    )
    if mode == "hybrid":
        text += "; user idea search-only recall; no agent decomposition"
    return text


def _reference_requirement(strategy: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": REQUIREMENT_ID_REFERENCE,
        "field": strategy["recall_field"],
        "accepted_values": [_grammar_text(row)],
        "required": False,
        "match": "token",
        "eligibility_layer": "search_only",
    }


def _idea_requirement(strategy: dict[str, Any], idea: str) -> dict[str, Any]:
    return {
        "id": REQUIREMENT_ID_IDEA,
        "field": strategy["recall_field"],
        "accepted_values": [idea],
        "required": False,
        "match": "token",
        "eligibility_layer": "search_only",
    }


def _plan_parts(
    mechanical: dict[str, Any],
    review: dict[str, Any],
    profile: str,
    mode: str,
    idea: str | None,
    target_centis: int | None,
) -> dict[str, Any]:
    """Build every brief field except ``blueprint_id``.

    Pure and deterministic: raises on any strict-evidence, ordering, or
    duration boundary violation and never mutates its inputs.
    """
    _validate_artifacts(mechanical, review)
    strategy = _strategy(profile)
    shot_rows = mechanical["detected_shots"]
    reviewed_rows = review["shots"]
    if [row["shot_id"] for row in reviewed_rows] != [shot["id"] for shot in shot_rows]:
        # The strict validator already enforces this; kept as a hard invariant
        # so the planner can never map review text onto the wrong shot.
        raise ReferenceBriefPlannerError("frame review rows must map one-to-one to mechanical shots in order")
    _check_shot_ordering(shot_rows)

    shot_durations = [float(shot["out_seconds"]) - float(shot["in_seconds"]) for shot in shot_rows]
    content_duration = sum(shot_durations)
    content_centis = _quantize_seconds(content_duration, "reference shot content duration")
    if target_centis is None:
        target_centis = content_centis
    slot_centis = _scale_shot_durations(shot_durations, content_duration, target_centis)
    durations = [centi / 100.0 for centi in slot_centis]
    total_seconds = sum(durations)
    roles = _role_sequence(strategy, len(durations))

    beats = [
        {"id": f"b{index + 1}", "order": index, "role": roles[index], "duration_seconds": durations[index]}
        for index in range(len(durations))
    ]
    if mode == "hybrid" and idea is None:
        raise ReferenceBriefPlannerError("hybrid planning requires a user_idea")
    slots = []
    for index, row in enumerate(reviewed_rows):
        if mode == "hybrid":
            requirement = _idea_requirement(strategy, idea)
            visual_query = f"{_grammar_text(row)} | user idea: {idea}"
        else:
            requirement = _reference_requirement(strategy, row)
            visual_query = _grammar_text(row)
        slots.append(
            {
                "id": f"s{index + 1}",
                "beat_id": f"b{index + 1}",
                "required": True,
                "target_duration_seconds": durations[index],
                "visual_query": visual_query,
                "semantic_requirements": [requirement],
                "editorial_role": _editorial_role_text(row, roles[index], mode),
            }
        )
    return {
        "brief_version": BRIEF_VERSION,
        "production_profile": profile,
        "delivery_promise": route(mode, profile)["default_delivery_promise"],
        "deliverables": [{"id": "hero", "kind": strategy["deliverable_kind"], "duration_seconds": total_seconds}],
        "structure": {"beats": beats, "ending": {"kind": strategy["ending_kind"]}},
        "slots": slots,
        "support_layers": [],
        "capability_policy": copy.deepcopy(CAPABILITY_POLICY),
        "compiler": COMPILER,
    }


def _derive_blueprint_id(brief_body: dict[str, Any], mechanical_sha: str, review_sha: str) -> str:
    payload = {
        "brief": brief_body,
        "mechanical_analysis_sha256": mechanical_sha,
        "reference_frame_review_sha256": review_sha,
    }
    return f"{BLUEPRINT_ID_PREFIX}{canonical_sha256(payload)[:16]}"


def _infer_mode(brief: dict[str, Any]) -> str:
    ids = {requirement["id"] for slot in brief["slots"] for requirement in slot["semantic_requirements"]}
    if ids == {REQUIREMENT_ID_REFERENCE}:
        return "remake"
    if ids == {REQUIREMENT_ID_IDEA}:
        return "hybrid"
    raise ReferenceBriefPlannerError("brief requirements do not match a reference planner mode")


def build_reference_brief(
    mechanical_analysis: dict[str, Any],
    frame_review: dict[str, Any],
    production_profile: str = "story_montage",
    *,
    mode: str = "remake",
    user_idea: str | None = None,
    target_duration_seconds: float | None = None,
    blueprint_id: str | None = None,
    max_slots: int = DEFAULT_MAX_SLOTS,
) -> dict[str, Any]:
    """Plan a normalized idea brief from strict reference evidence.

    Parameters
    ----------
    mechanical_analysis : dict
        Phase 17 reference mechanical analysis; validated strictly first.
    frame_review : dict
        Phase 17 reference frame review; validated strictly first.  Every
        supplied frame must be read, every shot covered, and the receipt
        internally bound; OpenMontage unverified raw is rejected.
    production_profile : str
        One of the 8 ``editing_blueprint.PROFILES``; drives the fixed
        per-profile structure strategy.  ``mode`` must be allowed by the
        profile route (remake is not a route for podcast_repurpose,
        screen_demo, or explainer_animation).
    mode : str
        ``"remake"`` or ``"hybrid"`` only.  remake fails closed when
        ``user_idea`` is supplied; hybrid requires a non-empty ``user_idea``.
    user_idea : str | None
        For hybrid only: used solely as search-only recall (visual query
        suffix and one search-only requirement per slot).  Never a stable
        fact.
    target_duration_seconds : int | float | None
        Optional deliverable duration; when absent the total content duration
        of the detected shots (sum of shot durations) is used.  Slots are
        scaled proportionally at centisecond resolution with a deterministic
        largest-remainder distribution.  Fails closed when every shot cannot
        receive at least 0.01 s.
    blueprint_id : str | None
        Optional explicit brief id; otherwise derived deterministically from
        brief content plus both evidence SHAs.
    max_slots : int
        Slot cap within 1..24 (default 24).  More reference shots never
        truncate; the call fails closed and reports actual vs. cap.
    """
    if not isinstance(mechanical_analysis, dict):
        raise ReferenceBriefPlannerError("mechanical_analysis must be an object")
    if not isinstance(frame_review, dict):
        raise ReferenceBriefPlannerError("frame_review must be an object")
    if mode not in MODES:
        raise ReferenceBriefPlannerError(f"mode must be one of {sorted(MODES)}; got {mode!r}")
    if production_profile not in PROFILES or production_profile not in PROFILE_STRATEGY:
        raise ReferenceBriefPlannerError(f"unknown production_profile {production_profile!r}")
    try:
        route(mode, production_profile)
    except BlueprintError as exc:
        raise ReferenceBriefPlannerError(f"incompatible mode/profile: {mode}+{production_profile} ({exc})") from exc
    if not isinstance(max_slots, int) or isinstance(max_slots, bool) or not 1 <= max_slots <= MAX_MAX_SLOTS:
        raise ReferenceBriefPlannerError(f"max_slots must be an integer within 1..{MAX_MAX_SLOTS}")
    if blueprint_id is not None and (not isinstance(blueprint_id, str) or not blueprint_id.strip()):
        raise ReferenceBriefPlannerError("blueprint_id must be a non-empty string")

    clean_idea = None
    if mode == "hybrid":
        clean_idea = _clean_idea(user_idea)
    elif user_idea is not None:
        raise ReferenceBriefPlannerError(
            "remake mode must not carry a user_idea; the reference is grammar-only. "
            "Use mode='hybrid' to add a user idea as search-only recall"
        )

    target_centis = None
    if target_duration_seconds is not None:
        target_centis = _quantize_seconds(target_duration_seconds, "target_duration_seconds")

    parts = _plan_parts(mechanical_analysis, frame_review, production_profile, mode, clean_idea, target_centis)
    count = len(parts["slots"])
    if count > max_slots:
        raise ReferenceBriefPlannerError(
            f"reference has {count} shots which exceeds max_slots={max_slots}; "
            "refusing to truncate; raise max_slots or reduce the reference scope"
        )

    brief = dict(parts)
    brief["blueprint_id"] = _derive_blueprint_id(
        {key: value for key, value in brief.items() if key != "blueprint_id"},
        mechanical_analysis["reference_mechanical_analysis_sha256"],
        frame_review["reference_frame_review_sha256"],
    )
    if blueprint_id is not None:
        brief["blueprint_id"] = blueprint_id
    return validate_reference_brief(
        brief,
        mode=mode,
        production_profile=production_profile,
        user_idea=clean_idea,
        target_duration_seconds=target_centis / 100.0 if target_centis is not None else None,
        max_slots=max_slots,
        mechanical_analysis=mechanical_analysis,
        frame_review=frame_review,
        expected_blueprint_id=brief["blueprint_id"],
    )


def validate_reference_brief(
    brief: dict[str, Any],
    *,
    mode: str | None = None,
    production_profile: str | None = None,
    user_idea: str | None = None,
    target_duration_seconds: float | None = None,
    max_slots: int | None = None,
    mechanical_analysis: dict[str, Any] | None = None,
    frame_review: dict[str, Any] | None = None,
    expected_blueprint_id: str | None = None,
) -> dict[str, Any]:
    """Validator-facing check of every planner invariant.

    Structural invariants (schema, capability policy, search-only discipline,
    exact duration sums, deterministic ids/roles/orders, per-profile strategy
    alignment, hard slot cap) are always enforced.  Keyword cross-checks are
    optional: mode, production_profile, user_idea, target_duration_seconds,
    max_slots, the strict evidence artifacts (both or neither), and
    ``expected_blueprint_id``.  When the artifacts are supplied the brief is
    rebuilt from them and compared field-for-field, so tampered visual
    grammar, durations, or mappings are rejected.  Whenever
    ``expected_blueprint_id`` is supplied (with or without artifacts) the
    brief id must equal it exactly.  With artifacts and no expected id, the
    brief id must equal the deterministic derived id; an id that matches
    neither is rejected instead of being silently treated as explicit.
    Raises ``ReferenceBriefPlannerError`` on any violation and returns the
    brief.
    """
    if expected_blueprint_id is not None and (not isinstance(expected_blueprint_id, str) or not expected_blueprint_id.strip()):
        raise ReferenceBriefPlannerError("expected_blueprint_id must be a non-empty string")
    if not isinstance(brief, dict):
        raise ReferenceBriefPlannerError("brief must be an object")
    try:
        validate_schema(brief, IDEA_SCHEMA)
    except ContractSchemaError as exc:
        raise ReferenceBriefPlannerError(f"reference brief schema violation: {exc}") from exc
    brief_id = brief["blueprint_id"]
    if expected_blueprint_id is not None and brief_id != expected_blueprint_id:
        raise ReferenceBriefPlannerError("brief blueprint_id does not match expected_blueprint_id")
    if brief.get("compiler") != COMPILER:
        raise ReferenceBriefPlannerError("brief compiler must be reference-brief-planner-v1")
    if brief.get("brief_version") != BRIEF_VERSION:
        raise ReferenceBriefPlannerError("brief_version must be mac-intent-brief-1")
    if brief.get("capability_policy") != CAPABILITY_POLICY:
        raise ReferenceBriefPlannerError("capability policy must be local_only with external generation disabled")

    profile = brief["production_profile"]
    strategy = _strategy(profile)
    if production_profile is not None and profile != production_profile:
        raise ReferenceBriefPlannerError("brief production_profile does not match the requested profile")
    inferred_mode = _infer_mode(brief)
    if brief.get("delivery_promise") != route(inferred_mode, profile)["default_delivery_promise"]:
        raise ReferenceBriefPlannerError("delivery_promise does not match the mode/profile route")

    beats = brief["structure"]["beats"]
    slots = brief["slots"]
    count = len(slots)
    if count != len(beats):
        raise ReferenceBriefPlannerError("brief must have exactly one beat per slot")
    if count < 1:
        raise ReferenceBriefPlannerError("brief must have at least one slot")
    if count > MAX_MAX_SLOTS:
        raise ReferenceBriefPlannerError(f"brief must have at most {MAX_MAX_SLOTS} slots")
    if [beat["id"] for beat in beats] != [f"b{index + 1}" for index in range(count)]:
        raise ReferenceBriefPlannerError("beat ids must be the deterministic sequence b1..bN")
    if [slot["id"] for slot in slots] != [f"s{index + 1}" for index in range(count)]:
        raise ReferenceBriefPlannerError("slot ids must be the deterministic sequence s1..sN")
    if [beat["order"] for beat in beats] != list(range(count)):
        raise ReferenceBriefPlannerError("beat orders must be the deterministic sequence 0..N-1")
    if [slot["beat_id"] for slot in slots] != [beat["id"] for beat in beats]:
        raise ReferenceBriefPlannerError("slot beat_id must reference its own beat in order")
    expected_roles = _role_sequence(strategy, count)
    if [beat["role"] for beat in beats] != expected_roles:
        raise ReferenceBriefPlannerError("beat roles do not match the profile role sequence")
    if brief["structure"]["ending"].get("kind") != strategy["ending_kind"]:
        raise ReferenceBriefPlannerError("structure ending kind does not match the profile strategy")

    slot_durations = [float(slot["target_duration_seconds"]) for slot in slots]
    beat_durations = [float(beat["duration_seconds"]) for beat in beats]
    if beat_durations != slot_durations:
        raise ReferenceBriefPlannerError("beat durations must match slot durations per index")
    total_seconds = sum(slot_durations)
    if sum(beat_durations) != total_seconds:
        raise ReferenceBriefPlannerError("beat durations must sum exactly to the slot total")
    deliverables = brief["deliverables"]
    if len(deliverables) != 1:
        raise ReferenceBriefPlannerError("brief must carry exactly one deliverable")
    deliverable = deliverables[0]
    if deliverable["id"] != "hero" or deliverable["kind"] != strategy["deliverable_kind"]:
        raise ReferenceBriefPlannerError("deliverable kind does not match the profile strategy")
    if float(deliverable["duration_seconds"]) != total_seconds:
        raise ReferenceBriefPlannerError("deliverable duration must equal the exact slot total")
    if any(not _is_centi_quantized(value) for value in slot_durations):
        raise ReferenceBriefPlannerError("every slot duration must be a centisecond multiple")
    total_centis = int(round(total_seconds * 100.0))
    if total_centis < _MIN_SLOT_CENTIS:
        raise ReferenceBriefPlannerError("total duration must be positive")
    if total_centis > _MAX_TOTAL_CENTIS:
        raise ReferenceBriefPlannerError(f"total duration must be at most {MAX_TOTAL_DURATION_SECONDS:g}s")

    for slot in slots:
        if slot["required"] is not True:
            raise ReferenceBriefPlannerError("planned slots must be required")
        requirement_ids = [requirement["id"] for requirement in slot["semantic_requirements"]]
        if len(set(requirement_ids)) != len(requirement_ids):
            raise ReferenceBriefPlannerError("slot requirement ids must be unique")
        for requirement in slot["semantic_requirements"]:
            if requirement["required"] is not False:
                raise ReferenceBriefPlannerError("search-only requirements must have required=false")
            if requirement["eligibility_layer"] != "search_only":
                raise ReferenceBriefPlannerError("reference planner requirements must be search_only")
            if requirement["field"] != strategy["recall_field"]:
                raise ReferenceBriefPlannerError("requirement recall field does not match the profile strategy")
            if requirement["match"] != "token":
                raise ReferenceBriefPlannerError("reference planner requirements must use token matching")
            values = requirement["accepted_values"]
            if len(values) != 1 or not isinstance(values[0], str) or not values[0].strip():
                raise ReferenceBriefPlannerError("requirement accepted_values must be exactly one non-empty string")
    if mode is not None:
        if mode not in MODES:
            raise ReferenceBriefPlannerError(f"mode must be one of {sorted(MODES)}; got {mode!r}")
        if inferred_mode != mode:
            raise ReferenceBriefPlannerError("brief requirement discipline does not match the requested mode")
    if inferred_mode == "remake":
        if user_idea is not None:
            raise ReferenceBriefPlannerError("remake brief must not carry a user_idea")
        for slot in slots:
            requirements = slot["semantic_requirements"]
            if len(requirements) != 1 or requirements[0]["id"] != REQUIREMENT_ID_REFERENCE or requirements[0]["match"] != "token":
                raise ReferenceBriefPlannerError("remake slots must carry exactly the reference-grammar search-only requirement")
    else:
        clean_idea = _clean_idea(user_idea) if user_idea is not None else None
        for slot in slots:
            requirements = slot["semantic_requirements"]
            if len(requirements) != 1 or requirements[0]["id"] != REQUIREMENT_ID_IDEA or requirements[0]["match"] != "token":
                raise ReferenceBriefPlannerError("hybrid slots must carry exactly the idea search-only requirement")
            if clean_idea is not None and requirements[0]["accepted_values"] != [clean_idea]:
                raise ReferenceBriefPlannerError("hybrid idea recall must accept the cleaned user_idea only")

    if max_slots is not None:
        if not isinstance(max_slots, int) or isinstance(max_slots, bool) or not 1 <= max_slots <= MAX_MAX_SLOTS:
            raise ReferenceBriefPlannerError(f"max_slots must be an integer within 1..{MAX_MAX_SLOTS}")
        if count > max_slots:
            raise ReferenceBriefPlannerError(
                f"brief has {count} slots which exceeds max_slots={max_slots}; refusing to truncate"
            )

    if target_duration_seconds is not None:
        expected_centis = _quantize_seconds(target_duration_seconds, "target_duration_seconds")
        if total_centis != expected_centis:
            raise ReferenceBriefPlannerError("deliverable duration does not quantize to the requested total")
        if abs(total_seconds - expected_centis / 100.0) > RESOLUTION_SECONDS / 2.0 + _QUANTUM_TOLERANCE:
            raise ReferenceBriefPlannerError("deliverable duration drifts from the requested total by more than half a centisecond")

    if (mechanical_analysis is None) != (frame_review is None):
        raise ReferenceBriefPlannerError("mechanical_analysis and frame_review must be supplied together")
    if mechanical_analysis is not None and frame_review is not None:
        idea = None
        if inferred_mode == "hybrid":
            idea = slots[0]["semantic_requirements"][0]["accepted_values"][0]
        expected = _plan_parts(
            mechanical_analysis,
            frame_review,
            profile,
            inferred_mode,
            idea,
            total_centis,
        )
        for key in (
            "brief_version",
            "production_profile",
            "delivery_promise",
            "deliverables",
            "structure",
            "slots",
            "support_layers",
            "capability_policy",
            "compiler",
        ):
            if brief[key] != expected[key]:
                raise ReferenceBriefPlannerError(f"brief {key} does not match the strict reference evidence")
        derived_id = _derive_blueprint_id(
            {key: value for key, value in brief.items() if key != "blueprint_id"},
            mechanical_analysis["reference_mechanical_analysis_sha256"],
            frame_review["reference_frame_review_sha256"],
        )
        if expected_blueprint_id is None and brief_id != derived_id:
            raise ReferenceBriefPlannerError(
                "brief blueprint_id does not match the derived reference brief id; "
                "pass expected_blueprint_id explicitly when the id is intentional"
            )
    return brief


def plan_reference_brief(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`build_reference_brief`."""
    return build_reference_brief(*args, **kwargs)


__all__ = [
    "BRIEF_VERSION",
    "COMPILER",
    "BLUEPRINT_ID_PREFIX",
    "MODES",
    "RESOLUTION_SECONDS",
    "MIN_SLOT_SECONDS",
    "MAX_TOTAL_DURATION_SECONDS",
    "DEFAULT_MAX_SLOTS",
    "MAX_MAX_SLOTS",
    "MAX_IDEA_CHARS",
    "REQUIREMENT_ID_REFERENCE",
    "REQUIREMENT_ID_IDEA",
    "AUDIO_STATUS",
    "PRODUCTION_OPEN_PROFILES",
    "CAPABILITY_POLICY",
    "ReferenceBriefPlannerError",
    "build_reference_brief",
    "validate_reference_brief",
    "plan_reference_brief",
]
