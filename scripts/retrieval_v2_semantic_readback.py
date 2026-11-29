"""Lightweight immutable semantic readback; no numerical/model runtime imports."""
from __future__ import annotations
from pathlib import Path
import sqlite3
from typing import Any
try:
    from scripts.native_video_retrieval_v2 import RetrievalV2DeliveryError
except ModuleNotFoundError:
    from native_video_retrieval_v2 import RetrievalV2DeliveryError


class RetrievalV2SearchError(RetrievalV2DeliveryError):
    """A v2 search/readback identity or read-only invariant failed."""


def _open_immutable(path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=30,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection
    except sqlite3.Error as exc:
        raise RetrievalV2SearchError("v2 database could not be opened read-only") from exc


def _segment_conflicts(
    connection: sqlite3.Connection,
    *,
    clip_id: str,
    attempt_id: str,
    segment_index: int,
    expected_count: int,
) -> list[dict[str, Any]]:
    """Return the exact persisted hard/soft disagreements for one segment.

    Retrieval v2 keeps conflict detail in SQLite while the frozen external
    contract carries only its count and adjudication reasons.  The search
    projection may expose that already-validated detail for review, but it
    must bind through the segment's canonical chunk and match the contract
    count exactly.
    """
    try:
        chunk = connection.execute(
            """
            SELECT chunk_id
            FROM native_video_chunks
            WHERE clip_id=? AND attempt_id=? AND chunk_index=?
            """,
            (clip_id, attempt_id, segment_index),
        ).fetchone()
        if chunk is None:
            raise RetrievalV2SearchError("v2 conflict segment chunk is missing")
        rows = connection.execute(
            """
            SELECT conflict_index, kind, field, detail
            FROM native_video_conflicts
            WHERE clip_id=? AND attempt_id=? AND chunk_id=?
              AND kind IN ('hard', 'soft')
            ORDER BY conflict_index
            """,
            (clip_id, attempt_id, str(chunk["chunk_id"])),
        ).fetchall()
    except sqlite3.Error as exc:
        raise RetrievalV2SearchError("v2 conflict detail query failed") from exc
    conflicts = [
        {
            "conflict_index": int(row["conflict_index"]),
            "kind": str(row["kind"]),
            "field": str(row["field"]),
            "detail": str(row["detail"]),
        }
        for row in rows
    ]
    if any(
        row["kind"] not in {"hard", "soft"}
        or row["conflict_index"] < 0
        or not row["field"]
        or not row["detail"]
        for row in conflicts
    ):
        raise RetrievalV2SearchError("v2 persisted conflict detail is invalid")
    if len(conflicts) != expected_count:
        raise RetrievalV2SearchError(
            "v2 persisted conflict count does not match validated coverage"
        )
    return conflicts

