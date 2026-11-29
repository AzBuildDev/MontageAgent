"""Closed live Phase 18B1 review, caption, and audio workspace.

This module never connects to DaVinci Resolve.  It turns an exact verified
Phase 18A production-run state into ordered ``davinci-resolve-pro`` handoffs,
then accepts the App/Swift execution journal as evidence.  A verified B1
receipt is emitted only by replaying the existing Phase 18B1 validators over
the complete live readbacks.

The three operations intentionally remain separate because the underlying B1
contract does: ``review`` is a no-change transcript readback, ``caption`` is a
subtitle-generation probe that remains pending review, and ``audio`` is an
approved persistent audio-property application.
"""
from __future__ import annotations

import copy
import hashlib
from typing import Any

try:
    from .audio_caption_execution import (
        _binding,
        build_audio_caption_execution_receipt,
        build_audio_caption_execution_request,
        build_audio_evidence_manifest,
        validate_audio_approval_bundle,
        validate_audio_caption_execution_request,
        validate_audio_evidence_manifest,
        validate_audio_finishing_plan,
        validate_caption_plan,
    )
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .production_run import _phase18a_context, validate_production_run_manifest
except ImportError:  # pragma: no cover - direct module execution
    from audio_caption_execution import (
        _binding,
        build_audio_caption_execution_receipt,
        build_audio_caption_execution_request,
        build_audio_evidence_manifest,
        validate_audio_approval_bundle,
        validate_audio_caption_execution_request,
        validate_audio_evidence_manifest,
        validate_audio_finishing_plan,
        validate_caption_plan,
    )
    from editing_blueprint import BlueprintError, canonical_sha256
    from production_run import _phase18a_context, validate_production_run_manifest


HANDOFF_VERSION = "phase18b1.live_handoff.v1"
WORKSPACE_VERSION = "phase18b1.live_workspace.v1"
LIVE_SERVER = "davinci-resolve-pro"
OPERATIONS = {"review", "caption", "audio"}
MUTATIONS = {"subtitle_generation_probe", "safe_set_audio_properties"}
BUNDLE_KEYS = frozenset({
    "audio_evidence_manifest",
    "caption_plan",
    "finishing_plan",
    "approval_bundle",
    "request",
    "receipt",
})
_WRITE_POLICY = {
    "original_timeline_writes": False,
    "source_media_writes": False,
    "cloud": False,
    "external_tts": False,
    "external_music": False,
}


def _context(manifest: dict[str, Any]) -> dict[str, Any]:
    validate_production_run_manifest(manifest)
    if manifest["stages"]["phase18a"]["status"] != "verified":
        raise BlueprintError("Phase18B1 live work requires verified Phase18A")
    context = _phase18a_context(manifest)
    binding = _binding(context)
    if context["executed_receipt"].get("status") != "executed_verified":
        raise BlueprintError("Phase18B1 live work requires executed_verified Phase18A")
    if binding["duplicate_timeline"]["id"] == context["inventory"]["original_timeline"]["timeline_id"]:
        raise BlueprintError("Phase18B1 duplicate and original timeline identities collide")
    return context


def _review_steps(duplicate: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "sequence": 1,
            "tool": "timeline",
            "action": "set_current",
            "params": {"index": duplicate["index"]},
            "readback_required": False,
        },
        {
            "sequence": 2,
            "tool": "timeline",
            "action": "get_current",
            "params": {},
            "readback_required": True,
        },
        {
            "sequence": 3,
            "tool": "timeline",
            "action": "get_transcript",
            "params": {"with_timecodes": True},
            "readback_required": True,
        },
    ]


def _live_steps(steps: list[dict[str, Any]], duplicate_id: str) -> list[dict[str, Any]]:
    result = []
    for step in steps:
        result.append({
            "sequence": step["sequence"],
            "server": LIVE_SERVER,
            "tool": step["tool"],
            "action": step["action"],
            "params": copy.deepcopy(step["params"]),
            "readback_required": step["readback_required"],
            "target_timeline_id": duplicate_id,
            "mutation": step["action"] in MUTATIONS,
        })
    return result


def _request_for_operation(
    context: dict[str, Any],
    operation: str,
    evidence: dict[str, Any] | None,
    caption_plan: dict[str, Any] | None,
    finishing_plan: dict[str, Any] | None,
    approval_bundle: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if operation == "review":
        if any(value is not None for value in (caption_plan, finishing_plan, approval_bundle)):
            raise BlueprintError("Phase18B1 review cannot carry mutation plans or approval")
        if evidence is None:
            return None
        validate_audio_evidence_manifest(evidence, context)
        return build_audio_caption_execution_request(context, evidence, mode="review")
    if evidence is None:
        raise BlueprintError("Phase18B1 caption/audio work requires reviewed audio evidence")
    validate_audio_evidence_manifest(evidence, context)
    if operation == "caption":
        if caption_plan is None or finishing_plan is not None or approval_bundle is None:
            raise BlueprintError("Phase18B1 caption work requires exactly caption plan and approval")
        validate_caption_plan(caption_plan, context, evidence)
        validate_audio_approval_bundle(
            approval_bundle,
            context,
            subject_kind="caption_plan",
            subject_sha256=caption_plan["caption_plan_sha256"],
        )
        return build_audio_caption_execution_request(
            context,
            evidence,
            caption_plan=caption_plan,
            approval_bundle=approval_bundle,
            mode="generate",
            generate_subtitles=True,
        )
    if operation == "audio":
        if finishing_plan is None or caption_plan is not None or approval_bundle is None:
            raise BlueprintError("Phase18B1 audio work requires exactly finishing plan and approval")
        validate_audio_finishing_plan(finishing_plan, context, evidence)
        validate_audio_approval_bundle(
            approval_bundle,
            context,
            subject_kind="audio_finishing_plan",
            subject_sha256=finishing_plan["audio_finishing_plan_sha256"],
        )
        return build_audio_caption_execution_request(
            context,
            evidence,
            finishing_plan=finishing_plan,
            approval_bundle=approval_bundle,
            mode="apply",
        )
    raise BlueprintError("Phase18B1 live operation is unsupported")


def build_phase18b1_live_handoff(
    manifest: dict[str, Any],
    *,
    operation: str = "review",
    audio_evidence_manifest: dict[str, Any] | None = None,
    caption_plan: dict[str, Any] | None = None,
    finishing_plan: dict[str, Any] | None = None,
    approval_bundle: dict[str, Any] | None = None,
    sidecar_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one exact B1 live handoff without calling Resolve.

    A review may start without an evidence manifest; its exact transcript
    readback becomes the evidence artifact at completion.  Caption and audio
    operations must already carry validated evidence and the matching approved
    plan.
    """
    if operation not in OPERATIONS:
        raise BlueprintError("Phase18B1 live operation must be review, caption, or audio")
    context = _context(manifest)
    request = _request_for_operation(
        context,
        operation,
        audio_evidence_manifest,
        caption_plan,
        finishing_plan,
        approval_bundle,
    )
    if sidecar_receipt is not None and operation != "caption":
        raise BlueprintError("Phase18B1 sidecar receipt is only valid for caption generation")
    duplicate = _binding(context)["duplicate_timeline"]
    contract_steps = request["steps"] if request is not None else _review_steps(duplicate)
    handoff = {
        "artifact_version": HANDOFF_VERSION,
        "kind": f"phase18b1_{operation}",
        "run_id": manifest["run_id"],
        "operation": operation,
        "phase18a_binding": _binding(context),
        "audio_evidence_manifest": copy.deepcopy(audio_evidence_manifest),
        "caption_plan": copy.deepcopy(caption_plan),
        "finishing_plan": copy.deepcopy(finishing_plan),
        "approval_bundle": copy.deepcopy(approval_bundle),
        "sidecar_receipt": copy.deepcopy(sidecar_receipt),
        "request": copy.deepcopy(request),
        "request_steps": _live_steps(contract_steps, duplicate["id"]),
        "write_policy": {**_WRITE_POLICY, "only_write_timeline_id": duplicate["id"]},
        "requires_complete_live_readback": True,
        "live_executor": LIVE_SERVER,
    }
    handoff["phase18b1_live_handoff_sha256"] = canonical_sha256(handoff)
    return handoff


def build_phase18b1_review_handoff(
    manifest: dict[str, Any], *, audio_evidence_manifest: dict[str, Any] | None = None
) -> dict[str, Any]:
    return build_phase18b1_live_handoff(
        manifest, operation="review", audio_evidence_manifest=audio_evidence_manifest
    )


def build_phase18b1_caption_handoff(
    manifest: dict[str, Any],
    audio_evidence_manifest: dict[str, Any],
    caption_plan: dict[str, Any],
    approval_bundle: dict[str, Any],
    *,
    sidecar_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return build_phase18b1_live_handoff(
        manifest,
        operation="caption",
        audio_evidence_manifest=audio_evidence_manifest,
        caption_plan=caption_plan,
        approval_bundle=approval_bundle,
        sidecar_receipt=sidecar_receipt,
    )


def build_phase18b1_audio_handoff(
    manifest: dict[str, Any],
    audio_evidence_manifest: dict[str, Any],
    finishing_plan: dict[str, Any],
    approval_bundle: dict[str, Any],
) -> dict[str, Any]:
    return build_phase18b1_live_handoff(
        manifest,
        operation="audio",
        audio_evidence_manifest=audio_evidence_manifest,
        finishing_plan=finishing_plan,
        approval_bundle=approval_bundle,
    )


def validate_phase18b1_live_handoff(
    handoff: dict[str, Any], manifest: dict[str, Any]
) -> dict[str, Any]:
    context = _context(manifest)
    required = {
        "artifact_version", "kind", "run_id", "operation", "phase18a_binding",
        "audio_evidence_manifest", "caption_plan", "finishing_plan",
        "approval_bundle", "sidecar_receipt", "request", "request_steps",
        "write_policy", "requires_complete_live_readback", "live_executor",
        "phase18b1_live_handoff_sha256",
    }
    if (
        not isinstance(handoff, dict)
        or set(handoff) != required
        or handoff.get("artifact_version") != HANDOFF_VERSION
        or handoff.get("operation") not in OPERATIONS
        or handoff.get("kind") != f"phase18b1_{handoff.get('operation')}"
        or handoff.get("run_id") != manifest["run_id"]
    ):
        raise BlueprintError("Phase18B1 live handoff shape or identity is invalid")
    if handoff["phase18b1_live_handoff_sha256"] != canonical_sha256({
        key: value for key, value in handoff.items()
        if key != "phase18b1_live_handoff_sha256"
    }):
        raise BlueprintError("Phase18B1 live handoff hash mismatch")
    binding = _binding(context)
    if handoff["phase18a_binding"] != binding:
        raise BlueprintError("Phase18B1 live handoff Phase18A binding changed")
    request = _request_for_operation(
        context,
        handoff["operation"],
        handoff["audio_evidence_manifest"],
        handoff["caption_plan"],
        handoff["finishing_plan"],
        handoff["approval_bundle"],
    )
    if request != handoff["request"]:
        raise BlueprintError("Phase18B1 live handoff request is not canonical")
    if handoff["sidecar_receipt"] is not None and handoff["operation"] != "caption":
        raise BlueprintError("Phase18B1 live handoff sidecar is outside caption mode")
    duplicate = binding["duplicate_timeline"]
    contract_steps = request["steps"] if request is not None else _review_steps(duplicate)
    if handoff["request_steps"] != _live_steps(contract_steps, duplicate["id"]):
        raise BlueprintError("Phase18B1 live handoff recipe changed")
    expected_policy = {**_WRITE_POLICY, "only_write_timeline_id": duplicate["id"]}
    if (
        handoff["write_policy"] != expected_policy
        or handoff["requires_complete_live_readback"] is not True
        or handoff["live_executor"] != LIVE_SERVER
    ):
        raise BlueprintError("Phase18B1 live handoff write policy changed")
    for step in handoff["request_steps"]:
        if step["server"] != LIVE_SERVER or step["target_timeline_id"] != duplicate["id"]:
            raise BlueprintError("Phase18B1 step is not bound to the verified duplicate")
        if step["mutation"] != (step["action"] in MUTATIONS):
            raise BlueprintError("Phase18B1 mutation classification changed")
        if step["action"] == "set_current" and step["params"] != {"index": duplicate["index"]}:
            raise BlueprintError("Phase18B1 step selects a non-duplicate timeline")
        if step["action"] == "safe_set_audio_properties" and (
            step["params"].get("restore") is not False
            or step["params"].get("dry_run") is not False
        ):
            raise BlueprintError("Phase18B1 audio write is not persistent/readback-bound")
    return handoff


def _decode_execution_log(
    journal: Any, handoff: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str], str]:
    rows = journal
    if isinstance(journal, dict):
        allowed = {
            frozenset({"schema_version", "kind", "run_id", "entries"}),
            frozenset({"schema_version", "kind", "run_id", "handoff_sha256", "entries"}),
        }
        if (
            frozenset(journal) not in allowed
            or journal.get("schema_version") != 1
            or journal.get("kind") != handoff["kind"]
            or journal.get("run_id") != handoff["run_id"]
            or (
                "handoff_sha256" in journal
                and journal["handoff_sha256"] != handoff["phase18b1_live_handoff_sha256"]
            )
        ):
            raise BlueprintError("Phase18B1 Swift execution log identity is invalid")
        rows = journal["entries"]
    steps = handoff["request_steps"]
    if not isinstance(rows, list) or len(rows) != len(steps):
        raise BlueprintError("Phase18B1 execution log must cover every ordered step exactly once")
    decoded: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []
    tool_use_ids: list[str] = []
    seen_ids: set[str] = set()
    for row, expected in zip(rows, steps):
        shapes = (
            {"sequence", "server", "tool", "action", "result"},
            {"sequence", "server", "tool", "action", "tool_use_id", "result"},
        )
        if not isinstance(row, dict) or set(row) not in shapes:
            raise BlueprintError("Phase18B1 execution log row shape is invalid")
        if any(row[key] != expected[key] for key in ("sequence", "server", "tool", "action")):
            raise BlueprintError("Phase18B1 execution log order or tool identity changed")
        if "tool_use_id" in row:
            tool_use_id = row["tool_use_id"]
            if not isinstance(tool_use_id, str) or not tool_use_id or tool_use_id in seen_ids:
                raise BlueprintError("Phase18B1 tool_use_id is empty or duplicated")
            seen_ids.add(tool_use_id)
            tool_use_ids.append(tool_use_id)
        result = row["result"]
        if not isinstance(result, dict) or not (set(result) - {"_versioning"}):
            raise BlueprintError("Phase18B1 live readback must be a nonempty object")
        if "_versioning" in result and not isinstance(result["_versioning"], dict):
            raise BlueprintError("Phase18B1 _versioning evidence is invalid")
        business = {key: copy.deepcopy(value) for key, value in result.items() if key != "_versioning"}
        decoded.append(business)
        normalized.append({
            key: copy.deepcopy(value) for key, value in row.items()
        })
    return decoded, tool_use_ids, canonical_sha256(normalized)


def _current(result: dict[str, Any], duplicate: dict[str, Any]) -> tuple[int, int]:
    required = {"name", "id", "start_frame", "end_frame", "start_timecode"}
    if set(result) != required or result["id"] != duplicate["id"] or result["name"] != duplicate["name"]:
        raise BlueprintError("Phase18B1 current timeline is not the verified edit duplicate")
    start, end = result["start_frame"], result["end_frame"]
    if (
        isinstance(start, bool) or not isinstance(start, int)
        or isinstance(end, bool) or not isinstance(end, int) or end <= start
        or not isinstance(result["start_timecode"], str) or not result["start_timecode"]
    ):
        raise BlueprintError("Phase18B1 current timeline range/readback is invalid")
    return start, end


def _evidence_from_review_readback(
    context: dict[str, Any], current: dict[str, Any], transcript: dict[str, Any]
) -> dict[str, Any]:
    duplicate = _binding(context)["duplicate_timeline"]
    start, end = _current(current, duplicate)
    required = {"text", "cue_count", "has_subtitles", "cues"}
    if not isinstance(transcript, dict) or set(transcript) != required:
        raise BlueprintError("Phase18B1 transcript readback shape is invalid")
    cues = transcript["cues"]
    if (
        isinstance(transcript["cue_count"], bool)
        or not isinstance(transcript["cue_count"], int)
        or not isinstance(cues, list)
        or transcript["cue_count"] != len(cues)
        or transcript["has_subtitles"] != bool(cues)
    ):
        raise BlueprintError("Phase18B1 transcript readback coverage is invalid")
    raw_cues = []
    projected = []
    previous_end = start
    for index, cue in enumerate(cues, 1):
        if not isinstance(cue, dict) or set(cue) != {"text", "start", "end"}:
            raise BlueprintError("Phase18B1 transcript cue shape is invalid")
        text = cue["text"]
        cue_start, cue_end = cue["start"], cue["end"]
        if (
            not isinstance(text, str) or not text or text != text.strip()
            or isinstance(cue_start, bool) or not isinstance(cue_start, int)
            or isinstance(cue_end, bool) or not isinstance(cue_end, int)
            or cue_start < previous_end or cue_end <= cue_start
            or cue_start < start or cue_end > end
        ):
            raise BlueprintError("Phase18B1 transcript cue text/range is invalid")
        raw = {"text": text, "start": cue_start, "end": cue_end}
        raw_cues.append(raw)
        projected.append({
            "cue_id": f"resolve-cue-{index:06d}",
            "order": index,
            "start_frame": cue_start,
            "end_frame": cue_end,
            "text": text,
            "cue_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "evidence_sha256": canonical_sha256(raw),
        })
        previous_end = cue_end
    raw_text = " ".join(row["text"] for row in raw_cues)
    if transcript["text"] != raw_text:
        raise BlueprintError("Phase18B1 transcript aggregate text changed")
    raw = {"text": raw_text, "cues": raw_cues}
    review = {
        "artifact_version": "phase18b1.audio_review.v1",
        "kind": "resolve_transcript_readback",
        "raw_text": raw_text,
        "raw_cues": raw_cues,
        "raw_sha256": canonical_sha256(raw),
    }
    return build_audio_evidence_manifest(
        context,
        timeline_fps=context["inventory"]["timeline_fps"],
        timeline_start_frame=start,
        timeline_end_frame=end,
        origin="resolve_get_transcript_readback",
        evidence_sha256=review["raw_sha256"],
        cues=projected,
        language=None,
        language_evidence_sha256=None,
        review_evidence=review,
        heard_audio=False,
    )


def complete_phase18b1_live_workspace(
    manifest: dict[str, Any], handoff: dict[str, Any], execution_log: Any
) -> dict[str, Any]:
    """Validate a complete Swift journal and return the canonical B1 bundle."""
    validate_phase18b1_live_handoff(handoff, manifest)
    context = _context(manifest)
    responses, tool_use_ids, log_sha256 = _decode_execution_log(execution_log, handoff)
    evidence = handoff["audio_evidence_manifest"]
    request = handoff["request"]
    if handoff["operation"] == "review" and evidence is None:
        if len(responses) != 3 or responses[0] != {"success": True}:
            raise BlueprintError("Phase18B1 review did not select the verified duplicate")
        evidence = _evidence_from_review_readback(context, responses[1], responses[2])
        request = build_audio_caption_execution_request(context, evidence, mode="review")
        duplicate_id = _binding(context)["duplicate_timeline"]["id"]
        if handoff["request_steps"] != _live_steps(request["steps"], duplicate_id):
            raise BlueprintError("Phase18B1 review bootstrap/request recipe mismatch")
    if evidence is None or request is None:
        raise BlueprintError("Phase18B1 live completion has no reviewed audio evidence/request")
    caption = handoff["caption_plan"]
    finishing = handoff["finishing_plan"]
    approval = handoff["approval_bundle"]
    validate_audio_caption_execution_request(
        request, context, evidence, caption, finishing, approval
    )
    if handoff["operation"] == "review":
        status = "reviewed_no_change_verified"
        transcript_reviewed = True
        evidence_origin = "davinci_resolve_pro_live"
    elif handoff["operation"] == "caption":
        status = "generated_pending_review"
        transcript_reviewed = False
        # The existing B1 contract deliberately reserves a live origin for its
        # two final verified statuses.  The journal hash remains top-level live
        # evidence while caption generation stays pending review.
        evidence_origin = "local_contract_validation"
    else:
        status = "applied_verified"
        transcript_reviewed = False
        evidence_origin = "davinci_resolve_pro_live"
    receipt = build_audio_caption_execution_receipt(
        request,
        context,
        evidence,
        caption_plan=caption,
        finishing_plan=finishing,
        approval_bundle=approval,
        responses=responses,
        status=status,
        transcript_reviewed=transcript_reviewed,
        sidecar_receipt=handoff["sidecar_receipt"],
        evidence_origin=evidence_origin,
    )
    bundle = {
        "audio_evidence_manifest": copy.deepcopy(evidence),
        "caption_plan": copy.deepcopy(caption),
        "finishing_plan": copy.deepcopy(finishing),
        "approval_bundle": copy.deepcopy(approval),
        "request": copy.deepcopy(request),
        "receipt": receipt,
    }
    if set(bundle) != BUNDLE_KEYS:
        raise BlueprintError("Phase18B1 live bundle is incomplete")
    return {
        "artifact_version": WORKSPACE_VERSION,
        "status": status,
        "execution_origin": "davinci_resolve_pro_live_readback",
        "phase18b1_live_handoff_sha256": handoff["phase18b1_live_handoff_sha256"],
        "execution_log_sha256": log_sha256,
        "tool_use_ids": tool_use_ids,
        "bundle": bundle,
    }


# Stable naming for App/Bridge callers.
complete_phase18b1_live_execution = complete_phase18b1_live_workspace


__all__ = [
    "BUNDLE_KEYS",
    "HANDOFF_VERSION",
    "WORKSPACE_VERSION",
    "build_phase18b1_live_handoff",
    "build_phase18b1_review_handoff",
    "build_phase18b1_caption_handoff",
    "build_phase18b1_audio_handoff",
    "validate_phase18b1_live_handoff",
    "complete_phase18b1_live_workspace",
    "complete_phase18b1_live_execution",
]
