"""Complete synthetic v9-r2 SQLite fixture for phase-16 contract tests."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

SHA = lambda letter: letter * 64


def _fact(evidence_id: str, field: str, value: Any, usable: bool = True) -> dict[str, Any]:
    return {"confidence": "high", "contradictions": [], "evidence_ids": [evidence_id], "evidence_sha256": SHA("a"), "field": field, "support": ["synthetic"], "usable_for_auto_edit": usable, "value": value}


def build_database(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript("""
      CREATE TABLE native_video_attempts (attempt_id TEXT, clip_id TEXT, source_sha256 TEXT, source_size INTEGER, source_duration REAL, relative_path TEXT, source_root_id TEXT, segment_policy TEXT, segment_plan_json TEXT, segment_plan_sha256 TEXT, fps REAL, max_tokens INTEGER, temperature REAL, thinking_mode TEXT, backend_entrypoint TEXT, backend_version TEXT, python_version TEXT, primary_model_id TEXT, primary_model_revision TEXT, review_model_id TEXT, review_model_revision TEXT, prompt_sha256 TEXT, schema_sha256 TEXT, status TEXT, current_generator_run_id TEXT, current_reviewer_run_id TEXT, current_adjudicator_run_id TEXT, created_at TEXT, updated_at TEXT, finished_at TEXT, error_json TEXT);
      CREATE TABLE native_video_runs (run_id TEXT, attempt_id TEXT, chunk_id TEXT, clip_id TEXT, role TEXT, source_sha256 TEXT, source_size INTEGER, source_duration REAL, relative_path TEXT, source_root_id TEXT, model_id TEXT, model_revision TEXT, backend_name TEXT, backend_entrypoint TEXT, backend_version TEXT, python_version TEXT, prompt_sha256 TEXT, schema_sha256 TEXT, segment_plan_sha256 TEXT, runtime_config_json TEXT, started_at TEXT, finished_at TEXT, wall_time_ms INTEGER, raw_output_json TEXT, parsed_output_json TEXT, sample_count INTEGER, sample_times_json TEXT, sample_fps REAL, sample_plan_sha256 TEXT, sample_width INTEGER, sample_height INTEGER, sample_pixels_sha256 TEXT, status TEXT, error_json TEXT, decode_ms INTEGER, preprocess_ms INTEGER, generate_ms INTEGER, output_tokens INTEGER, peak_vram_mb REAL, gpu_utilization_percent REAL, model_load_count INTEGER);
      CREATE TABLE native_video_editing_policy_applications (application_id TEXT, clip_id TEXT, attempt_id TEXT, source_sha256 TEXT, relative_path TEXT, editing_policy_version TEXT, editing_policy_sha256 TEXT, semantic_status_before TEXT, semantic_status_after TEXT, editing_status_after TEXT, model_run_count_before INTEGER, model_run_count_after INTEGER, parsed_outputs_sha256_before TEXT, parsed_outputs_sha256_after TEXT, source_video_sha256_before TEXT, source_video_sha256_after TEXT, index_sha256 TEXT, validation_json TEXT, application_kind TEXT, applied_at TEXT);
      CREATE TABLE native_video_editing_indexes (clip_id TEXT, attempt_id TEXT, source_sha256 TEXT, editing_status TEXT, semantic_status TEXT, editing_policy_version TEXT, editing_policy_sha256 TEXT, index_json TEXT, index_sha256 TEXT, is_current INTEGER, created_at TEXT);
      CREATE TABLE native_video_editing_segments (clip_id TEXT, attempt_id TEXT, segment_index INTEGER, start_seconds REAL, end_seconds REAL, stable_facts_json TEXT, candidate_facts_json TEXT, disputed_facts_json TEXT, motion_json TEXT, lighting_json TEXT, quality_json TEXT, editor_tags_json TEXT, provenance_json TEXT);
      CREATE TABLE native_video_editing_evidence (evidence_id TEXT, clip_id TEXT, attempt_id TEXT, chunk_id TEXT, field_path TEXT, value_json TEXT, source_kind TEXT, source_run_id TEXT, confidence TEXT, metrics_json TEXT, evidence_sha256 TEXT);
    """)
    clip_id, attempt_id, source_sha, policy_sha = "clip-synthetic", "attempt-synthetic", SHA("b"), SHA("c")
    segments = []
    evidence = []
    for index, (start, context, scale, edit_light) in enumerate(((0.0, "outdoor", "wide", "daylight"), (8.0, "indoor", "close", "tungsten"))):
        chunk_id = f"chunk-{index}"
        evidence_id = f"evidence-{index}"
        fact = _fact(evidence_id, "environment.context", context)
        scale_fact = _fact(f"scale-{index}", "composition.shot_scale", scale)
        light_fact = _fact(f"light-{index}", "lighting.editing_light", edit_light)
        stable = [fact, scale_fact, light_fact]
        candidate = [_fact(f"candidate-{index}", "subject.category", "person", False)]
        disputed = [_fact(f"disputed-{index}", "camera_motion.state", "moving", False)]
        provenance = {"attempt_id": attempt_id, "chunk_id": chunk_id, "editing_policy_version": "synthetic-v1", "editing_policy_sha256": policy_sha, "run_ids": {"generator": f"run-{index}"}}
        segment = {"segment_index": index, "start_seconds": start, "end_seconds": start + 10, "stable_facts": stable, "candidate_facts": candidate, "disputed_facts": disputed, "motion": {"state": "moving"}, "lighting": {"editing_light": "daylight"}, "quality": {"usable": True}, "tags": [context, "wide"], "provenance": provenance}
        segments.append(segment)
        for item, source_kind in ((fact, "stable_fact"), (scale_fact, "stable_fact"), (light_fact, "stable_fact"), (candidate[0], "candidate_fact"), (disputed[0], "disputed_fact")):
            eid = item["evidence_ids"][0]
            evidence.append((eid, chunk_id, item["field"], item["value"], source_kind))
    index_json = {"attempt_id": attempt_id, "clip_id": clip_id, "editing_policy_sha256": policy_sha, "editing_policy_version": "synthetic-v1", "editing_status": "index_ready", "relative_path": "synthetic.mp4", "source_sha256": source_sha, "segments": segments}
    connection.execute("INSERT INTO native_video_editing_indexes VALUES (?,?,?,?,?,?,?,?,?,?,?)", (clip_id, attempt_id, source_sha, "index_ready", "ready", "synthetic-v1", policy_sha, json.dumps(index_json, sort_keys=True), SHA("d"), 1, "2026-01-01"))
    attempt_values = (attempt_id, clip_id, source_sha, 100, 20, "synthetic.mp4", "root", "synthetic", "{}", SHA("e"), 30, 1, 0, "off", "synthetic", "1", "3", "model", "1", "review", "1", SHA("f"), SHA("1"), "complete", None, None, None, "now", "now", "now", None)
    connection.execute(f"INSERT INTO native_video_attempts VALUES ({','.join('?' for _ in attempt_values)})", attempt_values)
    for segment in segments:
        connection.execute("INSERT INTO native_video_editing_segments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (clip_id, attempt_id, segment["segment_index"], segment["start_seconds"], segment["end_seconds"], json.dumps(segment["stable_facts"]), json.dumps(segment["candidate_facts"]), json.dumps(segment["disputed_facts"]), json.dumps(segment["motion"]), json.dumps(segment["lighting"]), json.dumps(segment["quality"]), json.dumps(segment["tags"]), json.dumps(segment["provenance"])))
    for eid, chunk, field, value, source_kind in evidence:
        connection.execute("INSERT INTO native_video_editing_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?)", (eid, clip_id, attempt_id, chunk, field, json.dumps(value), source_kind, "run-0", "high", json.dumps({"sample_receipt": {"sample_plan_sha256": SHA("2"), "sample_count": 2}}), SHA("a")))
    connection.commit(); connection.close(); return path
