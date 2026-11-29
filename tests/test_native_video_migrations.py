import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.native_video_migrations import migrate_copy
from scripts.native_video_store import migrate_additive, table_names


class NativeVideoMigrationTests(unittest.TestCase):
    def test_schema_4_and_5_copies_migrate_additively_and_idempotently(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            for schema_version in ("4", "5"):
                source = base / f"source-{schema_version}.sqlite"
                with closing(sqlite3.connect(source)) as connection, connection:
                    connection.executescript("""
                        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                        CREATE TABLE media_files(clip_id TEXT PRIMARY KEY, source_sha256 TEXT NOT NULL);
                        INSERT INTO metadata VALUES('schema_version', '%s');
                        INSERT INTO media_files VALUES('clip', 'sha');
                    """ % schema_version)
                before = hashlib.sha256(source.read_bytes()).hexdigest()
                destination = base / f"copy-{schema_version}.sqlite"
                result = migrate_copy(source, destination)
                self.assertTrue(result["original_unchanged"])
                self.assertEqual(before, hashlib.sha256(source.read_bytes()).hexdigest())
                with closing(sqlite3.connect(destination)) as connection:
                    names_before = table_names(connection)
                    self.assertIn("media_files", names_before)
                    self.assertIn("native_video_attempts", names_before)
                    self.assertEqual(connection.execute("SELECT source_sha256 FROM media_files").fetchone()[0], "sha")
                    self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(migrate_additive(connection, applied_at="again"), [])
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
