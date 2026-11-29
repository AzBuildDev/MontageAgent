"""Deterministic multi-shot planner for one-line user ideas.

This planner is not an LLM: it never claims to understand imagery, mood, or
semantics.  It compiles ``(idea, production_profile, total_duration_seconds)``
into a normalized idea brief matching ``contracts/normalized_idea_brief.schema.json``
that ``scripts.intent_compilers.compile_create`` accepts as-is.

Product boundaries
------------------
* The raw idea text is used only as ``slot.visual_query`` and as a single
  ``search_only`` semantic-requirement recall condition per slot
  (``required=false``, ``match="token"``, ``eligibility_layer="search_only"``).
  It never becomes a stable fact: no required/stable requirement is derived
  from the idea, and no persons, places, weather, or moods are invented.
* Every brief carries the local-only capability policy with external
  generation disabled and an empty capability grant; nothing is generated
  off-machine.
* Total duration and per-shot duration are separate fields: the deliverable
  records the total, each beat/slot records its own shot duration.  All
  durations are integer multiples of 0.01 s, and the deliverable duration is
  defined as the float sum of the quantized shot durations, so
  ``sum(beats) == sum(slots) == deliverables[0].duration_seconds`` holds
  exactly in IEEE-754 arithmetic.
* All ids, roles, and orders are deterministic and unique for a given input
  tuple.  At least two slots are planned; totals below
  ``2 * MIN_SLOT_SECONDS`` collapse to a single slot.
* Slot count is capped (default 12, max 24) to prevent resource abuse, and
  every slot must respect the profile ``max_shot_seconds`` ceiling (6.0 s for
  story_montage) in every produced brief.  A call is feasible only when the
  total fits under that ceiling with at most ``max_slots`` shots
  (``total <= max_slots * strategy.max_shot_seconds`` with the default shot
  target); infeasible calls fail closed and report the minimum required slot
  count.  Longer totals are never planned as stretched single shots, and
  ``slot_duration_seconds`` overrides may never exceed ``max_shot_seconds``.
* Per-profile structure strategies (deliverable kind, role sequence, default
  and maximum shot durations, recall field, ending kind) are explicit tables
  below; the planner never infers them from the idea text.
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
except ImportError:  # pragma: no cover - standalone execution fallback
    from contract_schema import ContractSchemaError, validate_schema
    from editing_blueprint import PROFILES, BlueprintError, canonical_sha256, route

ROOT = Path(__file__).resolve().parents[1]
IDEA_SCHEMA = json.loads((ROOT / "contracts/normalized_idea_brief.schema.json").read_text(encoding="utf-8"))

BRIEF_VERSION = "mac-intent-brief-1"
COMPILER = "idea-planner-v1"
BLUEPRINT_ID_PREFIX = "idea-planner-"
REQUIREMENT_ID = "idea-search-only"

MAX_TOTAL_DURATION_SECONDS = 3600.0
MAX_IDEA_CHARS = 2000
RESOLUTION_SECONDS = 0.01  # every duration is an integer multiple of one centisecond
MIN_SLOT_SECONDS = 0.5     # editorial floor for a shot when more than one slot is planned
DEFAULT_MAX_SLOTS = 12
MAX_MAX_SLOTS = 24

_MIN_SLOT_CENTIS = int(round(MIN_SLOT_SECONDS / RESOLUTION_SECONDS))
_MAX_TOTAL_CENTIS = int(round(MAX_TOTAL_DURATION_SECONDS / RESOLUTION_SECONDS))
_QUANTUM_TOLERANCE = 1e-9

CAPABILITY_POLICY = {
    "policy_mode": "local_only",
    "allowed_capabilities": [],
    "external_generation": {"enabled": False},
    "approved_records": [],
}

# Explicit, testable per-profile structure strategy.  None of these values is
# derived from the idea text; they are fixed planner policy.
PROFILE_STRATEGY: dict[str, dict[str, Any]] = {
    "story_montage": {
        "deliverable_kind": "hero_cut",
        "roles": ("hook", "development", "payoff"),
        "default_shot_seconds": 4.0,
        "max_shot_seconds": 6.0,
        "recall_field": "environment.context",
        "ending_kind": "button",
    },
    "talking_head": {
        "deliverable_kind": "talking_head_cut",
        "roles": ("opening", "body", "closing"),
        "default_shot_seconds": 6.0,
        "max_shot_seconds": 8.0,
        "recall_field": "subject.category",
        "ending_kind": "cta",
    },
    "clip_factory": {
        "deliverable_kind": "batch_clip",
        "roles": ("lead", "body", "tail"),
        "default_shot_seconds": 3.0,
        "max_shot_seconds": 6.0,
        "recall_field": "subject.category",
        "ending_kind": "hard_cut",
    },
    "podcast_repurpose": {
        "deliverable_kind": "podcast_clip",
        "roles": ("hook", "segment", "outro"),
        "default_shot_seconds": 5.0,
        "max_shot_seconds": 8.0,
        "recall_field": "subject.category",
        "ending_kind": "outro",
    },
    "source_plus_support": {
        "deliverable_kind": "hero_cut",
        "roles": ("hook", "segment", "outro"),
        "default_shot_seconds": 4.0,
        "max_shot_seconds": 6.0,
        "recall_field": "environment.context",
        "ending_kind": "outro",
    },
    "localization": {
        "deliverable_kind": "localized_cut",
        "roles": ("opening", "body", "closing"),
        "default_shot_seconds": 5.0,
        "max_shot_seconds": 8.0,
        "recall_field": "subject.category",
        "ending_kind": "outro",
    },
    "screen_demo": {
        "deliverable_kind": "screen_demo_cut",
        "roles": ("hook", "demo", "payoff"),
        "default_shot_seconds": 4.0,
        "max_shot_seconds": 6.0,
        "recall_field": "environment.context",
        "ending_kind": "cta",
    },
    "explainer_animation": {
        "deliverable_kind": "explainer_cut",
        "roles": ("hook", "explain", "payoff"),
        "default_shot_seconds": 4.0,
        "max_shot_seconds": 6.0,
        "recall_field": "subject.category",
        "ending_kind": "cta",
    },
}


class IdeaPlannerError(ValueError):
    """Raised when a planner input or a planned brief violates a boundary."""


def _strategy(profile: str) -> dict[str, Any]:
    if profile not in PROFILE_STRATEGY:
        raise IdeaPlannerError(f"no planner strategy for production_profile {profile!r}")
    return PROFILE_STRATEGY[profile]


def _seconds_to_centis(value: float, name: str) -> int:
    centis = int(round(value / RESOLUTION_SECONDS))
    if centis < 1:
        raise IdeaPlannerError(f"{name} is below the {RESOLUTION_SECONDS:g}s resolution")
    return centis


def _finite_number(value: Any, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise IdeaPlannerError(f"{name} must be a finite number")
    value = float(value)
    if not math.isfinite(value):
        raise IdeaPlannerError(f"{name} must be finite")
    return value


def _clean_idea(idea: Any) -> str:
    if not isinstance(idea, str):
        raise IdeaPlannerError("idea must be a string")
    for char in idea:
        code = ord(char)
        if (code < 32 and char not in "\t\n\r") or code == 127:
            raise IdeaPlannerError("idea must not contain control characters")
        if 0xD800 <= code <= 0xDFFF:
            raise IdeaPlannerError("idea must not contain surrogate code points")
    clean = " ".join(idea.split())
    if not clean:
        raise IdeaPlannerError("idea must be non-empty")
    if len(clean) > MAX_IDEA_CHARS:
        raise IdeaPlannerError(f"idea must be at most {MAX_IDEA_CHARS} characters")
    return clean


def _shot_count(total_centis: int, strategy: dict[str, Any], max_slots: int, override_centis: int | None) -> int:
    if total_centis < 2 * _MIN_SLOT_CENTIS:
        return 1
    max_shot_centis = _seconds_to_centis(strategy["max_shot_seconds"], "max shot duration")
    if override_centis is not None:
        if override_centis > max_shot_centis:
            raise IdeaPlannerError(f"slot_duration_seconds must not exceed the profile max_shot_seconds ({strategy['max_shot_seconds']:g}s)")
        target_centis = override_centis
    else:
        target_centis = _seconds_to_centis(strategy["default_shot_seconds"], "default shot duration")
    count = max(2, math.ceil(total_centis / target_centis))
    if count > max_slots:
        # max_slots is a resource cap, never a license for over-ceiling shots.
        count = max_slots
        if total_centis > count * max_shot_centis:
            minimum = math.ceil(total_centis / max_shot_centis)
            raise IdeaPlannerError(
                f"total_duration_seconds={total_centis / 100.0:g} is not feasible with "
                f"max_slots={max_slots} and max_shot_seconds={strategy['max_shot_seconds']:g}; "
                f"minimum slot count required is {minimum}"
            )
    if total_centis // count < _MIN_SLOT_CENTIS:
        # An explicit per-shot override below the editorial floor is absorbed
        # by fewer, floor-sized slots instead of sub-floor shots.
        count = max(2, total_centis // _MIN_SLOT_CENTIS)
    return count


def _distribute_centis(total_centis: int, count: int) -> list[int]:
    base, remainder = divmod(total_centis, count)
    return [base] * (count - remainder) + [base + 1] * remainder


def _role_sequence(strategy: dict[str, Any], count: int) -> list[str]:
    roles = strategy["roles"]
    if count == 1:
        return [roles[0]]
    if count == 2:
        return [roles[0], roles[-1]]
    return [roles[0]] + [roles[1]] * (count - 2) + [roles[-1]]


def _derive_blueprint_id(clean_idea: str, profile: str, total_centis: int, max_slots: int, override_centis: int | None) -> str:
    payload = [clean_idea, profile, total_centis, max_slots, override_centis]
    return f"{BLUEPRINT_ID_PREFIX}{canonical_sha256(payload)[:16]}"


def build_brief(
    idea: Any,
    production_profile: str,
    total_duration_seconds: Any,
    *,
    blueprint_id: str | None = None,
    max_slots: int = DEFAULT_MAX_SLOTS,
    slot_duration_seconds: Any = None,
) -> dict[str, Any]:
    """Deterministically plan a multi-shot normalized idea brief.

    Parameters
    ----------
    idea : str
        One-line user idea.  Only used as visual query / search-only recall.
    production_profile : str
        One of ``PROFILES``; drives the fixed structure strategy.
    total_duration_seconds : int | float
        Total output duration; finite, > 0, at most 3600 s.
    blueprint_id : str | None
        Optional explicit brief id; otherwise derived deterministically.
    max_slots : int
        Slot cap within 2..24 (default 12) to bound downstream resource use.
        The call is feasible only when the total fits into at most
        ``max_slots`` shots of at most ``max_shot_seconds`` each; otherwise it
        fails closed with the minimum required slot count.
    slot_duration_seconds : int | float | None
        Optional explicit per-shot target (separate from the total), at most
        the profile ``max_shot_seconds``.  When absent the profile's
        ``default_shot_seconds`` is used.
    """
    clean_idea = _clean_idea(idea)
    strategy = _strategy(production_profile)
    total_value = _finite_number(total_duration_seconds, "total_duration_seconds")
    total_centis = _seconds_to_centis(total_value, "total_duration_seconds")
    if total_centis > _MAX_TOTAL_CENTIS:
        raise IdeaPlannerError(f"total_duration_seconds must be at most {MAX_TOTAL_DURATION_SECONDS:g}s")
    if not isinstance(max_slots, int) or isinstance(max_slots, bool) or not 2 <= max_slots <= MAX_MAX_SLOTS:
        raise IdeaPlannerError(f"max_slots must be an integer within 2..{MAX_MAX_SLOTS}")
    override_centis = None
    if slot_duration_seconds is not None:
        override_value = _finite_number(slot_duration_seconds, "slot_duration_seconds")
        override_centis = _seconds_to_centis(override_value, "slot_duration_seconds")
        if override_centis > total_centis:
            raise IdeaPlannerError("slot_duration_seconds must not exceed total_duration_seconds")
    if blueprint_id is None:
        blueprint_id = _derive_blueprint_id(clean_idea, production_profile, total_centis, max_slots, override_centis)
    elif not isinstance(blueprint_id, str) or not blueprint_id.strip():
        raise IdeaPlannerError("blueprint_id must be a non-empty string")

    count = _shot_count(total_centis, strategy, max_slots, override_centis)
    durations = [_centis / 100.0 for _centis in _distribute_centis(total_centis, count)]
    roles = _role_sequence(strategy, count)
    total_seconds = sum(durations)
    beats = [{"id": f"b{index + 1}", "order": index, "role": roles[index], "duration_seconds": durations[index]} for index in range(count)]
    slots = [
        {
            "id": f"s{index + 1}",
            "beat_id": f"b{index + 1}",
            "required": True,
            "target_duration_seconds": durations[index],
            "visual_query": clean_idea,
            "semantic_requirements": [
                {
                    "id": REQUIREMENT_ID,
                    "field": strategy["recall_field"],
                    "accepted_values": [clean_idea],
                    "required": False,
                    "match": "token",
                    "eligibility_layer": "search_only",
                }
            ],
            "editorial_role": f"{roles[index]} shot; idea search-only recall; no agent decomposition",
        }
        for index in range(count)
    ]
    brief = {
        "brief_version": BRIEF_VERSION,
        "blueprint_id": blueprint_id,
        "production_profile": production_profile,
        "delivery_promise": route("create", production_profile)["default_delivery_promise"],
        "deliverables": [{"id": "hero", "kind": strategy["deliverable_kind"], "duration_seconds": total_seconds}],
        "structure": {"beats": beats, "ending": {"kind": strategy["ending_kind"]}},
        "slots": slots,
        "support_layers": [],
        "capability_policy": copy.deepcopy(CAPABILITY_POLICY),
        "compiler": COMPILER,
    }
    return validate_planned_brief(
        brief,
        idea=clean_idea,
        production_profile=production_profile,
        total_duration_seconds=total_seconds,
        max_slots=max_slots,
        slot_duration_seconds=override_centis / 100.0 if override_centis is not None else None,
    )


def validate_planned_brief(
    brief: dict[str, Any],
    *,
    idea: str | None = None,
    production_profile: str | None = None,
    total_duration_seconds: Any = None,
    max_slots: int | None = None,
    slot_duration_seconds: Any = None,
) -> dict[str, Any]:
    """Validator-facing check of every planner invariant.

    All keyword cross-checks are optional; structural invariants (schema,
    capability policy, search-only discipline, exact duration sums, unique
    deterministic ids/roles/orders) are always enforced.  Raises
    ``IdeaPlannerError`` on any violation and returns the brief on success.
    """
    if not isinstance(brief, dict):
        raise IdeaPlannerError("brief must be an object")
    try:
        validate_schema(brief, IDEA_SCHEMA)
    except ContractSchemaError as exc:
        raise IdeaPlannerError(f"planned brief schema violation: {exc}") from exc
    if brief.get("compiler") != COMPILER:
        raise IdeaPlannerError("brief compiler must be idea-planner-v1")
    if brief.get("brief_version") != BRIEF_VERSION:
        raise IdeaPlannerError("brief_version must be mac-intent-brief-1")
    if brief.get("capability_policy") != CAPABILITY_POLICY:
        raise IdeaPlannerError("capability policy must be local_only with external generation disabled")
    profile = brief.get("production_profile")
    strategy = _strategy(profile)
    if production_profile is not None and profile != production_profile:
        raise IdeaPlannerError("brief production_profile does not match the requested profile")
    if brief.get("delivery_promise") != route("create", profile)["default_delivery_promise"]:
        raise IdeaPlannerError("delivery_promise does not match the profile route")

    beats = brief["structure"]["beats"]
    slots = brief["slots"]
    count = len(slots)
    if count != len(beats):
        raise IdeaPlannerError("brief must have exactly one beat per slot")
    if count < 1:
        raise IdeaPlannerError("brief must have at least one slot")
    if count > MAX_MAX_SLOTS:
        raise IdeaPlannerError(f"brief must have at most {MAX_MAX_SLOTS} slots")
    if [beat["id"] for beat in beats] != [f"b{index + 1}" for index in range(count)]:
        raise IdeaPlannerError("beat ids must be the deterministic sequence b1..bN")
    if [slot["id"] for slot in slots] != [f"s{index + 1}" for index in range(count)]:
        raise IdeaPlannerError("slot ids must be the deterministic sequence s1..sN")
    if [beat["order"] for beat in beats] != list(range(count)):
        raise IdeaPlannerError("beat orders must be the deterministic sequence 0..N-1")
    if [slot["beat_id"] for slot in slots] != [beat["id"] for beat in beats]:
        raise IdeaPlannerError("slot beat_id must reference its own beat in order")
    expected_roles = _role_sequence(strategy, count)
    if [beat["role"] for beat in beats] != expected_roles:
        raise IdeaPlannerError("beat roles do not match the profile role sequence")
    if brief["structure"]["ending"].get("kind") != strategy["ending_kind"]:
        raise IdeaPlannerError("structure ending kind does not match the profile strategy")

    slot_durations = [float(slot["target_duration_seconds"]) for slot in slots]
    beat_durations = [float(beat["duration_seconds"]) for beat in beats]
    total_seconds = sum(slot_durations)
    if sum(beat_durations) != total_seconds:
        raise IdeaPlannerError("beat durations must sum exactly to the slot total")
    deliverable = brief["deliverables"]
    expected_deliverable = {"id": "hero", "kind": strategy["deliverable_kind"], "duration_seconds": total_seconds}
    if len(deliverable) != 1 or deliverable[0] != expected_deliverable:
        raise IdeaPlannerError("deliverables must be a single hero deliverable whose duration equals the exact slot sum")
    if beat_durations != slot_durations:
        raise IdeaPlannerError("each beat duration must equal its slot target duration")
    max_shot_centis = _seconds_to_centis(strategy["max_shot_seconds"], "max shot duration")
    for duration in slot_durations:
        if not math.isfinite(duration) or duration <= 0:
            raise IdeaPlannerError("slot durations must be finite and positive")
        if abs(duration * 100.0 - round(duration * 100.0)) > _QUANTUM_TOLERANCE:
            raise IdeaPlannerError("slot durations must be integer multiples of 0.01s")
        if duration > max_shot_centis / 100.0 + _QUANTUM_TOLERANCE:
            raise IdeaPlannerError(f"every slot duration must respect the profile max_shot_seconds ceiling ({strategy['max_shot_seconds']:g}s)")
    total_centis = int(round(total_seconds * 100.0))
    if total_centis < 1:
        raise IdeaPlannerError("total duration must be positive")
    if total_centis > _MAX_TOTAL_CENTIS:
        raise IdeaPlannerError("total duration must be at most 3600s")

    if total_centis < 2 * _MIN_SLOT_CENTIS:
        if count != 1:
            raise IdeaPlannerError("very short totals must collapse to a single slot")
    else:
        if count < 2:
            raise IdeaPlannerError("totals at or above 1.0s must plan at least two slots")
        if any(duration < MIN_SLOT_SECONDS - _QUANTUM_TOLERANCE for duration in slot_durations):
            raise IdeaPlannerError("multi-slot briefs must not contain sub-floor shot durations")
        if max_slots is not None:
            if not isinstance(max_slots, int) or isinstance(max_slots, bool) or not 2 <= max_slots <= MAX_MAX_SLOTS:
                raise IdeaPlannerError("max_slots must be an integer within 2..24")
            expected_count = _shot_count(total_centis, strategy, max_slots, None if slot_duration_seconds is None else _seconds_to_centis(_finite_number(slot_duration_seconds, "slot_duration_seconds"), "slot_duration_seconds"))
            if count != expected_count:
                raise IdeaPlannerError("slot count does not match the deterministic shot-count policy")
        if slot_duration_seconds is not None:
            override_centis = _seconds_to_centis(_finite_number(slot_duration_seconds, "slot_duration_seconds"), "slot_duration_seconds")
            if override_centis > max_shot_centis:
                raise IdeaPlannerError(f"slot_duration_seconds must not exceed the profile max_shot_seconds ({strategy['max_shot_seconds']:g}s)")
            if override_centis > total_centis:
                raise IdeaPlannerError("slot_duration_seconds must not exceed total_duration_seconds")
            if override_centis >= _MIN_SLOT_CENTIS and max(slot_durations) > override_centis / 100.0 + RESOLUTION_SECONDS + _QUANTUM_TOLERANCE:
                raise IdeaPlannerError("per-shot override must bound every slot duration")

    if total_duration_seconds is not None:
        expected = _finite_number(total_duration_seconds, "total_duration_seconds")
        if abs(total_seconds - expected) > RESOLUTION_SECONDS / 2.0 + _QUANTUM_TOLERANCE:
            raise IdeaPlannerError("deliverable duration drifts from the requested total by more than half a centisecond")
        if int(round(total_seconds * 100.0)) != int(round(expected * 100.0)):
            raise IdeaPlannerError("deliverable duration does not quantize to the requested total")

    visual_queries = [slot["visual_query"] for slot in slots]
    if not visual_queries or any(not query.strip() for query in visual_queries) or len(set(visual_queries)) != 1:
        raise IdeaPlannerError("slots must share one non-empty visual_query")
    expected_idea = _clean_idea(visual_queries[0]) if idea is None else _clean_idea(idea)
    if visual_queries[0] != expected_idea:
        raise IdeaPlannerError("visual_query does not match the cleaned idea")
    for slot in slots:
        if slot["required"] is not True:
            raise IdeaPlannerError("planned slots must be required")
        requirements = slot["semantic_requirements"]
        if len(requirements) != 1:
            raise IdeaPlannerError("planned slots must carry exactly one semantic requirement")
        requirement = requirements[0]
        if requirement["id"] != REQUIREMENT_ID:
            raise IdeaPlannerError("planned requirement id must be idea-search-only")
        if requirement["required"] is not False:
            raise IdeaPlannerError("search-only requirements must have required=false")
        if requirement["eligibility_layer"] != "search_only":
            raise IdeaPlannerError("idea recall requirements must be search_only")
        if requirement["match"] != "token":
            raise IdeaPlannerError("idea recall requirements must use token matching")
        if requirement["field"] != strategy["recall_field"]:
            raise IdeaPlannerError("idea recall field does not match the profile strategy")
        if requirement["accepted_values"] != [expected_idea]:
            raise IdeaPlannerError("idea recall must accept the cleaned idea text only")
    return brief


def plan_idea(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`build_brief`."""
    return build_brief(*args, **kwargs)


__all__ = [
    "BRIEF_VERSION",
    "COMPILER",
    "BLUEPRINT_ID_PREFIX",
    "MAX_TOTAL_DURATION_SECONDS",
    "MAX_IDEA_CHARS",
    "RESOLUTION_SECONDS",
    "MIN_SLOT_SECONDS",
    "DEFAULT_MAX_SLOTS",
    "MAX_MAX_SLOTS",
    "CAPABILITY_POLICY",
    "PROFILE_STRATEGY",
    "IdeaPlannerError",
    "build_brief",
    "validate_planned_brief",
    "plan_idea",
]
