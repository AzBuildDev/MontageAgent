"""Mac-only editorial policy; never rewrites Windows inference or index state."""
from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any

POLICY_FILE = "config/semantic-acceptance.json"


def load_semantic_policy(workspace: Path) -> dict[str, Any] | None:
    path = workspace / POLICY_FILE
    if not path.is_file():
        return None
    policy = json.loads(path.read_text(encoding="utf-8"))
    if (policy.get("format") != "mac-semantic-acceptance-1"
            or policy.get("mode") != "accept_existing_prefer_qwen4b"
            or not policy.get("authorization_note")):
        raise ValueError("invalid Mac semantic acceptance policy")
    return policy


def segment_semantics(database: Path, clip_id: str, attempt_id: str,
                      segment_index: int) -> dict[str, Any]:
    """Prefer a real Qwen 4B run; otherwise accept the existing segment report.

    This is an editorial projection, not a new inference, verification status,
    human conflict adjudication, or a change to the frozen retrieval protocol.
    """
    try:
        from scripts.retrieval_v2_semantic_readback import _open_immutable
    except ModuleNotFoundError:
        from retrieval_v2_semantic_readback import _open_immutable
    with closing(_open_immutable(database)) as connection:
        runs = connection.execute(
            """SELECT r.run_id, r.role, r.model_id, r.model_revision, r.parsed_output_json
               FROM native_video_chunks c JOIN native_video_runs r
                 ON r.run_id IN (c.generator_run_id,c.reviewer_run_id,c.adjudicator_run_id)
               WHERE c.clip_id=? AND c.attempt_id=? AND c.chunk_index=?
               ORDER BY CASE r.role WHEN 'generator' THEN 0 WHEN 'adjudicator' THEN 1 ELSE 2 END""",
            (clip_id, attempt_id, segment_index),
        ).fetchall()
        models = [{key: row[key] for key in ("run_id", "role", "model_id", "model_revision")}
                  for row in runs]
        for row in runs:
            model = row["model_id"].lower()
            if "qwen" in model and re.search(r"(?:^|[-/])4b(?:$|[-/])", model):
                return {"status": "accepted_qwen4b", "selected_model": row["model_id"],
                        "selected_run_id": row["run_id"], "available_models": models,
                        "report": json.loads(row["parsed_output_json"]),
                        "new_inference": False}
        row = connection.execute(
            """SELECT segment_json FROM native_video_segments
               WHERE clip_id=? AND attempt_id=? AND segment_index=?""",
            (clip_id, attempt_id, segment_index),
        ).fetchone()
        if row is None:
            raise ValueError("current segment semantics are missing")
        return {"status": "accepted_existing_qwen4b_unavailable", "selected_model": None,
                "selected_run_id": None, "available_models": models,
                "report": json.loads(row["segment_json"]), "new_inference": False}
