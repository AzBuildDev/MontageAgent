"""Strict hybrid compiler: user idea + local material scope + frame-reviewed reference grammar.

Pure compile API for the future production-run bridge.  It turns a normalized
idea brief, a reference mechanical analysis, its strict frame review, and the
local material inventory into one mode=hybrid editing blueprint plus its
coverage report.  Priority is enforced structurally:

* the brief (user_idea) owns structure, slots, and search-only recall
  requirements; they are copied verbatim into the blueprint and never
  rewritten;
* the inventory (material_scope) is the only source of coverage/candidates via
  the canonical index_binding and the shared coverage/candidate validators;
* the reference (reference) contributes only frame-reviewed rhythm/shot grammar
  through ``reference_extension``; its shots are never merged into slots and
  are never used as material facts (requirements in the ``reference.*`` fact
  namespace are rejected).

The compiler never generates candidate-review targets or any live Resolve
truth; those remain downstream production/bridge stages.  The compiled
blueprint is deterministic and the caller's input objects are never mutated.
"""
from __future__ import annotations

import copy
from typing import Any

try:
    from .editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
    # Reuse of the intent_compilers private helpers is intentionally thin:
    # _validate_brief/_common/_finalize are the canonical normalized-brief
    # validation and blueprint assembly/finalization shared by every compiler.
    # A future consolidation should promote them to public API so create,
    # discover, remake, and hybrid compilers share one path.
    from .intent_compilers import _common, _finalize, _validate_brief
    # The strict reference projections are the same ones compile_reference_strict
    # uses; phase17_contracts should eventually expose them publicly so every
    # consumer binds to one projection.
    from .phase17_contracts import (
        _strict_reference_projection,
        _strict_reviewed_shots_projection,
        validate_reference_frame_review,
        validate_reference_mechanical_analysis,
    )
except ImportError:  # pragma: no cover
    from editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
    from intent_compilers import _common, _finalize, _validate_brief
    from phase17_contracts import (
        _strict_reference_projection,
        _strict_reviewed_shots_projection,
        validate_reference_frame_review,
        validate_reference_mechanical_analysis,
    )

# A hybrid blueprint carries every intent source; the reference contributes
# grammar only, never recall facts.  The fixed order is part of the contract.
HYBRID_INTENT_SOURCES = ("reference", "user_idea", "material_scope")
VISUAL_GRAMMAR_VERSION = "hybrid-reference-frame-review-v1"
COMPILER_NAME = "strict-hybrid-compiler-v1"


def required_intent_sources() -> tuple[str, ...]:
    """Exact intent-source set a hybrid blueprint must carry."""
    return HYBRID_INTENT_SOURCES


def _validate_hybrid_intent_sources(intents: Any) -> None:
    """Fail closed on empty, single, duplicated, or reordered intent sources."""
    if not isinstance(intents, (list, tuple)) or list(intents) != list(HYBRID_INTENT_SOURCES):
        raise BlueprintError("hybrid requires exactly the intent sources reference, user_idea, material_scope")


def _reject_reference_grounded_requirements(brief: dict[str, Any]) -> None:
    """Reference facts must never become user-idea recall requirements.

    Inventory facts live outside the ``reference.*`` namespace, so a brief
    requirement on that namespace could only be an attempt to treat the
    reference as target-material truth instead of grammar.
    """
    for slot in brief["slots"]:
        for requirement in slot["semantic_requirements"]:
            if str(requirement["field"]).startswith("reference."):
                raise BlueprintError("reference facts must not become user-idea recall requirements")


def _strict_reference_extension(mechanical: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    """Project the validated strict reference into reference_extension.

    Thin wrapper over the phase17 projections already used by
    compile_reference_strict; shot order comes from the reviewed shots, so the
    visual grammar always matches the reviewed sequence.
    """
    reference_file, analysis_receipt, shots = _strict_reference_projection(mechanical)
    reviewed_shots = _strict_reviewed_shots_projection(mechanical, review)
    return {
        "reference_file": reference_file,
        "analysis_receipt": analysis_receipt,
        "shots": shots,
        "strict_review_receipt_sha256": review["reference_frame_review_sha256"],
        "reviewed_shots": reviewed_shots,
        "visual_grammar": {"version": VISUAL_GRAMMAR_VERSION, "shot_ids": [shot["id"] for shot in reviewed_shots]},
    }


def _provenance_receipts(brief: dict[str, Any], mechanical: dict[str, Any], review: dict[str, Any], inventory: dict[str, Any]) -> list[dict[str, str]]:
    """Content-addressed provenance for every hybrid input artifact."""
    return [
        {"id": "intent-brief", "kind": "normalized_intent", "sha256": canonical_sha256(brief)},
        {"id": "reference-mechanical-analysis", "kind": "reference_mechanical_analysis", "sha256": mechanical["reference_mechanical_analysis_sha256"]},
        {"id": "reference-frame-review", "kind": "reference_frame_review", "sha256": review["reference_frame_review_sha256"]},
        {"id": "material-inventory", "kind": "material_inventory", "sha256": inventory["material_inventory_sha256"]},
    ]


def compile_hybrid(
    brief: dict[str, Any],
    reference_mechanical_analysis: dict[str, Any] | None,
    reference_frame_review: dict[str, Any] | None,
    inventory: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile a normalized idea brief + strict reference review into a hybrid blueprint.

    Returns ``(blueprint, coverage_report)``.  Raises BlueprintError when the
    strict frame review is absent/forged, the profile does not allow hybrid,
    a receipt or SHA is inconsistent, or the brief carries an invalid
    search-only recall requirement.  Inputs are deep-copied and never mutated.
    """
    if not isinstance(brief, dict): raise BlueprintError("hybrid brief must be an object")
    if not isinstance(reference_mechanical_analysis, dict): raise BlueprintError("strict hybrid requires a reference mechanical analysis")
    if not isinstance(reference_frame_review, dict): raise BlueprintError("strict hybrid requires a frame-reviewed reference; mechanical-only input is rejected")
    if not isinstance(inventory, dict): raise BlueprintError("hybrid inventory must be an object")

    brief = copy.deepcopy(brief)
    mechanical = copy.deepcopy(reference_mechanical_analysis)
    review = copy.deepcopy(reference_frame_review)
    inventory = copy.deepcopy(inventory)

    _validate_brief(brief)
    profile = brief["production_profile"]
    route("hybrid", profile)
    _validate_hybrid_intent_sources(list(HYBRID_INTENT_SOURCES))
    _reject_reference_grounded_requirements(brief)
    validate_reference_mechanical_analysis(mechanical)
    validate_reference_frame_review(review, mechanical)

    blueprint = _common(
        brief["blueprint_id"],
        "hybrid",
        profile,
        brief.get("delivery_promise", route("hybrid", profile)["default_delivery_promise"]),
        list(HYBRID_INTENT_SOURCES),
        brief,
        inventory,
    )
    blueprint["reference_extension"] = _strict_reference_extension(mechanical, review)
    blueprint["provenance"]["compiler"] = COMPILER_NAME
    blueprint["provenance"]["receipts"] = _provenance_receipts(brief, mechanical, review, inventory)
    blueprint["decision_references"] = [
        "hybrid-slot-source=user_idea",
        "hybrid-recall-source=material_scope",
        "hybrid-reference-role=frame-reviewed-grammar-only",
    ]
    validate_blueprint(blueprint)
    return _finalize(blueprint, inventory)
