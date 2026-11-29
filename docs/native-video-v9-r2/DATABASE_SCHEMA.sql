-- Native Video v9-r2 schema exported from the accepted read-only database.
-- This file contains DDL only and no media or semantic row data.

-- table: native_video_attempts
CREATE TABLE native_video_attempts (
    attempt_id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    source_size INTEGER NOT NULL,
    source_duration REAL NOT NULL,
    relative_path TEXT NOT NULL,
    source_root_id TEXT NOT NULL,
    segment_policy TEXT NOT NULL,
    segment_plan_json TEXT NOT NULL,
    segment_plan_sha256 TEXT NOT NULL,
    fps REAL NOT NULL,
    max_tokens INTEGER NOT NULL,
    temperature REAL NOT NULL,
    thinking_mode TEXT NOT NULL,
    backend_entrypoint TEXT NOT NULL,
    backend_version TEXT NOT NULL,
    python_version TEXT NOT NULL,
    primary_model_id TEXT NOT NULL,
    primary_model_revision TEXT NOT NULL,
    review_model_id TEXT NOT NULL,
    review_model_revision TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    schema_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    current_generator_run_id TEXT,
    current_reviewer_run_id TEXT,
    current_adjudicator_run_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    error_json TEXT,
    FOREIGN KEY(source_root_id) REFERENCES source_roots(source_root_id)
);

-- table: native_video_chunks
CREATE TABLE native_video_chunks (
    chunk_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    clip_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    start_seconds REAL NOT NULL,
    end_seconds REAL NOT NULL,
    overlap_before_seconds REAL NOT NULL,
    overlap_after_seconds REAL NOT NULL,
    plan_json TEXT NOT NULL,
    plan_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    generator_run_id TEXT,
    reviewer_run_id TEXT,
    adjudicator_run_id TEXT,
    error_json TEXT,
    UNIQUE(attempt_id, chunk_index),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_conflicts
CREATE TABLE native_video_conflicts (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    chunk_id TEXT,
    conflict_index INTEGER NOT NULL,
    kind TEXT NOT NULL,
    field TEXT NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id, conflict_index),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_editing_evidence
CREATE TABLE native_video_editing_evidence (
    evidence_id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    chunk_id TEXT,
    field_path TEXT NOT NULL,
    value_json TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('qwen_generator','gemma_blind_reviewer','gemma_adjudicator','optical_flow','affine_transform','luminance','image_quality','derived_policy')),
    source_run_id TEXT,
    confidence TEXT NOT NULL CHECK (confidence IN ('high','medium','low','unknown')),
    metrics_json TEXT NOT NULL,
    evidence_sha256 TEXT NOT NULL,
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id),
    FOREIGN KEY(chunk_id) REFERENCES native_video_chunks(chunk_id),
    FOREIGN KEY(source_run_id) REFERENCES native_video_runs(run_id)
);

-- table: native_video_editing_indexes
CREATE TABLE native_video_editing_indexes (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    editing_status TEXT NOT NULL CHECK (editing_status IN ('index_ready','index_limited','technical_failure')),
    semantic_status TEXT NOT NULL CHECK (semantic_status IN ('unverified','machine_reviewed','needs_review','rejected_machine_conflict','verified')),
    editing_policy_version TEXT NOT NULL,
    editing_policy_sha256 TEXT NOT NULL,
    index_json TEXT NOT NULL,
    index_sha256 TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_editing_policy_applications
CREATE TABLE native_video_editing_policy_applications (
    application_id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    editing_policy_version TEXT NOT NULL,
    editing_policy_sha256 TEXT NOT NULL,
    semantic_status_before TEXT NOT NULL,
    semantic_status_after TEXT NOT NULL,
    editing_status_after TEXT NOT NULL,
    model_run_count_before INTEGER NOT NULL,
    model_run_count_after INTEGER NOT NULL,
    parsed_outputs_sha256_before TEXT NOT NULL,
    parsed_outputs_sha256_after TEXT NOT NULL,
    source_video_sha256_before TEXT,
    source_video_sha256_after TEXT,
    index_sha256 TEXT NOT NULL,
    validation_json TEXT NOT NULL,
    application_kind TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_editing_segments
CREATE TABLE native_video_editing_segments (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    start_seconds REAL NOT NULL,
    end_seconds REAL NOT NULL,
    stable_facts_json TEXT NOT NULL,
    candidate_facts_json TEXT NOT NULL,
    disputed_facts_json TEXT NOT NULL,
    motion_json TEXT NOT NULL,
    lighting_json TEXT NOT NULL,
    quality_json TEXT NOT NULL,
    editor_tags_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id, segment_index),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_policy_applications
CREATE TABLE native_video_policy_applications (
    application_id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    review_policy_sha256 TEXT NOT NULL,
    contract_schema_version TEXT NOT NULL,
    conflict_policy_version TEXT NOT NULL,
    generation_prompt_sha256 TEXT NOT NULL,
    generation_schema_sha256 TEXT NOT NULL,
    status_before TEXT,
    status_after TEXT NOT NULL,
    model_run_count_before INTEGER NOT NULL,
    model_run_count_after INTEGER NOT NULL,
    parsed_outputs_sha256_before TEXT NOT NULL,
    parsed_outputs_sha256_after TEXT NOT NULL,
    validation_json TEXT NOT NULL,
    application_kind TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_reports
CREATE TABLE native_video_reports (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    generator_run_id TEXT,
    reviewer_run_id TEXT,
    adjudication_run_id TEXT,
    final_status TEXT NOT NULL CHECK (final_status IN ('unverified','machine_reviewed','needs_review','rejected_machine_conflict','verified')),
    final_report_json TEXT,
    review_policy_sha256 TEXT,
    is_current INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: native_video_runs
CREATE TABLE native_video_runs (
    run_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    chunk_id TEXT,
    clip_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('generator','blind_reviewer','adjudicator')),
    source_sha256 TEXT NOT NULL,
    source_size INTEGER NOT NULL,
    source_duration REAL NOT NULL,
    relative_path TEXT NOT NULL,
    source_root_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    backend_name TEXT NOT NULL,
    backend_entrypoint TEXT NOT NULL,
    backend_version TEXT NOT NULL,
    python_version TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    schema_sha256 TEXT NOT NULL,
    segment_plan_sha256 TEXT NOT NULL,
    runtime_config_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    wall_time_ms INTEGER NOT NULL,
    raw_output_json TEXT NOT NULL,
    parsed_output_json TEXT,
    sample_count INTEGER,
    sample_times_json TEXT,
    sample_fps REAL,
    sample_plan_sha256 TEXT,
    sample_width INTEGER,
    sample_height INTEGER,
    sample_pixels_sha256 TEXT,
    status TEXT NOT NULL,
    error_json TEXT, decode_ms INTEGER, preprocess_ms INTEGER, generate_ms INTEGER, output_tokens INTEGER, peak_vram_mb REAL, gpu_utilization_percent REAL, model_load_count INTEGER,
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id),
    FOREIGN KEY(chunk_id) REFERENCES native_video_chunks(chunk_id)
);

-- table: native_video_segments
CREATE TABLE native_video_segments (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    start_seconds REAL NOT NULL,
    end_seconds REAL NOT NULL,
    segment_json TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id, segment_index),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);

-- table: schema_migrations
CREATE TABLE schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- table: source_roots
CREATE TABLE source_roots (
    source_root_id TEXT PRIMARY KEY,
    logical_name TEXT NOT NULL UNIQUE,
    host_root_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- index: native_video_editing_evidence_one_source_field
CREATE UNIQUE INDEX native_video_editing_evidence_one_source_field
        ON native_video_editing_evidence(
            attempt_id,
            chunk_id,
            field_path,
            source_kind,
            COALESCE(source_run_id,'')
        );

-- index: native_video_editing_indexes_one_current_per_clip
CREATE UNIQUE INDEX native_video_editing_indexes_one_current_per_clip
ON native_video_editing_indexes(clip_id)
WHERE is_current=1;

-- index: native_video_reports_one_current_per_clip
CREATE UNIQUE INDEX native_video_reports_one_current_per_clip
        ON native_video_reports(clip_id)
        WHERE is_current=1;

-- view: native_video_current_reports
CREATE VIEW native_video_current_reports AS
    SELECT * FROM native_video_reports WHERE is_current=1;
