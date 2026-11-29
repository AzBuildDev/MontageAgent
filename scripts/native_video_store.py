"""SQLite schema and additive migration helpers for native-video v8."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3


NATIVE_VIDEO_SCHEMA_VERSION = "native-video-v9-editing-index-2-evidence-bound"


SCHEMA_SQL = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_roots (
    source_root_id TEXT PRIMARY KEY,
    logical_name TEXT NOT NULL UNIQUE,
    host_root_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS native_video_attempts (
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
CREATE TABLE IF NOT EXISTS native_video_chunks (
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
CREATE TABLE IF NOT EXISTS native_video_runs (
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
    decode_ms INTEGER,
    preprocess_ms INTEGER,
    generate_ms INTEGER,
    output_tokens INTEGER,
    peak_vram_mb REAL,
    gpu_utilization_percent REAL,
    model_load_count INTEGER,
    status TEXT NOT NULL,
    error_json TEXT,
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id),
    FOREIGN KEY(chunk_id) REFERENCES native_video_chunks(chunk_id)
);
CREATE TABLE IF NOT EXISTS native_video_reports (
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
CREATE TABLE IF NOT EXISTS native_video_segments (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    segment_index INTEGER NOT NULL,
    start_seconds REAL NOT NULL,
    end_seconds REAL NOT NULL,
    segment_json TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id, segment_index),
    FOREIGN KEY(attempt_id) REFERENCES native_video_attempts(attempt_id)
);
CREATE TABLE IF NOT EXISTS native_video_conflicts (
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
CREATE TABLE IF NOT EXISTS native_video_policy_applications (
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
CREATE VIEW IF NOT EXISTS native_video_current_reports AS
    SELECT * FROM native_video_reports WHERE is_current=1;
CREATE TABLE IF NOT EXISTS native_video_editing_indexes (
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
CREATE TABLE IF NOT EXISTS native_video_editing_segments (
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
CREATE TABLE IF NOT EXISTS native_video_editing_evidence (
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
CREATE TABLE IF NOT EXISTS native_video_editing_policy_applications (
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
CREATE UNIQUE INDEX IF NOT EXISTS
    native_video_editing_indexes_one_current_per_clip
ON native_video_editing_indexes(clip_id)
WHERE is_current=1;
"""


def create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA_SQL)
    _ensure_sample_receipt_columns(connection)
    _ensure_performance_columns(connection)
    _ensure_report_policy_column(connection)
    _ensure_policy_application_table(connection)
    _ensure_current_report_index(connection)
    _ensure_editing_index_tables(connection)
    connection.execute(
        """
        INSERT OR IGNORE INTO schema_migrations(migration_id,applied_at)
        VALUES(?,?)
        """,
        (
            NATIVE_VIDEO_SCHEMA_VERSION,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    connection.execute("PRAGMA user_version=1")


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _ensure_sample_receipt_columns(connection: sqlite3.Connection) -> None:
    """Keep an existing isolated v7 database readable after the receipt upgrade."""
    columns = _columns(connection, "native_video_runs")
    additions = {
        "sample_count": "INTEGER",
        "sample_times_json": "TEXT",
        "sample_fps": "REAL",
        "sample_plan_sha256": "TEXT",
        "sample_width": "INTEGER",
        "sample_height": "INTEGER",
        "sample_pixels_sha256": "TEXT",
    }
    for name, declaration in additions.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE native_video_runs ADD COLUMN {name} {declaration}")


def _ensure_performance_columns(connection: sqlite3.Connection) -> None:
    columns = _columns(connection, "native_video_runs")
    additions = {
        "decode_ms": "INTEGER",
        "preprocess_ms": "INTEGER",
        "generate_ms": "INTEGER",
        "output_tokens": "INTEGER",
        "peak_vram_mb": "REAL",
        "gpu_utilization_percent": "REAL",
        "model_load_count": "INTEGER",
    }
    for name, declaration in additions.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE native_video_runs ADD COLUMN {name} {declaration}")


def _ensure_report_policy_column(connection: sqlite3.Connection) -> None:
    columns = _columns(connection, "native_video_reports")
    if "review_policy_sha256" not in columns:
        connection.execute("ALTER TABLE native_video_reports ADD COLUMN review_policy_sha256 TEXT")


def _ensure_policy_application_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS native_video_policy_applications (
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
        )
        """
    )


def _ensure_current_report_index(connection: sqlite3.Connection) -> None:
    duplicate = connection.execute(
        """
        SELECT clip_id,COUNT(*)
        FROM native_video_reports
        WHERE is_current=1
        GROUP BY clip_id
        HAVING COUNT(*)>1
        LIMIT 1
        """
    ).fetchone()
    if duplicate is not None:
        raise sqlite3.IntegrityError(
            "cannot enforce one current report per clip: "
            f"clip_id={duplicate[0]!r} has {duplicate[1]} current rows"
        )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS
            native_video_reports_one_current_per_clip
        ON native_video_reports(clip_id)
        WHERE is_current=1
        """
    )


def _ensure_editing_index_tables(connection: sqlite3.Connection) -> None:
    for statement in SCHEMA_SQL.split(";"):
        statement = statement.strip()
        if (
            statement.startswith("CREATE TABLE IF NOT EXISTS native_video_editing_")
            or statement.startswith("CREATE UNIQUE INDEX IF NOT EXISTS\n    native_video_editing_")
        ):
            connection.execute(statement)
    evidence_sql_row = connection.execute(
        """
        SELECT sql
        FROM sqlite_master
        WHERE type='table' AND name='native_video_editing_evidence'
        """
    ).fetchone()
    evidence_sql = str(evidence_sql_row[0] or "") if evidence_sql_row else ""
    evidence_columns = _columns(connection, "native_video_editing_evidence")
    if (
        "attempt_id" not in evidence_columns
        or "image_quality" not in evidence_sql
        or "REFERENCES native_video_runs" not in evidence_sql
    ):
        _rebuild_editing_evidence_table(connection)
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS
            native_video_editing_evidence_one_source_field
        ON native_video_editing_evidence(
            attempt_id,
            chunk_id,
            field_path,
            source_kind,
            COALESCE(source_run_id,'')
        )
        """
    )


def _rebuild_editing_evidence_table(
    connection: sqlite3.Connection,
) -> None:
    connection.execute(
        "ALTER TABLE native_video_editing_evidence "
        "RENAME TO native_video_editing_evidence_v1"
    )
    connection.execute(
        """
        CREATE TABLE native_video_editing_evidence (
            evidence_id TEXT PRIMARY KEY,
            clip_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            chunk_id TEXT,
            field_path TEXT NOT NULL,
            value_json TEXT NOT NULL,
            source_kind TEXT NOT NULL CHECK (
                source_kind IN (
                    'qwen_generator','gemma_blind_reviewer',
                    'gemma_adjudicator','optical_flow',
                    'affine_transform','luminance',
                    'image_quality','derived_policy'
                )
            ),
            source_run_id TEXT,
            confidence TEXT NOT NULL CHECK (
                confidence IN ('high','medium','low','unknown')
            ),
            metrics_json TEXT NOT NULL,
            evidence_sha256 TEXT NOT NULL,
            FOREIGN KEY(attempt_id)
                REFERENCES native_video_attempts(attempt_id),
            FOREIGN KEY(chunk_id)
                REFERENCES native_video_chunks(chunk_id),
            FOREIGN KEY(source_run_id)
                REFERENCES native_video_runs(run_id)
        )
        """
    )
    old_columns = _columns(
        connection,
        "native_video_editing_evidence_v1",
    )
    attempt_expression = (
        "e.attempt_id"
        if "attempt_id" in old_columns
        else "c.attempt_id"
    )
    connection.execute(
        f"""
        INSERT INTO native_video_editing_evidence(
            evidence_id,clip_id,attempt_id,chunk_id,field_path,value_json,
            source_kind,source_run_id,confidence,metrics_json,evidence_sha256
        )
        SELECT
            e.evidence_id,e.clip_id,{attempt_expression},e.chunk_id,
            e.field_path,e.value_json,
            CASE
                WHEN e.field_path='quality.usable'
                 AND e.source_kind='luminance'
                THEN 'image_quality'
                ELSE e.source_kind
            END,
            e.source_run_id,e.confidence,e.metrics_json,e.evidence_sha256
        FROM native_video_editing_evidence_v1 e
        LEFT JOIN native_video_chunks c ON c.chunk_id=e.chunk_id
        LEFT JOIN native_video_runs r ON r.run_id=e.source_run_id
        WHERE {attempt_expression} IS NOT NULL
          AND (e.source_run_id IS NULL OR r.run_id IS NOT NULL)
        """
    )
    connection.execute(
        "DROP TABLE native_video_editing_evidence_v1"
    )


def migrate_additive(connection: sqlite3.Connection, *, applied_at: str) -> list[str]:
    """Add v7 tables to a copied v4/v5 database, preserving every v6 object."""
    applied: list[str] = []
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in SCHEMA_SQL.split(";"):
            statement = statement.strip()
            if statement:
                connection.execute(statement)
        _ensure_sample_receipt_columns(connection)
        _ensure_performance_columns(connection)
        _ensure_report_policy_column(connection)
        _ensure_policy_application_table(connection)
        _ensure_current_report_index(connection)
        _ensure_editing_index_tables(connection)
        migration_id = NATIVE_VIDEO_SCHEMA_VERSION
        before = connection.execute("SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)).fetchone()
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(migration_id, applied_at) VALUES (?, ?)",
            (migration_id, applied_at),
        )
        if before is None:
            applied.append(migration_id)
        connection.execute("PRAGMA user_version=1")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return applied


def table_names(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
