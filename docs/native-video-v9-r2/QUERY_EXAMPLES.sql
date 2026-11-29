-- Always open the database in read-only mode.
-- sqlite3 "file:semantic-index-v9-r2-editing.sqlite?mode=ro&immutable=1"

-- 1. Current clip status.
SELECT
    json_extract(i.index_json, '$.relative_path') AS relative_path,
    i.clip_id,
    i.attempt_id,
    i.editing_status,
    i.semantic_status,
    i.source_sha256
FROM native_video_editing_indexes AS i
WHERE i.is_current = 1
ORDER BY relative_path;

-- 2. Timeline segments and editor tags.
SELECT
    json_extract(i.index_json, '$.relative_path') AS relative_path,
    s.segment_index,
    s.start_seconds,
    s.end_seconds,
    s.editor_tags_json,
    s.motion_json,
    s.lighting_json
FROM native_video_editing_indexes AS i
JOIN native_video_editing_segments AS s
  ON s.clip_id = i.clip_id
 AND s.attempt_id = i.attempt_id
WHERE i.is_current = 1
  AND i.editing_status = 'index_ready'
ORDER BY relative_path, s.segment_index;

-- 3. Facts allowed as automatic edit conditions.
SELECT
    json_extract(i.index_json, '$.relative_path') AS relative_path,
    s.segment_index,
    s.start_seconds,
    s.end_seconds,
    json_extract(f.value, '$.field') AS field,
    json_extract(f.value, '$.value') AS value,
    json_extract(f.value, '$.confidence') AS confidence
FROM native_video_editing_indexes AS i
JOIN native_video_editing_segments AS s
  ON s.clip_id = i.clip_id
 AND s.attempt_id = i.attempt_id
JOIN json_each(s.stable_facts_json) AS f
WHERE i.is_current = 1
  AND i.editing_status = 'index_ready'
  AND json_extract(f.value, '$.usable_for_auto_edit') = 1
ORDER BY relative_path, s.segment_index, field, value;

-- 4. Candidate facts. These are suggestions only.
SELECT
    json_extract(i.index_json, '$.relative_path') AS relative_path,
    s.segment_index,
    c.value AS candidate_fact
FROM native_video_editing_indexes AS i
JOIN native_video_editing_segments AS s
  ON s.clip_id = i.clip_id
 AND s.attempt_id = i.attempt_id
JOIN json_each(s.candidate_facts_json) AS c
WHERE i.is_current = 1
ORDER BY relative_path, s.segment_index;

-- 5. Disputed facts requiring review.
SELECT
    json_extract(i.index_json, '$.relative_path') AS relative_path,
    s.segment_index,
    d.value AS disputed_fact
FROM native_video_editing_indexes AS i
JOIN native_video_editing_segments AS s
  ON s.clip_id = i.clip_id
 AND s.attempt_id = i.attempt_id
JOIN json_each(s.disputed_facts_json) AS d
WHERE i.is_current = 1
ORDER BY relative_path, s.segment_index;

-- 6. Trace one evidence ID from a fact.
-- Replace the placeholder with an evidence_id from stable/candidate/disputed facts.
SELECT *
FROM native_video_editing_evidence
WHERE evidence_id = '<evidence_id>';

-- 7. Required audit checks.
PRAGMA integrity_check;
PRAGMA foreign_key_check;

