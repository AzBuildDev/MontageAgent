"""Adapt the existing frame-reviewed reference planner to OpenMontage artifacts.

Reference pixels stay evidence; only timing and visual grammar become the new
personal-footage plan. No reference media/music is inserted into the output.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts.reference_brief_planner import build_reference_brief
from scripts.openmontage_project import compile_personal_choices

REFERENCE_PARTS = ("overview", "brief_template", "scene_plan_template", "shot_queries")
REFERENCE_PAGE_SHOTS = 8


def reference_context_part(context: dict[str, Any], part: str = "overview", *, start: int | None = None) -> dict[str, Any]:
    """Return fixed reference data, paging shot rows without changing evidence."""
    if part not in REFERENCE_PARTS:
        raise ValueError("unknown reference_part")
    paged = part in ("scene_plan_template", "shot_queries")
    if start is not None and (not paged or type(start) is not int or start < 0):
        raise ValueError("reference_start requires a nonnegative integer and a shot part")
    result = {key: context[key] for key in (
        "reference_binding", "audio_status", "reference_music_copied", "limitations"
    )}
    if part == "overview":
        result["shot_count"] = len(context["scene_plan_template"]["scenes"])
        result["available_reference_parts"] = list(REFERENCE_PARTS)
        result["page_shots"] = REFERENCE_PAGE_SHOTS
        result["prepare_input"] = {
            "tool": "montage_prepare_openmontage_edit", "argument": "reference_choices_json",
            "fields": ["reference_binding", "database_sha256", "choices", "limitations"],
            "choice_fields": ["scene_id", "candidate_id", "source_in_seconds", "reason"],
            "instructions": "Use the exact reference_binding above and database SHA from retrieval. Submit one choice per scene in order. candidate_id is asset_fields.retrieval_candidate_id. The server preserves canonical brief/scene timing and reads complete asset evidence from the current database. Do not copy or rewrite templates, asset fields, semantics or approvals. limitations is a list of honest substitution gaps; [] is allowed. This tool prepares the base assembly only. Describe supported post-assembly App variants as separate optional steps, not effects already applied or permission to execute them.",
        }
    elif paged:
        rows = context[part]["scenes"] if part == "scene_plan_template" else context[part]
        offset = 0 if start is None else start
        if offset >= len(rows):
            raise ValueError("reference_start is outside the reference shots")
        selected = rows[offset:offset + REFERENCE_PAGE_SHOTS]
        result[part] = {**context[part], "scenes": selected} if part == "scene_plan_template" else selected
        next_start = offset + len(selected)
        result["reference_page"] = {"start": offset, "count": len(selected), "total": len(rows),
            "next_start": next_start if next_start < len(rows) else None}
    else:
        result[part] = context[part]
    return result


def compile_reference_choices(context: dict[str, Any], request: dict[str, Any],
                              candidates: dict[str, dict[str, Any]], *, database_sha256: str) -> dict[str, Any]:
    """Compile creative selections, not model-authored reference/evidence copies."""
    required = {"reference_binding", "database_sha256", "choices", "limitations"}
    if not isinstance(request, dict) or not required <= set(request) <= required | {"montage_finishing"}:
        raise ValueError("reference choices need reference_binding, database_sha256, choices and limitations")
    if request["reference_binding"] != context["reference_binding"]:
        raise ValueError("reference choices binding differs from the current reviewed reference")
    if request["database_sha256"] != database_sha256:
        raise ValueError("reference choices database differs from the current database")
    limitations = request["limitations"]
    if not isinstance(limitations, list) or any(not isinstance(note, str) or not note.strip() for note in limitations):
        raise ValueError("reference choices limitations must be a list of nonempty text")
    scenes = context["scene_plan_template"]["scenes"]
    assets, cuts = compile_personal_choices(scenes, request["choices"], candidates, asset_prefix="reference-")
    documents = {"brief": deepcopy(context["brief_template"]),
        "scene_plan": deepcopy(context["scene_plan_template"]),
        "asset_manifest": {"version": "1.0", "assets": assets},
        "edit_decisions": {"version": "1.0", "renderer_family": "documentary-montage",
            "render_runtime": "resolve", "cuts": cuts,
            "metadata": {"reference_substitution_limitations": list(limitations),
                "reference_audio_status": context["audio_status"], "reference_music_copied": False}}}
    if "montage_finishing" in request:
        documents["brief"]["metadata"]["montage_finishing"] = deepcopy(request["montage_finishing"])
    validate_reference_project(documents, context)
    return documents


def reference_project_context(
    mechanical: dict[str, Any], review: dict[str, Any], *,
    mechanical_path: str, review_path: str, mode: str = "remake",
    profile: str = "story_montage", duration: float | None = None,
    idea: str | None = None,
) -> dict[str, Any]:
    normalized = build_reference_brief(mechanical, review, profile, mode=mode,
        user_idea=idea, target_duration_seconds=duration)
    binding = {
        "mode": mode, "profile": profile,
        "mechanical_analysis_path": mechanical_path,
        "reference_frame_review_path": review_path,
        "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        "reference_frame_review_sha256": review["reference_frame_review_sha256"],
        "reference_source_sha256": mechanical["reference_file"]["bytes_sha256"],
        "target_duration_seconds": normalized["deliverables"][0]["duration_seconds"],
        "idea": idea,
    }
    scenes = []
    cursor = Decimal(0)
    for slot, shot, visual in zip(normalized["slots"], mechanical["detected_shots"], review["shots"]):
        end = cursor + Decimal(str(slot["target_duration_seconds"]))
        scenes.append({"id": slot["id"], "type": "broll", "description": slot["visual_query"],
            "start_seconds": float(cursor), "end_seconds": float(end),
            "framing": visual["composition"], "movement": visual["movement"],
            "shot_intent": visual["editorial_use"], "transition_in": "cut", "transition_out": "cut"})
        cursor = end
    binding["target_duration_seconds"] = float(cursor)
    brief = {"version": "1.0", "title": "个人素材参考风格复刻", "hook": scenes[0]["shot_intent"],
        "key_points": [row["shot_intent"] for row in scenes],
        "tone": "沿用参考片已观察到的画面节奏，以自己的素材替换内容",
        "style": "reference-derived composition, camera movement and proportional shot rhythm",
        "target_platform": "generic", "target_duration_seconds": float(cursor),
        "reference_material": [mechanical["reference_file"]["absolute_path"]],
        "metadata": {"mac_reference": binding}}
    if idea is not None:
        brief["core_message"] = idea
    return {"reference_binding": binding, "brief_template": brief,
        "scene_plan_template": {"version": "1.0", "scenes": scenes},
        "shot_queries": [{"scene_id": slot["id"], "reference_shot_id": shot["id"],
            "query": slot["visual_query"], "duration_seconds": slot["target_duration_seconds"],
            "lighting": visual["lighting"], "quality_control": visual["quality_control"]}
            for slot, shot, visual in zip(normalized["slots"], mechanical["detected_shots"], review["shots"])],
        "audio_status": review["audio_status"], "reference_music_copied": False,
        "limitations": ["Only observed visual grammar and shot rhythm are transferred; reference content is not required to exist in personal footage.",
            "The base assembly preserves reference shot rhythm with hard cuts and normal-speed footage. This preparation does not infer or apply reference transitions, speed curves, grades or layouts.",
            "Separate post-assembly App variants support bounded native speed curves, cross-dissolves with sufficient source handles, limited SDR reference colour, and measured static insets or uniform 16:9 framing. Each needs its own preparation, execution confirmation and fresh picture checks; these effects are not automatically reconstructed from the reference, and arbitrary combinations are not supported.",
            "Arbitrary transitions, animated multilayer composition, texture and HDR reference matching remain unsupported.",
            "This preparation does not copy reference music or establish rights. The App offers reference audio, recommended/library music and user-provided local music separately. Optional reference accompaniment separation needs its own environment and authorization; import and listening checks remain separate. Audio status stays as recorded above. Subtitles/endtag are optional."]}


def validate_reference_project(documents: dict[str, Any], context: dict[str, Any]) -> None:
    """Reject a reference label on an unrelated documentary edit."""
    binding = documents["brief"].get("metadata", {}).get("mac_reference")
    if binding != context["reference_binding"]:
        raise ValueError("OpenMontage reference binding differs from the current reviewed reference")
    expected = context["scene_plan_template"]["scenes"]
    scenes = documents["scene_plan"]["scenes"]
    if scenes != expected:
        raise ValueError("reference scene order, timing or visual grammar was changed")
    if documents["brief"]["target_duration_seconds"] != context["brief_template"]["target_duration_seconds"]:
        raise ValueError("reference duration differs from its scaled shot rhythm")
    reference_material = context["brief_template"]["reference_material"]
    if documents["brief"].get("reference_material") != reference_material:
        raise ValueError("reference evidence source differs from its reviewed source")
    reference_path = Path(reference_material[0]).resolve()
    assets = {asset["id"]: asset for asset in documents["asset_manifest"]["assets"]}
    cuts = documents["edit_decisions"].get("cuts", [])
    if len(cuts) != len(expected):
        raise ValueError("reference edit must preserve one replacement shot per reference scene")
    for cut, scene in zip(cuts, expected):
        asset = assets.get(cut["source"])
        if not asset or asset["scene_id"] != scene["id"]:
            raise ValueError("reference replacement cuts are not in reference scene order")
        duration = Decimal(str(cut["out_seconds"])) - Decimal(str(cut["in_seconds"]))
        target = Decimal(str(scene["end_seconds"])) - Decimal(str(scene["start_seconds"]))
        if abs(duration - target) > Decimal("0.000001"):
            raise ValueError("reference replacement duration does not preserve shot rhythm")
        if Path(asset["path"]).resolve() == reference_path:
            raise ValueError("reference footage must not be copied into a personal-footage remake")
