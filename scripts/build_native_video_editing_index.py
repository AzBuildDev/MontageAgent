"""Build native-video v9 editing indexes from cached v8 SQLite evidence."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
import time
from typing import Any

try:
    from scripts.native_video_contract import strict_json_loads
    from scripts.native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        canonical_json,
        editing_policy_sha256,
        json_sha256,
        validate_clip_index,
    )
    from scripts.native_video_editing_evidence import (
        decode_chunk_frames,
        technical_evidence_for_chunk,
    )
    from scripts.native_video_editing_policy import (
        build_segment_editing_index,
        clip_index_json,
        reduce_editing_status,
        model_evidence_for_report,
        semantic_status_for_clip,
    )
    from scripts.native_video_migrations import backup_closed_database, sha256_file
    from scripts.native_video_pipeline import (
        _attempt_run_count,
        _current_pointer_parsed_outputs_sha256,
        _current_role_pointer_errors,
        utc_now,
    )
    from scripts.native_video_progress import emit_progress_marker
    from scripts.native_video_store import migrate_additive
except ModuleNotFoundError:
    from native_video_contract import strict_json_loads
    from native_video_editing_contract import (
        EDITING_POLICY_VERSION,
        canonical_json,
        editing_policy_sha256,
        json_sha256,
        validate_clip_index,
    )
    from native_video_editing_evidence import (
        decode_chunk_frames,
        technical_evidence_for_chunk,
    )
    from native_video_editing_policy import (
        build_segment_editing_index,
        clip_index_json,
        reduce_editing_status,
        model_evidence_for_report,
        semantic_status_for_clip,
    )
    from native_video_migrations import backup_closed_database, sha256_file
    from native_video_pipeline import (
        _attempt_run_count,
        _current_pointer_parsed_outputs_sha256,
        _current_role_pointer_errors,
        utc_now,
    )
    from native_video_progress import emit_progress_marker
    from native_video_store import migrate_additive


ROLE_ORDER = ("generator", "blind_reviewer", "adjudicator")


def build_editing_index_copy(
    source_database: str | Path,
    output_database: str | Path,
    *,
    source_root_override: str | Path | None = None,
    resume: bool = False,
    decode_video: bool = True,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    source = Path(source_database).expanduser().resolve()
    destination = Path(output_database).expanduser().resolve()
    source_sha_before = sha256_file(source)
    copied = False
    if destination.exists():
        if not resume:
            raise FileExistsError(f"output database already exists: {destination}")
    else:
        backup_closed_database(source, destination)
        copied = True
    source_sha_after_copy = sha256_file(source)
    if source_sha_after_copy != source_sha_before:
        raise RuntimeError("source database changed while preparing v9 copy")
    if resume and not copied:
        read_only_summary = _try_read_only_resume(
            source=source,
            destination=destination,
            source_sha=source_sha_before,
        )
        if read_only_summary is not None:
            if output_dir:
                _write_delivery_json(
                    Path(output_dir).expanduser().resolve(),
                    read_only_summary,
                )
            return read_only_summary

    connection = sqlite3.connect(destination, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        migrate_additive(connection, applied_at="native-video-v9-editing-index")
        before_run_count = connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        rows = connection.execute(
            """
            SELECT r.*,a.*,
                   a.status AS attempt_status,s.host_root_path
            FROM native_video_reports r
            JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
            JOIN source_roots s ON s.source_root_id=a.source_root_id
            WHERE r.is_current=1
            ORDER BY r.relative_path
            """
        ).fetchall()
        built: list[dict[str, Any]] = []
        skipped: list[str] = []
        total_rows = len(rows)
        for row_index, row in enumerate(rows):
            clip_started = time.monotonic()
            if resume and _current_editing_index_exists(connection, row["clip_id"], row["attempt_id"]):
                skipped.append(str(row["relative_path"]))
            else:
                built.append(
                    _build_clip_index(
                        connection,
                        row,
                        source_root_override=source_root_override,
                        decode_video=decode_video,
                    )
                )
            emit_progress_marker(
                stage="editing_index",
                role="editing",
                completed=row_index + 1,
                total=total_rows,
                wall_time_ms=max(
                    0, round((time.monotonic() - clip_started) * 1000)
                ),
                current_file=str(row["relative_path"]),
                chunk_index=None,
            )
        all_results = [
            _current_index_result(connection, row)
            for row in rows
        ]
        after_run_count = connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0]
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        acceptance_snapshot = _acceptance_snapshot(connection)
        connection.commit()
    finally:
        connection.close()
    source_sha_after = sha256_file(source)
    if source_sha_after != source_sha_before:
        raise RuntimeError("source database changed during v9 index build")
    summary = _acceptance_summary(
        destination,
        source,
        source_sha_before,
        source_sha_after,
        copied=copied,
        built=built,
        all_results=all_results,
        skipped=skipped,
        before_run_count=before_run_count,
        after_run_count=after_run_count,
        integrity=integrity,
        foreign_keys=foreign_keys,
        acceptance_snapshot=acceptance_snapshot,
    )
    if output_dir:
        _write_delivery_json(Path(output_dir).expanduser().resolve(), summary)
    return summary


def _try_read_only_resume(
    *,
    source: Path,
    destination: Path,
    source_sha: str,
) -> dict[str, Any] | None:
    connection = sqlite3.connect(
        destination.as_uri() + "?mode=ro&immutable=1",
        uri=True,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        tables = {
            str(row[0])
            for row in connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type='table'
                """
            )
        }
        required = {
            "native_video_reports",
            "native_video_attempts",
            "source_roots",
            "native_video_runs",
            "native_video_chunks",
            "native_video_editing_indexes",
            "native_video_editing_segments",
            "native_video_editing_evidence",
            "native_video_editing_policy_applications",
        }
        if not required.issubset(tables):
            return None
        rows = connection.execute(
            """
            SELECT r.*,a.*,a.status AS attempt_status,s.host_root_path
            FROM native_video_reports r
            JOIN native_video_attempts a ON a.attempt_id=r.attempt_id
            JOIN source_roots s ON s.source_root_id=a.source_root_id
            WHERE r.is_current=1
            ORDER BY r.relative_path
            """
        ).fetchall()
        if not rows or not all(
            _current_editing_index_exists(
                connection,
                str(row["clip_id"]),
                str(row["attempt_id"]),
            )
            for row in rows
        ):
            return None
        before_run_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM native_video_runs"
            ).fetchone()[0]
        )
        integrity = str(
            connection.execute("PRAGMA integrity_check").fetchone()[0]
        )
        foreign_keys = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()
        all_results = [
            _current_index_result(connection, row)
            for row in rows
        ]
        acceptance_snapshot = _acceptance_snapshot(connection)
    except sqlite3.DatabaseError:
        return None
    finally:
        connection.close()
    source_sha_after = sha256_file(source)
    if source_sha_after != source_sha:
        raise RuntimeError("source database changed during v9 resume")
    return _acceptance_summary(
        destination,
        source,
        source_sha,
        source_sha_after,
        copied=False,
        built=[],
        all_results=all_results,
        skipped=[str(row["relative_path"]) for row in rows],
        before_run_count=before_run_count,
        after_run_count=before_run_count,
        integrity=integrity,
        foreign_keys=foreign_keys,
        acceptance_snapshot=acceptance_snapshot,
    )


def _build_clip_index(
    connection: sqlite3.Connection,
    report_row: sqlite3.Row,
    *,
    source_root_override: str | Path | None,
    decode_video: bool,
) -> dict[str, Any]:
    clip_id = str(report_row["clip_id"])
    attempt_id = str(report_row["attempt_id"])
    chunks = connection.execute(
        "SELECT * FROM native_video_chunks WHERE attempt_id=? ORDER BY chunk_index",
        (attempt_id,),
    ).fetchall()
    pointer_errors, run_ids = _current_role_pointer_errors(connection, report_row, list(chunks))
    run_count_before = _attempt_run_count(connection, attempt_id)
    parsed_hash_before = _current_pointer_parsed_outputs_sha256(connection, list(chunks))
    technical_failures = list(pointer_errors)
    if not decode_video:
        technical_failures.append(
            "RGB24 video decode is required for an accepted v9 editing index"
        )
    root = Path(source_root_override) if source_root_override else Path(report_row["host_root_path"])
    video_path = (root / str(report_row["relative_path"])).expanduser()
    video_sha_before: str | None = None
    video_sha_after: str | None = None
    if decode_video:
        try:
            video_sha_before = sha256_file(video_path)
            if video_sha_before != report_row["source_sha256"]:
                technical_failures.append(
                    f"source video SHA mismatch: {video_sha_before} != {report_row['source_sha256']}"
                )
        except OSError as exc:
            technical_failures.append(f"source video is not readable: {exc}")
    segments: list[dict[str, Any]] = []
    evidence_rows: list[dict[str, Any]] = []
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        reports_by_role: dict[str, dict[str, Any]] = {}
        run_ids_by_role: dict[str, str] = {}
        model_evidence = []
        for role in ROLE_ORDER:
            run_id = run_ids.get((chunk_id, role))
            if not run_id:
                continue
            run = connection.execute(
                "SELECT * FROM native_video_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if run is None or not run["parsed_output_json"]:
                technical_failures.append(f"chunk {chunk['chunk_index']} missing parsed {role} run")
                continue
            report = strict_json_loads(run["parsed_output_json"])
            reports_by_role[role] = report
            run_ids_by_role[role] = run_id
            if role in {"generator", "blind_reviewer"}:
                role_evidence = model_evidence_for_report(
                    clip_id=clip_id,
                    attempt_id=attempt_id,
                    chunk_id=chunk_id,
                    role=role,
                    run=run,
                    report=report,
                )
                model_evidence.extend(role_evidence)
        if decode_video:
            generator_run_id = run_ids.get((chunk_id, "generator"))
            if generator_run_id:
                generator_run = connection.execute(
                    "SELECT * FROM native_video_runs WHERE run_id=?",
                    (generator_run_id,),
                ).fetchone()
            else:
                generator_run = None
            if generator_run is None:
                technical_failures.append(f"chunk {chunk['chunk_index']} missing generator run for RGB24 decode")
                continue
            try:
                frames, receipt = decode_chunk_frames(video_path, chunk=chunk, run=generator_run)
                technical_evidence, technical_analysis = technical_evidence_for_chunk(
                    clip_id=clip_id,
                    attempt_id=attempt_id,
                    chunk_id=chunk_id,
                    frames=frames,
                    receipt=receipt,
                )
            except Exception as exc:
                technical_failures.append(
                    f"chunk {chunk['chunk_index']} technical evidence failed: {type(exc).__name__}: {exc}"
                )
                continue
        else:
            technical_evidence, technical_analysis = _receipt_only_technical_evidence(
                clip_id=clip_id,
                attempt_id=attempt_id,
                chunk_id=chunk_id,
            )
        stored_conflicts = [
            dict(row)
            for row in connection.execute(
                """
                SELECT kind,field,detail
                FROM native_video_conflicts
                WHERE attempt_id=? AND chunk_id=?
                ORDER BY conflict_index
                """,
                (attempt_id, chunk_id),
            )
        ]
        segment = build_segment_editing_index(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            segment_index=int(chunk["chunk_index"]),
            start_seconds=float(chunk["start_seconds"]),
            end_seconds=float(chunk["end_seconds"]),
            reports_by_role=reports_by_role,
            run_ids_by_role=run_ids_by_role,
            technical_analysis=technical_analysis,
            technical_evidence=technical_evidence,
            model_evidence=model_evidence,
            stored_conflicts=stored_conflicts,
        )
        segments.append(segment)
        evidence_rows.extend(item.as_row() for item in model_evidence + technical_evidence)
    if decode_video and video_sha_before is not None:
        video_sha_after = sha256_file(video_path)
        if video_sha_after != video_sha_before:
            technical_failures.append("source video changed during v9 technical evidence build")
    hard_conflict_count = sum(
        1
        for chunk in chunks
        for row in connection.execute(
            """
            SELECT kind
            FROM native_video_conflicts
            WHERE attempt_id=? AND chunk_id=?
            """,
            (attempt_id, chunk["chunk_id"]),
        )
        if row["kind"] == "hard"
    )
    semantic_status = semantic_status_for_clip(
        original_status=str(report_row["final_status"]),
        segments=segments,
    )
    editing_decision = reduce_editing_status(
        segments=segments,
        technical_failures=technical_failures,
        hard_conflict_count=hard_conflict_count,
        original_semantic_status=semantic_status,
    )
    editing_status = editing_decision.status
    index = clip_index_json(
        clip_id=clip_id,
        attempt_id=attempt_id,
        source_sha256=str(report_row["source_sha256"]),
        relative_path=str(report_row["relative_path"]),
        original_semantic_status=str(report_row["final_status"]),
        semantic_status=semantic_status,
        editing_status=editing_status,
        segments=segments,
        technical_failures=technical_failures,
        editing_status_reasons=editing_decision.reasons,
    )
    validation_errors = validate_clip_index(index)
    if validation_errors:
        technical_failures.extend(f"index validation: {error}" for error in validation_errors)
        index["technical_failures"] = technical_failures
        index["editing_status"] = "technical_failure"
        editing_status = "technical_failure"
    index_sha = json_sha256(index)
    applied_at = utc_now()
    with connection:
        connection.execute("DELETE FROM native_video_editing_segments WHERE clip_id=? AND attempt_id=?", (clip_id, attempt_id))
        connection.execute(
            """
            DELETE FROM native_video_editing_evidence
            WHERE clip_id=? AND attempt_id=?
            """,
            (clip_id, attempt_id),
        )
        connection.execute("DELETE FROM native_video_editing_policy_applications WHERE clip_id=? AND attempt_id=?", (clip_id, attempt_id))
        connection.execute("UPDATE native_video_editing_indexes SET is_current=0 WHERE clip_id=?", (clip_id,))
        connection.execute(
            """
            INSERT OR REPLACE INTO native_video_editing_indexes(
                clip_id,attempt_id,source_sha256,editing_status,semantic_status,
                editing_policy_version,editing_policy_sha256,index_json,index_sha256,
                is_current,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                clip_id,
                attempt_id,
                report_row["source_sha256"],
                editing_status,
                semantic_status,
                EDITING_POLICY_VERSION,
                editing_policy_sha256(),
                canonical_json(index),
                index_sha,
                1,
                applied_at,
            ),
        )
        for segment in segments:
            connection.execute(
                """
                INSERT INTO native_video_editing_segments(
                    clip_id,attempt_id,segment_index,start_seconds,end_seconds,
                    stable_facts_json,candidate_facts_json,disputed_facts_json,
                    motion_json,lighting_json,quality_json,editor_tags_json,provenance_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    clip_id,
                    attempt_id,
                    int(segment["segment_index"]),
                    float(segment["start_seconds"]),
                    float(segment["end_seconds"]),
                    canonical_json(segment["stable_facts"]),
                    canonical_json(segment["candidate_facts"]),
                    canonical_json(segment["disputed_facts"]),
                    canonical_json(segment["camera_motion"]),
                    canonical_json(segment["lighting"]),
                    canonical_json(segment["quality"]),
                    canonical_json(segment["editor_tags"]),
                    canonical_json(segment["provenance"]),
                ),
            )
        for evidence in evidence_rows:
            connection.execute(
                """
                INSERT OR REPLACE INTO native_video_editing_evidence(
                    evidence_id,clip_id,attempt_id,chunk_id,field_path,
                    value_json,source_kind,
                    source_run_id,confidence,metrics_json,evidence_sha256
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    evidence["evidence_id"],
                    evidence["clip_id"],
                    evidence["attempt_id"],
                    evidence["chunk_id"],
                    evidence["field_path"],
                    evidence["value_json"],
                    evidence["source_kind"],
                    evidence["source_run_id"],
                    evidence["confidence"],
                    evidence["metrics_json"],
                    evidence["evidence_sha256"],
                ),
            )
        run_count_after = _attempt_run_count(connection, attempt_id)
        parsed_hash_after = _current_pointer_parsed_outputs_sha256(connection, list(chunks))
        connection.execute(
            """
            INSERT INTO native_video_editing_policy_applications(
                application_id,clip_id,attempt_id,source_sha256,relative_path,
                editing_policy_version,editing_policy_sha256,
                semantic_status_before,semantic_status_after,editing_status_after,
                model_run_count_before,model_run_count_after,
                parsed_outputs_sha256_before,parsed_outputs_sha256_after,
                source_video_sha256_before,source_video_sha256_after,index_sha256,
                validation_json,application_kind,applied_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                json_sha256(
                    {
                        "clip_id": clip_id,
                        "attempt_id": attempt_id,
                        "policy": editing_policy_sha256(),
                        "index_sha256": index_sha,
                    }
                ),
                clip_id,
                attempt_id,
                report_row["source_sha256"],
                report_row["relative_path"],
                EDITING_POLICY_VERSION,
                editing_policy_sha256(),
                report_row["final_status"],
                semantic_status,
                editing_status,
                run_count_before,
                run_count_after,
                parsed_hash_before,
                parsed_hash_after,
                video_sha_before,
                video_sha_after,
                index_sha,
                canonical_json(
                    {
                        "validation_errors": validation_errors,
                        "technical_failures": technical_failures,
                        "hard_conflict_count": hard_conflict_count,
                    }
                ),
                "cached_v9_editing_index",
                applied_at,
            ),
        )
    return {
        "clip_id": clip_id,
        "attempt_id": attempt_id,
        "relative_path": report_row["relative_path"],
        "original_final_status": report_row["final_status"],
        "semantic_status": semantic_status,
        "editing_status": editing_status,
        "index_sha256": index_sha,
        "segment_count": len(segments),
        "technical_failure_count": len(technical_failures),
        "technical_failures": technical_failures,
        "source_video_sha256_before": video_sha_before,
        "source_video_sha256_after": video_sha_after,
        "source_video_unchanged": (
            video_sha_before is not None
            and video_sha_after is not None
            and video_sha_before == video_sha_after
        ),
        "model_run_count_before": run_count_before,
        "model_run_count_after": run_count_after,
        "parsed_outputs_sha256_before": parsed_hash_before,
        "parsed_outputs_sha256_after": parsed_hash_after,
        "sample_motion": [
            {
                "segment_index": segment["segment_index"],
                "start_seconds": segment["start_seconds"],
                "end_seconds": segment["end_seconds"],
                "camera_motion": segment["camera_motion"],
                "uncertainties": segment["uncertainties"],
            }
            for segment in segments
        ],
        "stable_candidate_disputed": [
            {
                "segment_index": segment["segment_index"],
                "stable_facts": segment["stable_facts"],
                "candidate_facts": segment["candidate_facts"],
                "disputed_facts": segment["disputed_facts"],
            }
            for segment in segments
        ],
    }


def _current_editing_index_exists(connection: sqlite3.Connection, clip_id: str, attempt_id: str) -> bool:
    row = connection.execute(
        """
        SELECT 1
        FROM native_video_editing_indexes i
        JOIN native_video_editing_policy_applications p
          ON p.clip_id=i.clip_id AND p.attempt_id=i.attempt_id
        WHERE i.clip_id=?
          AND i.attempt_id=?
          AND i.is_current=1
          AND i.editing_policy_version=?
          AND i.editing_policy_sha256=?
          AND i.editing_status!='technical_failure'
          AND p.index_sha256=i.index_sha256
          AND p.editing_policy_sha256=i.editing_policy_sha256
          AND p.model_run_count_before=p.model_run_count_after
          AND p.parsed_outputs_sha256_before=p.parsed_outputs_sha256_after
          AND p.source_video_sha256_before IS NOT NULL
          AND p.source_video_sha256_after=i.source_sha256
          AND p.source_video_sha256_before=i.source_sha256
        """,
        (
            clip_id,
            attempt_id,
            EDITING_POLICY_VERSION,
            editing_policy_sha256(),
        ),
    ).fetchone()
    if row is None:
        return False
    expected_chunks = int(
        connection.execute(
            "SELECT COUNT(*) FROM native_video_chunks WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()[0]
    )
    segment_count = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_segments
            WHERE clip_id=? AND attempt_id=?
            """,
            (clip_id, attempt_id),
        ).fetchone()[0]
    )
    covered_chunks = int(
        connection.execute(
            """
            SELECT COUNT(DISTINCT chunk_id)
            FROM native_video_editing_evidence
            WHERE clip_id=? AND attempt_id=?
            """,
            (clip_id, attempt_id),
        ).fetchone()[0]
    )
    return expected_chunks > 0 and segment_count == expected_chunks and covered_chunks == expected_chunks


def _receipt_only_technical_evidence(
    *,
    clip_id: str,
    attempt_id: str,
    chunk_id: str,
) -> tuple[list[Any], dict[str, Any]]:
    try:
        from scripts.native_video_editing_evidence import make_evidence
    except ModuleNotFoundError:
        from native_video_editing_evidence import make_evidence

    motion = {
        "state": "unknown",
        "type": "unknown",
        "direction": "moving_direction_unspecified",
        "speed": "none_or_unknown",
        "confidence": "unknown",
        "metrics": {"decode_video": False},
    }
    lighting = {
        "editing_light": "unknown",
        "confidence": "unknown",
        "metrics": {"decode_video": False},
    }
    quality = {
        "usable": False,
        "confidence": "unknown",
        "metrics": {"decode_video": False},
    }
    evidence = [
        make_evidence(
            clip_id=clip_id,
            attempt_id=attempt_id,
            chunk_id=chunk_id,
            field_path="camera_motion.state",
            value="unknown",
            source_kind="derived_policy",
            confidence="unknown",
            metrics={"decode_video": False},
        )
    ]
    return evidence, {"motion": motion, "lighting": lighting, "quality": quality}


def _current_index_result(
    connection: sqlite3.Connection,
    report_row: sqlite3.Row,
) -> dict[str, Any]:
    row = connection.execute(
        """
        SELECT i.*,p.source_video_sha256_before,p.source_video_sha256_after,
               p.model_run_count_before,p.model_run_count_after,
               p.parsed_outputs_sha256_before,p.parsed_outputs_sha256_after
        FROM native_video_editing_indexes i
        LEFT JOIN native_video_editing_policy_applications p
          ON p.clip_id=i.clip_id AND p.attempt_id=i.attempt_id
        WHERE i.clip_id=? AND i.attempt_id=? AND i.is_current=1
        """,
        (report_row["clip_id"], report_row["attempt_id"]),
    ).fetchone()
    if row is None:
        return {
            "clip_id": report_row["clip_id"],
            "attempt_id": report_row["attempt_id"],
            "relative_path": report_row["relative_path"],
            "original_final_status": report_row["final_status"],
            "semantic_status": "unverified",
            "editing_status": "technical_failure",
            "index_sha256": None,
            "segment_count": 0,
            "technical_failure_count": 1,
            "technical_failures": ["current v9 editing index is missing"],
            "source_video_sha256_before": None,
            "source_video_sha256_after": None,
            "source_video_unchanged": False,
            "model_run_count_before": None,
            "model_run_count_after": None,
            "parsed_outputs_sha256_before": None,
            "parsed_outputs_sha256_after": None,
            "sample_motion": [],
            "stable_candidate_disputed": [],
        }
    try:
        index = strict_json_loads(row["index_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        index = {"segments": [], "technical_failures": ["index_json is invalid"]}
    segments = index.get("segments", [])
    before_sha = row["source_video_sha256_before"]
    after_sha = row["source_video_sha256_after"]
    failures = index.get("technical_failures", [])
    return {
        "clip_id": report_row["clip_id"],
        "attempt_id": report_row["attempt_id"],
        "relative_path": report_row["relative_path"],
        "original_final_status": report_row["final_status"],
        "semantic_status": row["semantic_status"],
        "editing_status": row["editing_status"],
        "index_sha256": row["index_sha256"],
        "segment_count": len(segments),
        "technical_failure_count": len(failures),
        "technical_failures": failures,
        "source_video_sha256_before": before_sha,
        "source_video_sha256_after": after_sha,
        "source_video_unchanged": (
            before_sha is not None
            and after_sha is not None
            and before_sha == after_sha == report_row["source_sha256"]
        ),
        "model_run_count_before": row["model_run_count_before"],
        "model_run_count_after": row["model_run_count_after"],
        "parsed_outputs_sha256_before": row[
            "parsed_outputs_sha256_before"
        ],
        "parsed_outputs_sha256_after": row[
            "parsed_outputs_sha256_after"
        ],
        "sample_motion": [
            {
                "segment_index": segment["segment_index"],
                "start_seconds": segment["start_seconds"],
                "end_seconds": segment["end_seconds"],
                "camera_motion": segment["camera_motion"],
                "uncertainties": segment["uncertainties"],
            }
            for segment in segments
        ],
        "stable_candidate_disputed": [
            {
                "segment_index": segment["segment_index"],
                "stable_facts": segment["stable_facts"],
                "candidate_facts": segment["candidate_facts"],
                "disputed_facts": segment["disputed_facts"],
            }
            for segment in segments
        ],
    }


def _acceptance_snapshot(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    current_report_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM native_video_reports WHERE is_current=1"
        ).fetchone()[0]
    )
    current_index_count = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_indexes
            WHERE is_current=1
            """
        ).fetchone()[0]
    )
    missing_indexes = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_reports r
            LEFT JOIN native_video_editing_indexes i
              ON i.clip_id=r.clip_id
             AND i.attempt_id=r.attempt_id
             AND i.is_current=1
            WHERE r.is_current=1 AND i.clip_id IS NULL
            """
        ).fetchone()[0]
    )
    segment_count = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_segments s
            JOIN native_video_editing_indexes i
              ON i.clip_id=s.clip_id
             AND i.attempt_id=s.attempt_id
             AND i.is_current=1
            """
        ).fetchone()[0]
    )
    expected_segment_count = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_chunks c
            JOIN native_video_reports r ON r.attempt_id=c.attempt_id
            WHERE r.is_current=1
            """
        ).fetchone()[0]
    )
    evidence_errors = _builder_evidence_errors(connection)
    technical_evidence_missing = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_chunks c
            JOIN native_video_reports r ON r.attempt_id=c.attempt_id
            WHERE r.is_current=1
              AND EXISTS (
                SELECT 1
                FROM (
                    SELECT 'optical_flow' AS kind
                    UNION ALL SELECT 'affine_transform'
                    UNION ALL SELECT 'luminance'
                    UNION ALL SELECT 'image_quality'
                ) required
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM native_video_editing_evidence e
                    WHERE e.attempt_id=c.attempt_id
                      AND e.chunk_id=c.chunk_id
                      AND e.source_kind=required.kind
                )
              )
            """
        ).fetchone()[0]
    )
    source_video_sha_errors = int(
        connection.execute(
            """
            SELECT COUNT(*)
            FROM native_video_editing_indexes i
            LEFT JOIN native_video_editing_policy_applications p
              ON p.clip_id=i.clip_id AND p.attempt_id=i.attempt_id
            WHERE i.is_current=1
              AND (
                p.application_id IS NULL
                OR p.source_video_sha256_before IS NULL
                OR p.source_video_sha256_after IS NULL
                OR p.source_video_sha256_before!=i.source_sha256
                OR p.source_video_sha256_after!=i.source_sha256
              )
            """
        ).fetchone()[0]
    )
    return {
        "current_report_count": current_report_count,
        "current_index_count": current_index_count,
        "missing_editing_index_count": missing_indexes,
        "segment_count": segment_count,
        "expected_segment_count": expected_segment_count,
        "segment_count_mismatch": segment_count != expected_segment_count,
        "evidence_sha_mismatch_count": len(evidence_errors),
        "evidence_error_examples": evidence_errors[:10],
        "technical_evidence_missing_chunk_count": (
            technical_evidence_missing
        ),
        "source_video_sha_mismatch_count": source_video_sha_errors,
    }


def _builder_evidence_errors(
    connection: sqlite3.Connection,
) -> list[str]:
    errors: list[str] = []
    rows = connection.execute(
        """
        SELECT e.*,c.attempt_id AS chunk_attempt_id,
               r.run_id AS joined_run_id,r.attempt_id AS run_attempt_id,
               r.chunk_id AS run_chunk_id,r.clip_id AS run_clip_id,
               r.role AS run_role
        FROM native_video_editing_evidence e
        JOIN native_video_editing_indexes i
          ON i.clip_id=e.clip_id
         AND i.attempt_id=e.attempt_id
         AND i.is_current=1
        LEFT JOIN native_video_chunks c ON c.chunk_id=e.chunk_id
        LEFT JOIN native_video_runs r ON r.run_id=e.source_run_id
        ORDER BY e.evidence_id
        """
    ).fetchall()
    expected_roles = {
        "qwen_generator": "generator",
        "gemma_blind_reviewer": "blind_reviewer",
        "gemma_adjudicator": "adjudicator",
    }
    for row in rows:
        try:
            value = strict_json_loads(row["value_json"])
            metrics = strict_json_loads(row["metrics_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append(f"{row['evidence_id']}: invalid evidence JSON")
            continue
        payload = {
            "clip_id": row["clip_id"],
            "attempt_id": row["attempt_id"],
            "chunk_id": row["chunk_id"],
            "field_path": row["field_path"],
            "value": value,
            "source_kind": row["source_kind"],
            "source_run_id": row["source_run_id"],
            "confidence": row["confidence"],
            "metrics": metrics,
        }
        if json_sha256(payload) != row["evidence_sha256"]:
            errors.append(f"{row['evidence_id']}: evidence SHA mismatch")
        expected_id = json_sha256(
            {
                "clip_id": row["clip_id"],
                "attempt_id": row["attempt_id"],
                "chunk_id": row["chunk_id"],
                "field_path": row["field_path"],
                "source_kind": row["source_kind"],
                "source_run_id": row["source_run_id"],
                "evidence_sha256": row["evidence_sha256"],
            }
        )
        if expected_id != row["evidence_id"]:
            errors.append(f"{row['evidence_id']}: evidence ID mismatch")
        if row["chunk_attempt_id"] != row["attempt_id"]:
            errors.append(f"{row['evidence_id']}: chunk attempt mismatch")
        expected_role = expected_roles.get(row["source_kind"])
        if expected_role is not None and (
            row["joined_run_id"] is None
            or row["run_role"] != expected_role
            or row["run_attempt_id"] != row["attempt_id"]
            or row["run_chunk_id"] != row["chunk_id"]
            or row["run_clip_id"] != row["clip_id"]
        ):
            errors.append(f"{row['evidence_id']}: source run mismatch")
        if expected_role is None and row["source_run_id"] is not None:
            errors.append(
                f"{row['evidence_id']}: technical evidence has source run"
            )
    return errors


def _acceptance_summary(
    database: Path,
    source: Path,
    source_sha_before: str,
    source_sha_after: str,
    *,
    copied: bool,
    built: list[dict[str, Any]],
    all_results: list[dict[str, Any]],
    skipped: list[str],
    before_run_count: int,
    after_run_count: int,
    integrity: str,
    foreign_keys: list[Any],
    acceptance_snapshot: dict[str, Any],
) -> dict[str, Any]:
    status_counts: dict[str, int] = {}
    semantic_counts: dict[str, int] = {}
    for item in all_results:
        status_counts[item["editing_status"]] = status_counts.get(item["editing_status"], 0) + 1
        semantic_counts[item["semantic_status"]] = semantic_counts.get(item["semantic_status"], 0) + 1
    return {
        "artifact": "FINAL_V9_EDITING_INDEX_ACCEPTANCE",
        "editing_policy_version": EDITING_POLICY_VERSION,
        "editing_policy_sha256": editing_policy_sha256(),
        "source_database": str(source),
        "source_database_sha256_before": source_sha_before,
        "source_database_sha256_after": source_sha_after,
        "source_database_unchanged": source_sha_before == source_sha_after,
        "v9_database": str(database),
        "v9_database_sha256": sha256_file(database),
        "copied_source_database": copied,
        "sqlite_integrity_check": integrity,
        "foreign_key_error_count": len(foreign_keys),
        "clip_count": acceptance_snapshot["current_report_count"],
        "built_clip_count": len(built),
        "skipped_existing_clip_count": len(skipped),
        "skipped_existing": skipped,
        "segment_count": acceptance_snapshot["segment_count"],
        "expected_segment_count": acceptance_snapshot[
            "expected_segment_count"
        ],
        "editing_status_counts": status_counts,
        "semantic_status_counts": semantic_counts,
        "technical_failure_count": sum(
            int(item["editing_status"] == "technical_failure")
            for item in all_results
        ),
        "missing_editing_index_count": acceptance_snapshot[
            "missing_editing_index_count"
        ],
        "evidence_sha_mismatch_count": acceptance_snapshot[
            "evidence_sha_mismatch_count"
        ],
        "evidence_error_examples": acceptance_snapshot[
            "evidence_error_examples"
        ],
        "technical_evidence_missing_chunk_count": acceptance_snapshot[
            "technical_evidence_missing_chunk_count"
        ],
        "before_run_count": before_run_count,
        "after_run_count": after_run_count,
        "added_model_runs": after_run_count - before_run_count,
        "automatic_verified_count": 0,
        "source_video_sha_mismatch_count": acceptance_snapshot[
            "source_video_sha_mismatch_count"
        ],
        "clip_results": all_results,
        "acceptance_passed": (
            integrity == "ok"
            and not foreign_keys
            and source_sha_before == source_sha_after
            and after_run_count == before_run_count
            and acceptance_snapshot["current_index_count"]
            == acceptance_snapshot["current_report_count"]
            and not acceptance_snapshot["missing_editing_index_count"]
            and not acceptance_snapshot["segment_count_mismatch"]
            and not acceptance_snapshot["evidence_sha_mismatch_count"]
            and not acceptance_snapshot[
                "technical_evidence_missing_chunk_count"
            ]
            and not acceptance_snapshot[
                "source_video_sha_mismatch_count"
            ]
            and not any(
                item["editing_status"] == "technical_failure"
                for item in all_results
            )
        ),
    }


def _write_delivery_json(output_dir: Path, summary: dict[str, Any]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "FINAL_V9_EDITING_INDEX_ACCEPTANCE.json", summary)
    _write_json(
        output_dir / "TEN_VIDEO_STABLE_CANDIDATE_DISPUTED.json",
        [
            {
                "relative_path": item["relative_path"],
                "original_final_status": item["original_final_status"],
                "semantic_status": item["semantic_status"],
                "editing_status": item["editing_status"],
                "segments": item["stable_candidate_disputed"],
            }
            for item in summary["clip_results"]
        ],
    )
    _write_json(
        output_dir / "CHUNK_MOTION_EVIDENCE_32.json",
        [
            {
                "relative_path": item["relative_path"],
                "segment_index": motion["segment_index"],
                "start_seconds": motion["start_seconds"],
                "end_seconds": motion["end_seconds"],
                "camera_motion": motion["camera_motion"],
                "uncertainties": motion["uncertainties"],
            }
            for item in summary["clip_results"]
            for motion in item["sample_motion"]
        ],
    )
    smoke_names = {"DJI_20250118105145_0002_D.MP4", "DJI_20250118150723_0018_D.MP4", "DJI_20250118154031_0037_D.MP4"}
    _write_json(
        output_dir / "THREE_VIDEO_SMOKE.json",
        [item for item in summary["clip_results"] if item["relative_path"] in smoke_names],
    )
    _write_json(
        output_dir / "CLIP_0018_STATIC_MISJUDGE_FIX.json",
        [
            item
            for item in summary["clip_results"]
            if str(item["relative_path"]).endswith("_0018_D.MP4")
        ],
    )


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Closed read-only v8 source database")
    parser.add_argument("--output-database", required=True, help="v9 SQLite copy to create")
    parser.add_argument("--output-dir", help="Directory for v9 delivery JSON files")
    parser.add_argument("--source-root-override", help="Override source_roots.host_root_path")
    parser.add_argument("--resume", action="store_true", help="Only build missing current indexes in an existing v9 copy")
    parser.add_argument("--output-json", help="Write acceptance summary JSON to this file")
    args = parser.parse_args()
    summary = build_editing_index_copy(
        args.database,
        args.output_database,
        source_root_override=args.source_root_override,
        resume=args.resume,
        decode_video=True,
        output_dir=args.output_dir,
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.output_json:
        Path(args.output_json).expanduser().resolve().write_text(text + "\n", encoding="utf-8")
    return 0 if summary["acceptance_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
