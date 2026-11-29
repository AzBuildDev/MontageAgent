import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.semantic_acceptance import load_semantic_policy, segment_semantics


class SemanticAcceptanceTests(unittest.TestCase):
    def test_real_qwen4b_selected_without_relabeling_other_models(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "test.sqlite"
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.executescript("""
                    CREATE TABLE native_video_chunks (clip_id,attempt_id,chunk_index,generator_run_id,reviewer_run_id,adjudicator_run_id);
                    CREATE TABLE native_video_runs (run_id,role,model_id,model_revision,parsed_output_json);
                    CREATE TABLE native_video_segments (clip_id,attempt_id,segment_index,segment_json);
                    INSERT INTO native_video_chunks VALUES ('c','a',0,'r',NULL,NULL);
                    INSERT INTO native_video_segments VALUES ('c','a',0,'{"summary":"existing"}');
                """)
                connection.execute("INSERT INTO native_video_runs VALUES (?,?,?,?,?)",
                                   ("r", "generator", "Qwen/Qwen3.5-9B", "revision", '{"summary":"9B"}'))
            before = database.read_bytes()
            selected = segment_semantics(database, "c", "a", 0)
            self.assertEqual(selected["status"], "accepted_existing_qwen4b_unavailable")
            self.assertIsNone(selected["selected_model"])
            self.assertEqual(selected["report"]["summary"], "existing")
            self.assertEqual(before, database.read_bytes())
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("UPDATE native_video_runs SET model_id=?,parsed_output_json=?",
                                   ("Qwen/Qwen3.5-4B", '{"summary":"4B"}'))
            selected = segment_semantics(database, "c", "a", 0)
            self.assertEqual(selected["status"], "accepted_qwen4b")
            self.assertEqual(selected["selected_model"], "Qwen/Qwen3.5-4B")
            self.assertEqual(selected["report"]["summary"], "4B")
            self.assertFalse(selected["new_inference"])

    def test_policy_missing_is_legacy_and_invalid_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            self.assertIsNone(load_semantic_policy(workspace))
            (workspace / "config").mkdir()
            (workspace / "config/semantic-acceptance.json").write_text(json.dumps({"mode": "accept_all"}))
            with self.assertRaisesRegex(ValueError, "invalid"):
                load_semantic_policy(workspace)
