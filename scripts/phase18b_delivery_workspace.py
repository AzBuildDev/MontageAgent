"""Closed live-delivery workspace for Phase 18B2.

The workspace compiles an approved run-local delivery profile into one exact
handoff, then accepts only the complete ordered Resolve/QC readback journal.
It never renders itself and never hashes rendered media.
"""
from __future__ import annotations

import copy
import math
import os
import re
from pathlib import Path
from typing import Any

try:
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .style_hdr_qc_delivery import (
        build_delivery_execution_receipt,
        build_delivery_execution_request,
        build_delivery_profile,
        build_delivery_profile_approval,
        validate_delivery_execution_receipt,
        validate_delivery_execution_request,
        validate_delivery_profile,
        validate_grade_execution_receipt,
        validate_hdr_grade_plan,
        validate_style_card,
        validate_visual_qc_receipt,
    )
except ImportError:  # pragma: no cover
    from editing_blueprint import BlueprintError, canonical_sha256
    from style_hdr_qc_delivery import (
        build_delivery_execution_receipt,
        build_delivery_execution_request,
        build_delivery_profile,
        build_delivery_profile_approval,
        validate_delivery_execution_receipt,
        validate_delivery_execution_request,
        validate_delivery_profile,
        validate_grade_execution_receipt,
        validate_hdr_grade_plan,
        validate_style_card,
        validate_visual_qc_receipt,
    )


HANDOFF_VERSION = "phase18b2.delivery_live_handoff.v1"
WORKSPACE_VERSION = "phase18b2.delivery_live_workspace.v1"
HANDOFF_KIND = "phase18b_delivery"
B2_KEYS = frozenset({"style_card", "grade_plan", "grade_request", "grade_execution", "qc"})
BUNDLE_KEYS = frozenset(B2_KEYS | {"profile", "request", "receipt"})

_RENDER_POLICY = {
    "run_local": True,
    "overwrite": False,
    "upload": False,
    "renders_per_variant": 1,
    "large_file_hash": False,
}

# Resolve codec identifiers and ffprobe do not use the same vocabulary.  A
# delivery may be verified only when its measured stream codec maps back to the
# approved Resolve codec.  Profiles are intentionally checked only where the
# ffprobe name alone is ambiguous.
_CODEC_PROBES: dict[str, tuple[str, frozenset[str] | None]] = {
    "prores422proxy": ("prores", frozenset({"proxy", "apple prores 422 proxy"})),
    "prores422lt": ("prores", frozenset({"lt", "apple prores 422 lt"})),
    "prores422": ("prores", frozenset({"standard", "apple prores 422"})),
    "prores422hq": ("prores", frozenset({"hq", "apple prores 422 hq"})),
    "prores4444": ("prores", frozenset({"4444", "apple prores 4444"})),
    "prores4444xq": ("prores", frozenset({"xq", "apple prores 4444 xq"})),
    "h264": ("h264", None),
    "h265": ("hevc", None),
    "hevc": ("hevc", None),
    "dnxhrlb": ("dnxhd", frozenset({"dnxhr lb"})),
    "dnxhrsq": ("dnxhd", frozenset({"dnxhr sq"})),
    "dnxhrhq": ("dnxhd", frozenset({"dnxhr hq"})),
    "dnxhrhqx": ("dnxhd", frozenset({"dnxhr hqx"})),
    "dnxhr444": ("dnxhd", frozenset({"dnxhr 444"})),
}


def _b2(b2: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(b2, dict) or set(b2) != B2_KEYS:
        raise BlueprintError("delivery workspace requires the exact verified Phase 18B2 bundle")
    style = b2["style_card"]
    plan = b2["grade_plan"]
    request = b2["grade_request"]
    execution = b2["grade_execution"]
    qc = b2["qc"]
    validate_style_card(style, context)
    validate_hdr_grade_plan(plan, context, style)
    validate_grade_execution_receipt(execution, context, request, plan, style)
    validate_visual_qc_receipt(qc, context, plan, style, execution, request)
    if execution["status"] != "executed_verified" or execution["evidence_origin"] != "davinci_resolve_pro_live":
        raise BlueprintError("live delivery requires verified live grade execution")
    if qc["status"] != "verified":
        raise BlueprintError("live delivery requires verified visual QC")
    return copy.deepcopy(b2)


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return child != parent
    except ValueError:
        return False


def _canonical_directory(value: str | Path, label: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise BlueprintError(f"{label} must be an existing absolute regular directory")
    return path.resolve()


def _validate_source_separation(output: Path, source_media_roots: list[str] | None) -> None:
    for raw in source_media_roots or []:
        source = Path(raw)
        if not source.is_absolute():
            raise BlueprintError("source media roots must be absolute")
        source = source.resolve(strict=False)
        if output == source or _inside(output, source) or _inside(source, output):
            raise BlueprintError("delivery output must not overlap source media")


def _variant_ids(profile: dict[str, Any]) -> list[str]:
    identifiers = [row.get("variant_id") for row in profile["variants"]]
    if (
        any(not isinstance(value, str) or not value for value in identifiers)
        or len(identifiers) != len(set(identifiers))
    ):
        raise BlueprintError("delivery variant_id values must be unique non-empty strings")
    return identifiers


def _workspace_paths(
    profile: dict[str, Any],
    run_root: str | Path,
    *,
    require_outputs: bool | None,
) -> tuple[Path, list[Path]]:
    run = _canonical_directory(run_root, "run_root")
    output = _canonical_directory(profile["output_root"], "delivery output root")
    if not _inside(output, run):
        raise BlueprintError("delivery output root must be run-local")
    _variant_ids(profile)
    paths: list[Path] = []
    for variant in profile["variants"]:
        path = output / variant["filename"]
        if path.parent != output or path.is_symlink():
            raise BlueprintError("delivery output path is unsafe")
        if require_outputs is True and not path.is_file():
            raise BlueprintError("verified delivery output is missing")
        if require_outputs is False and os.path.lexists(path):
            raise BlueprintError("delivery workspace refuses to overwrite an existing output")
        paths.append(path)
    if len(paths) != len(set(paths)):
        raise BlueprintError("delivery outputs must be unique")
    return output, paths


def _audio_target_is_executable(target: dict[str, Any] | None) -> bool:
    if target is None:
        return False
    measured = set(target) & {"integrated", "truePeakMax", "lraMax"}
    return bool(measured) and ("integratedTol" not in target or "integrated" in target)


def _codec_probe(codec: str) -> tuple[str, frozenset[str] | None]:
    key = re.sub(r"[^a-z0-9]", "", codec.casefold())
    expected = _CODEC_PROBES.get(key)
    if expected is None:
        raise BlueprintError(f"delivery codec has no closed ffprobe mapping: {codec}")
    return expected


def _approved_profile(
    context: dict[str, Any],
    *,
    output_root: Path,
    profile_id: str,
    container: str,
    codec: str,
    resolution: dict[str, int],
    fps: dict[str, int],
    color_space: str,
    hdr_metadata: dict[str, Any],
    decision_log: list[dict[str, Any]],
    audio_evidence_manifest: dict[str, Any] | None,
    caption_plan: dict[str, Any] | None,
    audio_qc_target: dict[str, Any] | None,
    variants: list[dict[str, Any]] | None,
    source_media_roots: list[str] | None,
) -> dict[str, Any]:
    pending = build_delivery_profile(
        context,
        profile_id=profile_id,
        output_root=str(output_root),
        container=container,
        codec=codec,
        resolution=resolution,
        fps=fps,
        color_space=color_space,
        hdr_metadata=hdr_metadata,
        audio_evidence_manifest=audio_evidence_manifest,
        caption_plan=caption_plan,
        audio_qc_target=audio_qc_target,
        variants=variants,
        source_media_roots=source_media_roots,
    )
    _variant_ids(pending)
    _codec_probe(codec)
    if audio_evidence_manifest is not None and not _audio_target_is_executable(audio_qc_target):
        raise BlueprintError("audio delivery requires an executable loudness/peak target")
    subject_payload = {
        key: value for key, value in pending.items()
        if key not in {"approval_bundle", "status", "delivery_profile_sha256"}
    }
    approval = build_delivery_profile_approval(
        context, canonical_sha256(subject_payload), decision_log=decision_log
    )
    return build_delivery_profile(
        context,
        profile_id=profile_id,
        output_root=str(output_root),
        container=container,
        codec=codec,
        resolution=resolution,
        fps=fps,
        color_space=color_space,
        hdr_metadata=hdr_metadata,
        approval_bundle=approval,
        audio_evidence_manifest=audio_evidence_manifest,
        caption_plan=caption_plan,
        audio_qc_target=audio_qc_target,
        variants=variants,
        source_media_roots=source_media_roots,
    )


def prepare_delivery_live_profile(
    context: dict[str, Any],
    *,
    output_root: str,
    profile_id: str = "master-pq",
    container: str = "mov",
    codec: str = "ProRes422HQ",
    resolution: dict[str, int] | None = None,
    fps: dict[str, int] | None = None,
    color_space: str = "Rec.2020 PQ",
    hdr_metadata: dict[str, Any] | None = None,
    audio_evidence_manifest: dict[str, Any] | None = None,
    caption_plan: dict[str, Any] | None = None,
    audio_qc_target: dict[str, Any] | None = None,
    variants: list[dict[str, Any]] | None = None,
    source_media_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Prepare the immutable approval subject before the human decision exists."""
    canonical_output = _canonical_directory(output_root, "delivery output root")
    pending = build_delivery_profile(
        context, profile_id=profile_id, output_root=str(canonical_output), container=container,
        codec=codec, resolution=resolution or {"width": 3840, "height": 2160},
        fps=fps or {"numerator": 24, "denominator": 1}, color_space=color_space,
        hdr_metadata=hdr_metadata or {"transfer": "PQ", "mastering": "local"},
        audio_evidence_manifest=audio_evidence_manifest, caption_plan=caption_plan,
        audio_qc_target=audio_qc_target, variants=variants,
        source_media_roots=source_media_roots,
    )
    _variant_ids(pending)
    _codec_probe(codec)
    if audio_evidence_manifest is not None and not _audio_target_is_executable(audio_qc_target):
        raise BlueprintError("audio delivery requires an executable loudness/peak target")
    payload = {key: value for key, value in pending.items() if key not in {"approval_bundle", "status", "delivery_profile_sha256"}}
    return {"profile": pending, "subject_sha256": canonical_sha256(payload)}


def build_delivery_live_handoff(
    context: dict[str, Any],
    b2: dict[str, Any],
    *,
    run_id: str,
    run_root: str,
    decision_log: list[dict[str, Any]],
    profile_id: str = "master-pq",
    output_root: str | None = None,
    container: str = "mov",
    codec: str = "ProRes422HQ",
    resolution: dict[str, int] | None = None,
    fps: dict[str, int] | None = None,
    color_space: str = "Rec.2020 PQ",
    hdr_metadata: dict[str, Any] | None = None,
    audio_evidence_manifest: dict[str, Any] | None = None,
    caption_plan: dict[str, Any] | None = None,
    audio_qc_target: dict[str, Any] | None = None,
    variants: list[dict[str, Any]] | None = None,
    source_media_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Issue an approved execute request and exact MCP handoff.

    ``output_root`` must be below ``run_root``.  When omitted, a fresh
    ``run_root/delivery/<profile_id>`` directory is created.
    """
    if not isinstance(run_id, str) or not run_id:
        raise BlueprintError("delivery live handoff requires a run_id")
    verified_b2 = _b2(b2, context)
    run = _canonical_directory(run_root, "run_root")
    output = Path(output_root) if output_root is not None else run / "delivery" / profile_id
    if not output.is_absolute() or output.is_symlink():
        raise BlueprintError("delivery output root must be an absolute regular directory")
    resolved_output = output.resolve(strict=False)
    if not _inside(resolved_output, run):
        raise BlueprintError("delivery output root must be run-local")
    output = resolved_output
    _validate_source_separation(output, source_media_roots)
    if output_root is None:
        output.mkdir(parents=True, exist_ok=False)
    elif not output.is_dir():
        raise BlueprintError("delivery output root must already exist")
    profile = _approved_profile(
        context,
        output_root=output,
        profile_id=profile_id,
        container=container,
        codec=codec,
        resolution=resolution or {"width": 3840, "height": 2160},
        fps=fps or {"numerator": 24, "denominator": 1},
        color_space=color_space,
        hdr_metadata=hdr_metadata or {"transfer": "PQ", "mastering": "local"},
        decision_log=decision_log,
        audio_evidence_manifest=audio_evidence_manifest,
        caption_plan=caption_plan,
        audio_qc_target=audio_qc_target,
        variants=variants,
        source_media_roots=source_media_roots,
    )
    _, expected_paths = _workspace_paths(profile, run, require_outputs=False)
    request = build_delivery_execution_request(
        context, profile, verified_b2["grade_plan"], verified_b2["qc"],
        verified_b2["style_card"], verified_b2["grade_execution"],
        verified_b2["grade_request"], mode="execute",
    )
    expected_outputs = [
        step["params"]["output_path"]
        for step in request["steps"]
        if step["action"] == "safe_execute_delivery"
    ]
    if len(expected_outputs) != len(profile["variants"]) or len(expected_outputs) != len(set(expected_outputs)):
        raise BlueprintError("delivery request must render exactly once per unique variant")
    if expected_outputs != [str(path) for path in expected_paths]:
        raise BlueprintError("delivery request output paths do not match the approved variants")
    recipe = []
    for step in request["steps"]:
        server = "davinci-resolve-pro" if step["tool"] == "render" else "davinci-resolve-advanced"
        recipe.append({
            "sequence": step["sequence"],
            "server": server,
            "tool": step["tool"],
            "action": step["action"],
            "params": copy.deepcopy(step["params"]),
        })
    handoff = {
        "artifact_version": HANDOFF_VERSION,
        "kind": HANDOFF_KIND,
        "run_id": run_id,
        "run_root": str(run),
        "phase18a_binding": copy.deepcopy(request["phase18a_binding"]),
        "b2_artifact_sha256": canonical_sha256(verified_b2),
        "profile": profile,
        "request": request,
        "expected_outputs": expected_outputs,
        "request_steps": recipe,
        "render_policy": copy.deepcopy(_RENDER_POLICY),
    }
    handoff["delivery_live_handoff_sha256"] = canonical_sha256(handoff)
    return handoff


def _validate_variant_recipe(profile: dict[str, Any], request: dict[str, Any]) -> list[str]:
    steps = request["steps"]
    if not steps or steps[0] != {
        "sequence": 1,
        "tool": "render",
        "action": "export_render_boundary_report",
        "params": {"include_matrix": True, "include_quick_export": True},
    }:
        raise BlueprintError("delivery request must start with one exact boundary report")
    cursor = 1
    outputs: list[str] = []
    for variant in profile["variants"]:
        output_path = str(Path(profile["output_root"]) / variant["filename"])
        expected_actions = ["validate_render_settings", "safe_execute_delivery", "deliverable_qc"]
        if profile["audio_evidence_manifest"] is not None:
            expected_actions.append("loudness_qc")
        group = steps[cursor:cursor + len(expected_actions)]
        if [step["action"] for step in group] != expected_actions:
            raise BlueprintError("delivery variant steps are missing, duplicated, or reordered")
        validate_step, render_step, qc_step = group[:3]
        settings = validate_step["params"].get("settings")
        if (
            validate_step["tool"] != "render"
            or render_step["tool"] != "render"
            or qc_step["tool"] != "deliverable"
            or not isinstance(settings, dict)
            or settings.get("TargetDir") != profile["output_root"]
            or settings.get("CustomName") != variant["filename"]
            or settings.get("ExportVideo") is not True
            or render_step["params"].get("output_path") != output_path
            or render_step["params"].get("settings") != settings
            or render_step["params"].get("allow_render") is not True
            or qc_step["params"].get("file") != output_path
            or qc_step["params"].get("filename") != variant["filename"]
        ):
            raise BlueprintError("delivery variant step parameters are not exact")
        if profile["audio_evidence_manifest"] is not None:
            loudness = group[3]
            if (
                loudness["tool"] != "deliverable"
                or loudness["params"].get("file") != output_path
                or loudness["params"].get("target") != profile["audio_qc_target"]
            ):
                raise BlueprintError("delivery loudness step is not bound to its variant")
        outputs.append(output_path)
        cursor += len(expected_actions)
    if cursor != len(steps):
        raise BlueprintError("delivery request contains extra variant steps")
    if [step["sequence"] for step in steps] != list(range(1, len(steps) + 1)):
        raise BlueprintError("delivery request sequence is not contiguous")
    return outputs


def _validate_delivery_live_handoff(
    handoff: dict[str, Any],
    context: dict[str, Any],
    b2: dict[str, Any],
    *,
    require_outputs: bool | None,
) -> dict[str, Any]:
    verified_b2 = _b2(b2, context)
    required = {
        "artifact_version", "kind", "run_id", "run_root", "phase18a_binding", "b2_artifact_sha256", "profile",
        "request", "expected_outputs", "request_steps", "render_policy",
        "delivery_live_handoff_sha256",
    }
    if (
        not isinstance(handoff, dict)
        or set(handoff) != required
        or handoff["artifact_version"] != HANDOFF_VERSION
        or handoff["kind"] != HANDOFF_KIND
        or not isinstance(handoff["run_id"], str)
        or not handoff["run_id"]
    ):
        raise BlueprintError("delivery live handoff shape is invalid")
    if handoff["delivery_live_handoff_sha256"] != canonical_sha256({key: value for key, value in handoff.items() if key != "delivery_live_handoff_sha256"}):
        raise BlueprintError("delivery live handoff hash mismatch")
    if handoff["b2_artifact_sha256"] != canonical_sha256(verified_b2):
        raise BlueprintError("delivery live handoff B2 binding mismatch")
    profile, request = handoff["profile"], handoff["request"]
    validate_delivery_profile(profile, context)
    validate_delivery_execution_request(
        request, context, profile, verified_b2["grade_plan"], verified_b2["qc"],
        verified_b2["style_card"], verified_b2["grade_execution"], verified_b2["grade_request"],
    )
    if profile["status"] != "approved" or request["mode"] != "execute":
        raise BlueprintError("delivery live handoff is not approved execute mode")
    if handoff["phase18a_binding"] != request["phase18a_binding"]:
        raise BlueprintError("delivery live handoff Phase 18A binding mismatch")
    _codec_probe(profile["codec"])
    if profile["audio_evidence_manifest"] is not None and not _audio_target_is_executable(profile["audio_qc_target"]):
        raise BlueprintError("audio delivery requires an executable loudness/peak target")
    _, expected_paths = _workspace_paths(
        profile, handoff["run_root"], require_outputs=require_outputs
    )
    expected_recipe = [{
        "sequence": step["sequence"],
        "server": "davinci-resolve-pro" if step["tool"] == "render" else "davinci-resolve-advanced",
        "tool": step["tool"], "action": step["action"], "params": step["params"],
    } for step in request["steps"]]
    outputs = _validate_variant_recipe(profile, request)
    if handoff["request_steps"] != expected_recipe or handoff["expected_outputs"] != outputs:
        raise BlueprintError("delivery live handoff recipe is not exact")
    if len(outputs) != len(profile["variants"]) or len(outputs) != len(set(outputs)):
        raise BlueprintError("delivery live handoff render coverage is invalid")
    if outputs != [str(path) for path in expected_paths]:
        raise BlueprintError("delivery live handoff outputs changed")
    if handoff["render_policy"] != _RENDER_POLICY:
        raise BlueprintError("delivery live handoff policy changed")
    return handoff


def validate_delivery_live_handoff(
    handoff: dict[str, Any], context: dict[str, Any], b2: dict[str, Any]
) -> dict[str, Any]:
    """Validate a not-yet-executed handoff; every output must still be absent."""
    return _validate_delivery_live_handoff(
        handoff, context, b2, require_outputs=False
    )


def _result(row: Any, expected: dict[str, Any]) -> dict[str, Any]:
    value = row
    if isinstance(row, dict) and set(row) == {"sequence", "server", "tool", "action", "result"}:
        if any(row[key] != expected[key] for key in ("sequence", "server", "tool", "action")):
            raise BlueprintError("delivery readback identity/order mismatch")
        value = row["result"]
    if not isinstance(value, dict) or not (set(value) - {"_versioning"}):
        raise BlueprintError("delivery readback must be an object")
    if "_versioning" in value and not isinstance(value["_versioning"], dict):
        raise BlueprintError("delivery _versioning evidence is invalid")
    return {key: copy.deepcopy(item) for key, item in value.items() if key != "_versioning"}


def _verify_qc_fields(response: dict[str, Any], step: dict[str, Any]) -> None:
    if set(response) != {"file", "probe", "pass", "fieldCount", "failedCount", "fields", "failed", "gate", "note"}:
        raise BlueprintError("deliverable QC response shape is not closed")
    expected = step["params"]["spec"]
    expected_fields = {"filename"}
    expected_fields.update(f"video.{key}" for key in expected.get("video", {}))
    rows = response.get("fields")
    if not isinstance(rows, list) or {row.get("field") for row in rows} != expected_fields:
        raise BlueprintError("deliverable QC did not measure every requested field exactly once")
    for row in rows:
        if row.get("pass") is not True or row.get("expected") is None or row.get("actual") is None:
            raise BlueprintError("deliverable QC contains an unverified field")
        field = row["field"]
        if field == "filename":
            if row["expected"] != expected["filenameRegex"] or row["actual"] != step["params"]["filename"] or re.fullmatch(expected["filenameRegex"], str(row["actual"])) is None:
                raise BlueprintError("deliverable filename QC readback mismatch")
            continue
        key = field.removeprefix("video.")
        wanted = expected["video"][key]
        if row["expected"] != wanted:
            raise BlueprintError("deliverable QC expected value changed")
        actual = row["actual"]
        if key == "fps":
            if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(float(actual)) or abs(float(actual) - float(wanted)) > 0.01:
                raise BlueprintError("deliverable frame-rate QC mismatch")
        elif key in {"width", "height"}:
            if isinstance(actual, bool) or not isinstance(actual, (int, float)) or float(actual) != float(wanted):
                raise BlueprintError("deliverable raster QC mismatch")
        elif str(actual).casefold() != str(wanted).casefold():
            raise BlueprintError("deliverable color-tag QC mismatch")


def _verify_loudness(response: dict[str, Any], step: dict[str, Any]) -> None:
    if set(response) != {"file", "measured", "pass", "checks", "failed", "gate"}:
        raise BlueprintError("loudness QC response shape is not closed")
    measured = response.get("measured")
    target = step["params"]["target"]
    if not isinstance(measured, dict):
        raise BlueprintError("loudness measurement is missing")
    expected_fields = set()
    if "integrated" in target:
        expected_fields.add("integratedLufs")
        actual = measured.get("integratedLufs")
        tolerance = target.get("integratedTol", 1.0)
        if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(float(actual)) or abs(float(actual) - float(target["integrated"])) > float(tolerance):
            raise BlueprintError("integrated loudness is outside the approved target")
    if "truePeakMax" in target:
        expected_fields.add("truePeakDbtp")
        actual = measured.get("truePeakDbtp")
        if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(float(actual)) or float(actual) > float(target["truePeakMax"]):
            raise BlueprintError("true peak is outside the approved target")
    if "lraMax" in target:
        expected_fields.add("lra")
        actual = measured.get("lra")
        if isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(float(actual)) or float(actual) > float(target["lraMax"]):
            raise BlueprintError("loudness range is outside the approved target")
    checks = response.get("checks")
    if not expected_fields or not isinstance(checks, list) or {row.get("field") for row in checks} != expected_fields or any(row.get("pass") is not True for row in checks):
        raise BlueprintError("loudness QC did not cover the approved target exactly")


def complete_delivery_live_workspace(
    context: dict[str, Any],
    b2: dict[str, Any],
    handoff: dict[str, Any],
    responses: Any,
) -> dict[str, Any]:
    """Validate the full live journal and issue a canonical verified bundle."""
    # Completion happens after Resolve has rendered every approved variant, so
    # this boundary must require those exact files to exist.  The public
    # preflight validator deliberately enforces the opposite (no overwrites)
    # and therefore cannot be reused here.
    _validate_delivery_live_handoff(
        handoff, context, b2, require_outputs=True
    )
    rows = responses
    if isinstance(responses, dict):
        allowed = (
            {"schema_version", "kind", "run_id", "entries"},
            {"schema_version", "kind", "run_id", "handoff_sha256", "entries"},
        )
        if (
            set(responses) not in allowed
            or responses.get("schema_version") != 1
            or responses.get("kind") != handoff["kind"]
            or responses.get("run_id") != handoff["run_id"]
            or (
                "handoff_sha256" in responses
                and responses.get("handoff_sha256") != handoff["delivery_live_handoff_sha256"]
            )
        ):
            raise BlueprintError("delivery Swift execution log identity is invalid")
        rows = responses["entries"]
    if not isinstance(rows, list) or len(rows) != len(handoff["request_steps"]):
        raise BlueprintError("delivery live readback must cover every step with no extras")
    tool_use_ids: list[str] = []
    normalized_rows: list[dict[str, Any]] = []
    seen_tool_use_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise BlueprintError("delivery live readback row must be an object")
        if "tool_use_id" in row:
            tool_use_id = row["tool_use_id"]
            if not isinstance(tool_use_id, str) or not tool_use_id or tool_use_id in seen_tool_use_ids:
                raise BlueprintError("delivery tool_use_id is empty or duplicated")
            seen_tool_use_ids.add(tool_use_id)
            tool_use_ids.append(tool_use_id)
            row = {key: value for key, value in row.items() if key != "tool_use_id"}
        normalized_rows.append(copy.deepcopy(row))
    decoded = [_result(row, expected) for row, expected in zip(normalized_rows, handoff["request_steps"])]
    for step, response in zip(handoff["request"]["steps"], decoded):
        if step["action"] == "safe_execute_delivery":
            if response.get("upload_enabled") is not False:
                raise BlueprintError("delivery render attempted or enabled upload")
        elif step["action"] == "deliverable_qc":
            _verify_qc_fields(response, step)
        elif step["action"] == "loudness_qc":
            _verify_loudness(response, step)
    receipt = build_delivery_execution_receipt(
        handoff["request"], context, handoff["profile"], b2["grade_plan"], b2["qc"],
        b2["style_card"], b2["grade_execution"], b2["grade_request"],
        responses=decoded, status="verified", evidence_origin="davinci_resolve_live",
    )
    validate_delivery_execution_receipt(
        receipt, context, handoff["request"], handoff["profile"], b2["grade_plan"],
        b2["qc"], b2["style_card"], b2["grade_execution"], b2["grade_request"],
    )
    bundle = {**copy.deepcopy(b2), "profile": copy.deepcopy(handoff["profile"]), "request": copy.deepcopy(handoff["request"]), "receipt": receipt}
    if set(bundle) != BUNDLE_KEYS:
        raise BlueprintError("delivery live bundle is incomplete")
    return {
        "artifact_version": WORKSPACE_VERSION,
        "kind": HANDOFF_KIND,
        "run_id": handoff["run_id"],
        "delivery_live_handoff_sha256": handoff["delivery_live_handoff_sha256"],
        "execution_log_sha256": canonical_sha256(rows),
        "tool_use_ids": tool_use_ids,
        "bundle": bundle,
        "output_files": [{
            "variant_id": variant["variant_id"],
            "path": str(Path(handoff["profile"]["output_root"]) / variant["filename"]),
        } for variant in handoff["profile"]["variants"]],
        "status": "verified",
        "large_file_hashes": None,
    }


# Stable aliases for App/Bridge callers.
build_phase18b_delivery_live_handoff = build_delivery_live_handoff
complete_phase18b_delivery_live_workspace = complete_delivery_live_workspace


__all__ = [
    "B2_KEYS", "BUNDLE_KEYS", "HANDOFF_KIND", "build_delivery_live_handoff",
    "build_phase18b_delivery_live_handoff", "validate_delivery_live_handoff",
    "prepare_delivery_live_profile",
    "complete_delivery_live_workspace", "complete_phase18b_delivery_live_workspace",
]
