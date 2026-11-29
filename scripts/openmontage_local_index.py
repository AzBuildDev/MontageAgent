"""Explicit OpenMontage choices from the separate verified local index.

This is not a Windows adapter or a Phase 17 approval. Search stays recall-only;
the ordinary approved-plan execution and fresh Resolve picture gates still apply.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

from scripts.native_video_retrieval_v2 import sha256_file
from scripts.semantic_search import validate_local_semantic_index, _open_immutable, _source_snapshot

LOCAL_CHOICE_KEYS = ("brief", "scene_plan", "database_sha256", "choices", "limitations",
                     "contract_sha256", "media_root")


def _fit_local_timing(request: dict, candidates: dict) -> tuple[dict, list[dict]]:
    """Keep Flash's selected shots and order while fitting existing source windows."""
    scenes=request["scene_plan"]["scenes"]
    choices=request["choices"]
    if len(scenes)!=len(choices) or not scenes:
        raise ValueError("fitting local timing requires one ordered choice per scene")

    def milliseconds(value):
        if type(value) not in (int,float) or not math.isfinite(value):
            raise ValueError("fitting local timing requires finite numeric seconds")
        return Decimal(str(value))*1000

    total=milliseconds(request["brief"]["target_duration_seconds"])
    if not 0<total<=3_600_000 or total!=int(total):
        raise ValueError("local timing fit requires a positive duration at millisecond precision")
    cursor=0
    wanted=[]
    limits=[]
    for scene,choice in zip(scenes,choices,strict=True):
        start,end=(milliseconds(scene[key]) for key in ("start_seconds","end_seconds"))
        if start!=cursor or end<=start or end!=int(end) or choice["scene_id"]!=scene["id"]:
            raise ValueError("local timing fit requires contiguous ordered scenes at millisecond precision")
        cursor=int(end)
        candidate=candidates[choice["candidate_id"]]
        source_in=milliseconds(choice["source_in_seconds"])
        if source_in<milliseconds(candidate["source_in_seconds"]):
            raise ValueError("local timing fit cannot change the selected source start")
        available=milliseconds(candidate["source_out_seconds"])-source_in
        limits.append(int(available.to_integral_value(rounding=ROUND_FLOOR)))
        wanted.append(int(end-start))
    if cursor!=total or min(limits)<=0 or sum(limits)<total:
        raise ValueError("selected source windows cannot fit the requested local duration")
    durations=[min(duration,limit) for duration,limit in zip(wanted,limits,strict=True)]
    remaining=int(total)-sum(durations)
    # Absorb the clipped duration in the longest planned holds first. The
    # order of the visible edits and all source start points stay intact.
    for index in sorted(range(len(wanted)),key=lambda i:-wanted[i]):
        extension=min(remaining,limits[index]-durations[index])
        durations[index]+=extension
        remaining-=extension
    cursor=0
    changes=[]
    fitted=[]
    for scene,previous,duration in zip(scenes,wanted,durations,strict=True):
        fitted.append({**scene,"start_seconds":cursor/1000,"end_seconds":(cursor+duration)/1000})
        if duration!=previous:
            changes.append({"scene_id":scene["id"],"requested_ms":previous,"fitted_ms":duration})
        cursor+=duration
    return {**request,"scene_plan":{**request["scene_plan"],"scenes":fitted}},changes


def active_local_binding(pointer_path: Path, media: str) -> dict:
    """Read-only installed snapshot identity; no recall or source approval."""
    root = pointer_path.parent
    if root.is_symlink() or pointer_path.is_symlink():
        raise ValueError("local index pointer must not be redirected")
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    if (pointer.get("format") != "montage-local-semantic-active-1"
            or pointer.get("recall_only") is not True or pointer.get("editing_authorized") is not False):
        raise ValueError("local index recall boundary changed")
    database, contract = Path(pointer["database_path"]), Path(pointer["contract_path"])
    snapshots = root / "local-verified"
    if (snapshots.is_symlink() or not database.resolve().is_relative_to(snapshots.resolve())
            or not contract.resolve().is_relative_to(snapshots.resolve())):
        raise ValueError("local index must use its installed immutable snapshot")
    identity = validate_local_semantic_index(database, contract)
    for key in ("database_sha256", "contract_sha256"):
        if identity[key] != pointer.get(key):
            raise ValueError("local index database or contract changed; select current candidates")
    if not isinstance(media, str) or not media.startswith("/") or "\0" in media:
        raise ValueError("local media_root must be an absolute local directory")
    if Path(media).is_symlink():
        raise ValueError("local media_root must not be redirected")
    media_root = Path(media).resolve(strict=True)
    if not media_root.is_dir():
        raise ValueError("local media_root must be a directory")
    return {**identity, "database_path": str(database), "contract_path": str(contract),
            "media_root": str(media_root), "recall_only": True, "editing_authorized": False}


def require_indexed_media_in_scope(identity: dict) -> None:
    """Confirm the requested scope has at least one available indexed video."""
    root = Path(identity["media_root"])
    prefix = str(root).rstrip("/") + "/"
    connection = _open_immutable(Path(identity["database_path"]))
    try:
        rows = connection.execute("""
            SELECT DISTINCT m.file_path
            FROM media_files m JOIN shots s USING(clip_id)
            WHERE m.media_type='video' AND m.source_status='active'
              AND m.verification_status='verified' AND s.verification_status='verified'
              AND substr(m.file_path,1,?) = ? COLLATE BINARY
        """, (len(prefix), prefix))
        for row in rows:
            try:
                source = Path(row["file_path"]).resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if source.is_relative_to(root) and source.is_file():
                return
    finally:
        connection.close()
    raise ValueError("所选目录没有已索引且可读取的视频。请选择已有索引覆盖的素材目录。")


def local_candidates(pointer_path: Path, binding: dict, wanted: set[str]) -> dict:
    if (not isinstance(binding, dict) or set(binding) != {
            "database_sha256", "contract_sha256", "media_root"}):
        raise ValueError("local choices require exact database, contract and media-root bindings")
    identity = active_local_binding(pointer_path, binding["media_root"])
    for key in ("database_sha256", "contract_sha256"):
        if identity[key] != binding[key]:
            raise ValueError("local index database or contract changed; select current candidates")
    database = Path(identity["database_path"])
    media_root = Path(identity["media_root"])
    candidates, hashes = {}, {}
    connection = _open_immutable(database)
    try:
        rows = connection.execute("""SELECT s.*,m.file_path,m.source_sha256,m.duration_seconds
            FROM shots s JOIN media_files m USING(clip_id)
            WHERE s.verification_status='verified' AND m.verification_status='verified'
              AND m.source_status='active' AND m.media_type='video'""")
        for row in rows:
            candidate_id = f"local:{row['clip_id']}:{row['shot_id']}"
            if candidate_id not in wanted:
                continue
            source = Path(row["file_path"])
            if not source.is_absolute() or not source.resolve(strict=True).is_relative_to(media_root):
                raise ValueError("local candidate source is outside the selected media root")
            if source not in hashes:
                hashes[source] = _source_snapshot(source, row["source_sha256"])
            start, end = row["source_in"], row["source_out"]
            duration = row["duration_seconds"]
            if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end, duration))
                    or not 0 <= start < end <= duration):
                raise ValueError("local candidate has invalid source bounds")
            frames = []
            for frame in connection.execute("""SELECT frame_index,time_seconds,review_path,image_sha256
                    FROM frame_observations WHERE shot_id=? ORDER BY frame_index""", (row["shot_id"],)):
                if (type(frame["frame_index"]) is not int or frame["frame_index"] < 0
                        or type(frame["time_seconds"]) not in (int, float)
                        or not math.isfinite(frame["time_seconds"])
                        or not start <= frame["time_seconds"] <= end):
                    raise ValueError("local candidate reviewed frame has invalid timing")
                image = Path(frame["review_path"])
                if (not image.is_absolute() or image.is_symlink() or not image.is_file()
                        or sha256_file(image) != frame["image_sha256"]):
                    raise ValueError("local candidate reviewed frame is missing or changed")
                frames.append({"frame_index": frame["frame_index"], "time_seconds": frame["time_seconds"],
                    "path": str(image), "sha256": frame["image_sha256"]})
            if not frames:
                raise ValueError("local candidate has no retained reviewed frames")
            candidates[candidate_id] = {"type": "video", "source_tool": "personal_footage_search",
                "path": str(source), "source_sha256": row["source_sha256"],
                "source_in_seconds": start, "source_out_seconds": end,
                "retrieval_candidate_id": candidate_id,
                "retrieval_evidence": {**identity, "editing_authorized": False,
                    "phase17_compatible": False, "evidence_scope": "existing_local_visual_review",
                    "frame_evidence": frames, "conflicts": [],
                    "semantic_selection": {"source": "local_verified", "shot_id": row["shot_id"],
                        "summary": row["summary"], "camera": row["camera"],
                        "audio_status": "audio_not_reviewed"}}}
    finally:
        connection.close()
    if set(candidates) != wanted:
        raise ValueError("local choices include a missing, rejected or unverified candidate")
    return candidates


def compile_local_choices(workspace: Path, request: dict) -> dict:
    from scripts.openmontage_project import compile_idea_choices
    expected = set(LOCAL_CHOICE_KEYS)
    if not isinstance(request, dict) or not expected <= set(request) <= expected|{"fit_timing"}:
        prefix = "local idea choices need the exact creative request and local index bindings"
        required = ", ".join(LOCAL_CHOICE_KEYS)
        if not isinstance(request, dict):
            detail = "request must be a JSON object"
        else:
            missing = ", ".join(sorted(expected - set(request))) or "(none)"
            unexpected = ", ".join(sorted(key if isinstance(key, str) else "<non-string key>"
                                          for key in set(request) - expected)) or "(none)"
            detail = f"missing keys: {missing}; unexpected keys: {unexpected}"
        raise ValueError(f"{prefix}; required top-level keys: {required}; {detail}; "
                         "top-level idea is not allowed; put the theme in brief fields")
    if "fit_timing" in request and type(request["fit_timing"]) is not bool:
        raise ValueError("local timing fit must be explicitly true or false")
    keys = expected - {"contract_sha256", "media_root"}
    if not isinstance(request["choices"], list) or any(not isinstance(c, dict) for c in request["choices"]):
        raise ValueError("local choices must be a list of scene choices")
    ids = [c.get("candidate_id") for c in request["choices"]]
    if not ids or any(not isinstance(c, str) or not c for c in ids):
        raise ValueError("local choices require candidate IDs")
    wanted = set(ids)
    binding = {k: request[k] for k in ("database_sha256", "contract_sha256", "media_root")}
    candidates = local_candidates(workspace / "semantic_databases/local-semantic-active.json", binding, wanted)
    idea={k:request[k] for k in keys}
    changes=[]
    if request.get("fit_timing") is True:
        idea,changes=_fit_local_timing(idea,candidates)
    documents = compile_idea_choices(workspace, idea, candidates,
                                    database_sha256=binding["database_sha256"])
    documents["edit_decisions"]["metadata"]["local_index_binding"] = binding
    if changes:
        documents["edit_decisions"]["metadata"]["source_window_timing_fit"]=changes
    return documents


def build_local_plan(manifest: dict, edit: dict, assets_checkpoint: dict, edit_checkpoint: dict,
                     pointer_path: Path, *, semantic_policy: dict | None) -> dict:
    from scripts.openmontage_resolve import (
        OpenMontageResolveError, _approved_checkpoint, _canonical_sha256, _time, plan_sha256,
    )
    if (not isinstance(semantic_policy, dict) or semantic_policy.get("format") != "mac-semantic-acceptance-1"
            or semantic_policy.get("mode") != "accept_existing_prefer_qwen4b"
            or not semantic_policy.get("authorization_note")):
        raise OpenMontageResolveError("local assembly requires the explicit Mac semantic acceptance policy")
    _approved_checkpoint(assets_checkpoint, "assets", "asset_manifest", manifest, semantic_policy)
    _approved_checkpoint(edit_checkpoint, "edit", "edit_decisions", edit, semantic_policy)
    if assets_checkpoint.get("project_id") != edit_checkpoint.get("project_id"):
        raise OpenMontageResolveError("assets and edit checkpoints belong to different projects")
    if (edit.get("version") != "1.0" or edit.get("renderer_family") != "documentary-montage"
            or edit.get("render_runtime") != "resolve" or edit.get("transitions")):
        raise OpenMontageResolveError("local edit is not a hard-cut Resolve documentary edit")
    assets = {a["id"]: a for a in manifest["assets"]}
    if len(assets) != len(manifest["assets"]):
        raise OpenMontageResolveError("asset IDs must be unique")
    cuts = edit.get("cuts")
    if not isinstance(cuts, list) or not cuts:
        raise OpenMontageResolveError("edit has no cuts")
    binding = edit.get("metadata", {}).get("local_index_binding")
    candidates = local_candidates(pointer_path, binding,
                                  {a.get("retrieval_candidate_id") for a in assets.values()})
    shots, cursor = [], 0.0
    for cut in cuts:
        if (cut.get("speed", 1.0) != 1.0 or cut.get("layer", "primary") != "primary"
                or cut.get("transform") or cut.get("transition_in") not in (None, "cut")
                or cut.get("transition_out") not in (None, "cut") or cut.get("transition_duration", 0) != 0):
            raise OpenMontageResolveError("local assembly supports hard cuts, normal speed and one primary layer")
        asset = assets.get(cut["source"])
        if not asset:
            raise OpenMontageResolveError("cut must name a current local video asset")
        candidate_id = asset.get("retrieval_candidate_id")
        expected = candidates[candidate_id]
        if {k: asset.get(k) for k in expected} != expected:
            raise OpenMontageResolveError("local asset differs from current source or retained visual evidence")
        start, end = _time(cut["in_seconds"], "cut.in_seconds"), _time(cut["out_seconds"], "cut.out_seconds")
        if not expected["source_in_seconds"] <= start < end <= expected["source_out_seconds"]:
            raise OpenMontageResolveError("cut extends beyond its reviewed local shot")
        duration = end - start
        shots.append({"asset_id": asset["id"], "candidate_id": candidate_id,
            "source_path": asset["path"], "source_sha256": asset["source_sha256"],
            "source_in_seconds": start, "source_out_seconds": end,
            "record_in_seconds": cursor, "record_out_seconds": cursor + duration,
            "reason": cut.get("reason", ""), "semantic_selection": expected["retrieval_evidence"]["semantic_selection"],
            "original_conflicts": []})
        cursor += duration
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    plan = {"format": "openmontage-resolve-assembly-1", "source_index_kind": "local_verified",
        "database_path": pointer["database_path"], "database_sha256": binding["database_sha256"],
        "local_index_binding": binding, "edit_decisions_sha256": _canonical_sha256(edit),
        "assets_checkpoint_project_id": assets_checkpoint.get("project_id"),
        "deferred_components": [name for name in ("audio", "music", "subtitles", "overlays", "end_tag")
            if edit.get(name) and (not isinstance(edit[name], dict) or edit[name].get("enabled") is not False)],
        "shots": shots, "duration_seconds": cursor, "semantic_policy": semantic_policy,
        "semantic_confirmation_required": False, "editing_authorized": False,
        "human_confirmation_required": True, "delivery_status": "assembly_only_no_audio_or_render"}
    from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
    plan["source_clock_validation"] = dict(SOURCE_CLOCK_POLICY)
    plan["plan_sha256"] = plan_sha256(plan)
    return plan
