"""Bind repaired Mac candidates to an accepted Windows Retrieval v2 snapshot.

This is a read-only evidence intake. It never changes Windows status, grants
editing permission, or treats a DeepSeek observation as a second Windows vote.
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from .candidate_vision_plan import (
    build_candidate_vision_plan,
    candidate_frame_id,
    validate_candidate_model_output,
    validate_candidate_review_workspace_receipt,
)
from .native_video_retrieval_v2 import (
    load_retrieval_v2_contract,
    sha256_file,
    validate_retrieval_v2_database_readonly,
)


class MacEvidenceReviewError(ValueError):
    pass


def _fail(message: str) -> None:
    raise MacEvidenceReviewError(message)


def _same_time(actual: Any, expected: Any) -> bool:
    return (
        isinstance(actual, (int, float))
        and not isinstance(actual, bool)
        and math.isfinite(actual)
        and abs(float(actual) - float(expected)) <= 1e-6
    )


def _parse_object(raw: str, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MacEvidenceReviewError(f"{label} is not JSON") from exc
    if not isinstance(value, dict):
        _fail(f"{label} is not an object")
    return value


def build_windows_review_intake(
    *,
    review_plan: dict[str, Any],
    workspace_receipt: dict[str, Any],
    contract_path: str | Path,
    database_path: str | Path,
) -> dict[str, Any]:
    """Return identity-bound evidence and exact repaired frames for Mac review.

    The frozen Mac receiver validates the entire Windows pair before any SQL
    projection. A candidate must name the same clip, attempt, segment, source
    bytes, segment range and database bytes; filenames are never a join key.
    """
    contract_input = Path(contract_path).expanduser()
    database_input = Path(database_path).expanduser()
    if contract_input.is_symlink() or database_input.is_symlink():
        _fail("review authority files cannot be symlinks")
    contract_file = contract_input.resolve(strict=True)
    database_file = database_input.resolve(strict=True)
    external = load_retrieval_v2_contract(contract_file)
    accepted = validate_retrieval_v2_database_readonly(
        database_file, contract=external
    )
    if not accepted["production_ready"] or accepted["test_only"]:
        _fail("review requires an accepted production v2 snapshot")
    receipt = validate_candidate_review_workspace_receipt(
        workspace_receipt, review_plan
    )
    vision_plan = build_candidate_vision_plan(review_plan, receipt)
    coverage = {
        (row["clip_id"], row["attempt_id"], row["segment_index"]): row
        for row in external["coverage"]["segments"]
    }
    targets = {
        row["candidate_id"]: row
        for batch in review_plan["batches"]
        for row in batch["targets"]
    }
    if len(targets) != review_plan["total_candidates"]:
        _fail("review target identities are not unique")
    candidates: list[dict[str, Any]] = []
    uri = database_file.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        for batch in vision_plan["batches"]:
            for task in batch["candidates"]:
                target = targets[task["candidate_id"]]
                key = (target["clip_id"], target["attempt_id"], target["segment_index"])
                row = coverage.get(key)
                if row is None:
                    _fail("candidate has no exact Windows segment")
                if target["semantic_database_sha256"] != accepted["database_sha256"]:
                    _fail("candidate is bound to a different semantic database")
                if target["source_sha256"] != task["source_sha256"]:
                    _fail("candidate source hash changed between target and repaired frames")
                segment = connection.execute(
                    """SELECT s.start_seconds, s.end_seconds, i.source_sha256,
                              s.stable_facts_json, s.candidate_facts_json,
                              s.disputed_facts_json, s.motion_json, s.lighting_json,
                              s.quality_json, s.editor_tags_json, s.provenance_json
                       FROM native_video_editing_segments AS s
                       JOIN native_video_editing_indexes AS i
                         ON i.clip_id=s.clip_id AND i.attempt_id=s.attempt_id
                       WHERE s.clip_id=? AND s.attempt_id=? AND s.segment_index=?
                         AND i.is_current=1""",
                    key,
                ).fetchone()
                if segment is None or segment["source_sha256"] != target["source_sha256"]:
                    _fail("candidate source is not the current Windows source")
                for name in ("start", "end"):
                    if not _same_time(segment[f"{name}_seconds"], target[f"segment_{name}_seconds"]):
                        _fail("candidate segment time differs from Windows evidence")
                if (
                    not _same_time(task["source_start_seconds"], target["source_start_seconds"])
                    or not _same_time(task["source_end_seconds"], target["source_end_seconds"])
                ):
                    _fail("repaired frame task has a different source range")
                windows_facts = {}
                for field in (
                    "stable_facts", "candidate_facts", "disputed_facts", "motion",
                    "lighting", "quality", "editor_tags", "provenance",
                ):
                    try:
                        windows_facts[field] = json.loads(segment[f"{field}_json"])
                    except (TypeError, ValueError) as exc:
                        raise MacEvidenceReviewError(f"Windows {field} is not JSON") from exc
                roles: dict[str, dict[str, Any]] = {}
                for role in row["completed_roles"]:
                    run = connection.execute(
                        """SELECT role, model_id, model_revision, source_sha256,
                                  chunk_id, sample_times_json, parsed_output_json
                           FROM native_video_runs WHERE run_id=? AND clip_id=? AND attempt_id=?""",
                        (row["run_ids"][role], target["clip_id"], target["attempt_id"]),
                    ).fetchone()
                    expected_model = row["role_models"][role]
                    if (
                        run is None or run["role"] != role
                        or run["source_sha256"] != target["source_sha256"]
                        or run["chunk_id"] != target["chunk_id"]
                        or run["model_id"] != expected_model["model_id"]
                        or run["model_revision"] != expected_model["model_revision"]
                    ):
                        _fail("Windows model role is not bound to the candidate")
                    report = _parse_object(run["parsed_output_json"], role)
                    roles[role] = {
                        "run_id": row["run_ids"][role],
                        "model": expected_model,
                        "sample_times_seconds": json.loads(run["sample_times_json"]),
                        "frame_reads": report["frame_reads"],
                        "claims": report["claims"],
                        "summary": report["summary"],
                    }
                chunk = connection.execute(
                    """SELECT chunk_id FROM native_video_chunks
                       WHERE clip_id=? AND attempt_id=? AND chunk_index=?""", key
                ).fetchone()
                if chunk is None or chunk["chunk_id"] != target["chunk_id"]:
                    _fail("candidate chunk provenance differs from Windows evidence")
                conflicts = [dict(zip(("conflict_index", "kind", "field", "detail"), item)) for item in connection.execute(
                    """SELECT conflict_index, kind, field, detail FROM native_video_conflicts
                       WHERE clip_id=? AND attempt_id=? AND chunk_id=?
                         AND kind IN ('hard', 'soft') ORDER BY conflict_index""",
                    (target["clip_id"], target["attempt_id"], chunk["chunk_id"]),
                )]
                if len(conflicts) != row["conflict_count"]:
                    _fail("Windows conflict detail count differs from accepted coverage")
                frames = [dict(frame) for frame in task["frames"]]
                for frame in frames:
                    frame_path = Path(frame["absolute_path"])
                    if not frame_path.is_file() or sha256_file(frame_path) != frame["bytes_sha256"]:
                        _fail("repaired frame bytes changed after workspace receipt")
                candidates.append({
                    "candidate_id": target["candidate_id"],
                    "slot_id": target["slot_id"],
                    "source_sha256": target["source_sha256"],
                    "source_start_seconds": target["source_start_seconds"],
                    "source_end_seconds": target["source_end_seconds"],
                    "windows_identity": {
                        "clip_id": key[0], "attempt_id": key[1], "segment_index": key[2]
                    },
                    "windows_status": row["semantic_status"],
                    "adjudication_reasons": row["adjudication_reasons"],
                    "conflicts": conflicts,
                    "roles": roles,
                    "windows_facts": windows_facts,
                    "repaired_frames": frames,
                    "supplemental_required": (
                        row["semantic_status"] != "machine_reviewed"
                        or bool(row["adjudication_reasons"])
                        or bool(conflicts)
                    ),
                    "human_confirmation_required": True,
                    "editing_authorized": False,
                })
    if sha256_file(database_file) != accepted["database_sha256"]:
        _fail("Windows database changed during review intake")
    return {
        "schema_version": 1,
        "kind": "mac_windows_v2_review_intake",
        "run_id": vision_plan["run_id"],
        "manifest_sha256": vision_plan["manifest_sha256"],
        "contract_sha256": sha256_file(contract_file),
        "database_sha256": accepted["database_sha256"],
        "review_mode": external["review_mode"],
        "candidates": candidates,
        "editing_authorized": False,
    }


def supplemental_requests(intake: dict[str, Any]) -> list[dict[str, Any]]:
    """List only disputed/incomplete candidates and their repaired local frames."""
    if intake.get("kind") != "mac_windows_v2_review_intake" or intake.get("editing_authorized") is not False:
        _fail("supplemental review requires a pending Windows intake")
    requests = []
    for candidate in intake["candidates"]:
        if not candidate["supplemental_required"]:
            continue
        requests.append({
            "candidate_id": candidate["candidate_id"],
            "source_sha256": candidate["source_sha256"],
            "windows_status": candidate["windows_status"],
            "windows_reports": candidate["roles"],
            "windows_facts": candidate["windows_facts"],
            "windows_conflicts": candidate["conflicts"],
            "question_fields": sorted({
                conflict["field"] for conflict in candidate["conflicts"]
            }),
            "adjudication_reasons": candidate["adjudication_reasons"],
            "frames": [
                {
                    "frame_id": candidate_frame_id(candidate["candidate_id"], frame["index"]),
                    "absolute_path": frame["absolute_path"],
                    "time_seconds": frame["time_seconds"],
                    "bytes_sha256": frame["bytes_sha256"],
                }
                for frame in candidate["repaired_frames"]
            ],
        })
    return requests


def confirmation_queue(
    intake: dict[str, Any],
    supplemental_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate DeepSeek's full frame reads and preserve every disagreement.

    The result remains pending. Neither a model's `accepted` decision nor an
    empty conflict list grants editing authorization.
    """
    requests = {row["candidate_id"]: row for row in supplemental_requests(intake)}
    if not isinstance(supplemental_results, list):
        _fail("supplemental results must be a list")
    received = {row.get("candidate_id"): row for row in supplemental_results if isinstance(row, dict)}
    if len(received) != len(supplemental_results) or set(received) != set(requests):
        _fail("DeepSeek coverage must match exactly the required candidates")
    verified: dict[str, dict[str, Any]] = {}
    for candidate_id, request in requests.items():
        result = received[candidate_id]
        if set(result) != {"candidate_id", "model_id", "frame_sha256", "output"}:
            _fail("DeepSeek result shape is not closed")
        if result["model_id"] != "deepseek-flash":
            _fail("supplemental model is not the approved DeepSeek Flash route")
        expected_frames = {
            frame["frame_id"]: frame["bytes_sha256"] for frame in request["frames"]
        }
        if result["frame_sha256"] != expected_frames:
            _fail("DeepSeek result is not bound to all repaired frame bytes")
        for frame in request["frames"]:
            if sha256_file(Path(frame["absolute_path"])) != frame["bytes_sha256"]:
                _fail("repaired frame changed after DeepSeek review")
        output = validate_candidate_model_output(
            result["output"], list(expected_frames), context=f"DeepSeek {candidate_id}"
        )
        verified[candidate_id] = output
    queue = []
    for candidate in intake["candidates"]:
        output = verified.get(candidate["candidate_id"])
        disagreements = []
        if output is not None:
            for role, report in candidate["roles"].items():
                for field in ("indoor_outdoor", "day_night", "people_presence", "camera_motion", "severe_quality_issue"):
                    windows_value = report["claims"].get(field)
                    deepseek_value = output["claims"].get(field)
                    if windows_value is not None and deepseek_value is not None and windows_value != deepseek_value:
                        disagreements.append({
                            "role": role, "field": field,
                            "windows": windows_value, "deepseek": deepseek_value,
                        })
        queue.append({
            "candidate_id": candidate["candidate_id"],
            "slot_id": candidate["slot_id"],
            "windows_status": candidate["windows_status"],
            "windows_conflicts": candidate["conflicts"],
            "deepseek_disagreements": disagreements,
            "deepseek_output": output,
            "supplemental_required": candidate["supplemental_required"],
            "repaired_frames": candidate["repaired_frames"],
            "frame_sha256": {
                candidate_frame_id(candidate["candidate_id"], frame["index"]): frame["bytes_sha256"]
                for frame in candidate["repaired_frames"]
            },
            "status": "awaiting_human_confirmation",
            "editing_authorized": False,
        })
    return {
        "schema_version": 1,
        "kind": "mac_windows_deepseek_confirmation_queue",
        "run_id": intake["run_id"],
        "database_sha256": intake["database_sha256"],
        "candidates": queue,
        "editing_authorized": False,
    }


def record_human_decisions(queue: dict[str, Any], decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """Require explicit frame and conflict acknowledgements; do not attach Phase 17."""
    if queue.get("kind") != "mac_windows_deepseek_confirmation_queue" or queue.get("editing_authorized") is not False:
        _fail("human decisions require a validated confirmation queue")
    by_id = {row["candidate_id"]: row for row in queue["candidates"]}
    submitted = {row.get("candidate_id"): row for row in decisions if isinstance(row, dict)}
    if len(submitted) != len(decisions) or set(submitted) != set(by_id):
        _fail("human decisions must cover every candidate exactly once")
    recorded = []
    for candidate_id, item in by_id.items():
        decision = submitted[candidate_id]
        if set(decision) != {"candidate_id", "reviewer", "decision", "reason", "seen_frame_sha256", "acknowledged_conflicts"}:
            _fail("human decision shape is not closed")
        if decision["reviewer"] != "user" or decision["decision"] not in {"accept", "reject"}:
            _fail("human decision needs the user's explicit choice")
        if not isinstance(decision["reason"], str) or not decision["reason"].strip():
            _fail("human decision needs a concrete reason")
        if decision["seen_frame_sha256"] != item["frame_sha256"]:
            _fail("human decision did not acknowledge every reviewed frame")
        conflict_keys = {
            f"windows:{row['conflict_index']}:{row['field']}" for row in item["windows_conflicts"]
        } | {
            f"deepseek:{row['role']}:{row['field']}" for row in item["deepseek_disagreements"]
        }
        if set(decision["acknowledged_conflicts"]) != conflict_keys:
            _fail("human decision did not acknowledge all model disagreements")
        if decision["decision"] == "accept" and item["supplemental_required"] and item["deepseek_output"] is None:
            _fail("candidate without required repaired-frame review cannot be accepted")
        recorded.append({
            "candidate_id": candidate_id,
            "decision": decision["decision"],
            "reason": decision["reason"],
            "reviewer": "user",
            "windows_conflicts": item["windows_conflicts"],
            "deepseek_disagreements": item["deepseek_disagreements"],
            "frame_sha256": item["frame_sha256"],
            "status": "confirmed_pending_phase17",
            "editing_authorized": False,
        })
    return {
        "schema_version": 1,
        "kind": "mac_windows_deepseek_human_decisions",
        "run_id": queue["run_id"],
        "database_sha256": queue["database_sha256"],
        "decisions": recorded,
        "editing_authorized": False,
    }
