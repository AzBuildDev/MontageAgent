-- Frozen additive schema for Native Video v9-r2 Retrieval v1.
-- Contract version: native-video-retrieval-contract-1
--
-- This DDL is applied only to a closed copy of an accepted v9-r2 database.
-- It must never be executed against the accepted source database in place.

PRAGMA foreign_keys=ON;

CREATE TABLE native_video_retrieval_models (
    model_key TEXT PRIMARY KEY
        CHECK(length(model_key)=64 AND model_key NOT GLOB '*[^0-9a-f]*'),
    model_id TEXT NOT NULL CHECK(length(model_id)>0),
    model_revision TEXT NOT NULL CHECK(length(model_revision)>0),
    processor_sha256 TEXT NOT NULL
        CHECK(length(processor_sha256)=64 AND processor_sha256 NOT GLOB '*[^0-9a-f]*'),
    embedding_dim INTEGER NOT NULL CHECK(embedding_dim>0),
    dtype TEXT NOT NULL CHECK(dtype='float16-le'),
    pooling TEXT NOT NULL CHECK(pooling='frame_l2_mean_then_l2'),
    l2_normalized INTEGER NOT NULL CHECK(l2_normalized=1),
    language_profile TEXT NOT NULL CHECK(language_profile='zh-en'),
    similarity TEXT NOT NULL CHECK(similarity='cosine'),
    contract_json TEXT NOT NULL CHECK(json_valid(contract_json)),
    contract_sha256 TEXT NOT NULL
        CHECK(length(contract_sha256)=64 AND contract_sha256 NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL,
    CHECK(model_key=contract_sha256)
);

CREATE TABLE native_video_retrieval_builds (
    build_id TEXT PRIMARY KEY CHECK(length(build_id)>0),
    contract_version TEXT NOT NULL
        CHECK(contract_version='native-video-retrieval-contract-1'),
    source_database_sha256_before TEXT NOT NULL
        CHECK(length(source_database_sha256_before)=64 AND source_database_sha256_before NOT GLOB '*[^0-9a-f]*'),
    source_database_sha256_after TEXT NOT NULL
        CHECK(length(source_database_sha256_after)=64 AND source_database_sha256_after NOT GLOB '*[^0-9a-f]*'),
    base_content_sha256_before TEXT NOT NULL
        CHECK(length(base_content_sha256_before)=64 AND base_content_sha256_before NOT GLOB '*[^0-9a-f]*'),
    base_content_sha256_after TEXT NOT NULL
        CHECK(length(base_content_sha256_after)=64 AND base_content_sha256_after NOT GLOB '*[^0-9a-f]*'),
    model_key TEXT NOT NULL,
    model_contract_sha256 TEXT NOT NULL
        CHECK(length(model_contract_sha256)=64 AND model_contract_sha256 NOT GLOB '*[^0-9a-f]*'),
    expected_segment_count INTEGER NOT NULL CHECK(expected_segment_count>=0),
    embedded_segment_count INTEGER NOT NULL CHECK(embedded_segment_count>=0),
    failed_segment_count INTEGER NOT NULL CHECK(failed_segment_count>=0),
    model_run_count_before INTEGER NOT NULL CHECK(model_run_count_before>=0),
    model_run_count_after INTEGER NOT NULL CHECK(model_run_count_after>=0),
    parsed_outputs_sha256_before TEXT NOT NULL
        CHECK(length(parsed_outputs_sha256_before)=64 AND parsed_outputs_sha256_before NOT GLOB '*[^0-9a-f]*'),
    parsed_outputs_sha256_after TEXT NOT NULL
        CHECK(length(parsed_outputs_sha256_after)=64 AND parsed_outputs_sha256_after NOT GLOB '*[^0-9a-f]*'),
    validation_json TEXT NOT NULL CHECK(json_valid(validation_json)),
    status TEXT NOT NULL CHECK(status IN ('building','accepted','failed')),
    receipt_sha256 TEXT
        CHECK(receipt_sha256 IS NULL OR (length(receipt_sha256)=64 AND receipt_sha256 NOT GLOB '*[^0-9a-f]*')),
    created_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY(model_key) REFERENCES native_video_retrieval_models(model_key),
    CHECK(model_key=model_contract_sha256),
    CHECK(status='building' OR (receipt_sha256 IS NOT NULL AND finished_at IS NOT NULL)),
    CHECK(
        status!='accepted' OR (
            source_database_sha256_before=source_database_sha256_after
            AND base_content_sha256_before=base_content_sha256_after
            AND expected_segment_count=embedded_segment_count
            AND failed_segment_count=0
            AND model_run_count_before=model_run_count_after
            AND parsed_outputs_sha256_before=parsed_outputs_sha256_after
        )
    )
);

CREATE TABLE native_video_segment_embeddings (
    clip_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    segment_index INTEGER NOT NULL CHECK(segment_index>=0),
    model_key TEXT NOT NULL,
    build_id TEXT NOT NULL,
    source_sha256 TEXT NOT NULL
        CHECK(length(source_sha256)=64 AND source_sha256 NOT GLOB '*[^0-9a-f]*'),
    sample_plan_sha256 TEXT NOT NULL
        CHECK(length(sample_plan_sha256)=64 AND sample_plan_sha256 NOT GLOB '*[^0-9a-f]*'),
    sample_count INTEGER NOT NULL CHECK(sample_count>0),
    vector_blob BLOB NOT NULL CHECK(length(vector_blob)>0),
    vector_sha256 TEXT NOT NULL
        CHECK(length(vector_sha256)=64 AND vector_sha256 NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL,
    PRIMARY KEY(clip_id, attempt_id, segment_index, model_key),
    FOREIGN KEY(clip_id, attempt_id, segment_index)
        REFERENCES native_video_editing_segments(clip_id, attempt_id, segment_index),
    FOREIGN KEY(model_key) REFERENCES native_video_retrieval_models(model_key),
    FOREIGN KEY(build_id) REFERENCES native_video_retrieval_builds(build_id)
);

CREATE INDEX native_video_segment_embeddings_model
    ON native_video_segment_embeddings(model_key, clip_id, attempt_id, segment_index);

