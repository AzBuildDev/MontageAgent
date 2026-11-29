import csv
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
import zipfile

from scripts.native_video_v9_editing_plan import build_plan, write_plan
from scripts.native_video_v9_import import import_delivery
from scripts.native_video_v9_readonly import build_summary


def fact(
    field: str,
    value: str,
    *,
    automatic: bool,
) -> dict:
    return {
        "field": field,
        "value": value,
        "confidence": "high",
        "support": ["test"],
        "contradictions": [],
        "usable_for_auto_edit": automatic,
        "evidence_ids": ["evidence"],
        "evidence_sha256": hashlib.sha256(
            f"{field}:{value}".encode()
        ).hexdigest(),
    }


class NativeVideoV9MacTests(unittest.TestCase):
    def make_database(
        self,
        path: Path,
        segments: list[dict],
    ) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript(
                """
                CREATE TABLE native_video_attempts(attempt_id TEXT);
                CREATE TABLE native_video_editing_evidence(evidence_id TEXT);
                CREATE TABLE native_video_editing_policy_applications(
                    application_id TEXT
                );
                CREATE TABLE native_video_runs(run_id TEXT);
                CREATE TABLE native_video_editing_indexes(
                    clip_id TEXT NOT NULL,
                    attempt_id TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    editing_status TEXT NOT NULL,
                    semantic_status TEXT NOT NULL,
                    index_json TEXT NOT NULL,
                    index_sha256 TEXT NOT NULL,
                    is_current INTEGER NOT NULL
                );
                CREATE TABLE native_video_editing_segments(
                    clip_id TEXT NOT NULL,
                    attempt_id TEXT NOT NULL,
                    segment_index INTEGER NOT NULL,
                    start_seconds REAL NOT NULL,
                    end_seconds REAL NOT NULL,
                    stable_facts_json TEXT NOT NULL,
                    candidate_facts_json TEXT NOT NULL,
                    disputed_facts_json TEXT NOT NULL,
                    editor_tags_json TEXT NOT NULL
                );
                """
            )
            indexes = {}
            for item in segments:
                relative_path = item["relative_path"]
                clip_id = item["clip_id"]
                attempt_id = item.get("attempt_id", "attempt")
                source_sha = item["source_sha256"]
                indexes[(clip_id, attempt_id)] = (
                    clip_id,
                    attempt_id,
                    source_sha,
                    "index_ready",
                    "needs_review",
                    json.dumps({"relative_path": relative_path}),
                    "index-sha",
                    1,
                )
                connection.execute(
                    """
                    INSERT INTO native_video_editing_segments
                    VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        clip_id,
                        attempt_id,
                        item["segment_index"],
                        item["start_seconds"],
                        item["end_seconds"],
                        json.dumps(item["stable"]),
                        json.dumps(item.get("candidate", [])),
                        json.dumps(item.get("disputed", [])),
                        json.dumps(item.get("tags", [])),
                    ),
                )
            connection.executemany(
                """
                INSERT INTO native_video_editing_indexes
                VALUES(?,?,?,?,?,?,?,?)
                """,
                indexes.values(),
            )

    def make_brief(
        self,
        path: Path,
        *,
        media_root: Path,
        verify: bool,
        target: float = 6.0,
    ) -> None:
        path.write_text(
            json.dumps(
                {
                    "brief_version": "native-video-editing-brief-1",
                    "project_name": "test",
                    "target_duration_seconds": target,
                    "opening_preference": ["wide"],
                    "body_preference": ["moving"],
                    "ending_preference": ["static"],
                    "minimum_shot_seconds": 2.0,
                    "maximum_shot_seconds": 6.0,
                    "exclude_disputed_facts": True,
                    "allow_candidate_facts_for_search_only": True,
                    "require_index_ready": True,
                    "media_root": str(media_root),
                    "verify_source_sha256": verify,
                }
            ),
            encoding="utf-8",
        )

    def make_delivery(self, root: Path, database: Path) -> Path:
        delivery = root / "delivery"
        delivery.mkdir()
        target_database = delivery / "semantic-index.sqlite"
        target_database.write_bytes(database.read_bytes())
        database_sha = hashlib.sha256(target_database.read_bytes()).hexdigest()
        (delivery / "DELIVERY_LOCK.json").write_text(
            json.dumps(
                {
                    "database_sha256": database_sha,
                    "delivery_version": 1,
                    "immutable_delivery": True,
                    "project_id": "project-1",
                }
            ),
            encoding="utf-8",
        )
        (delivery / "FINAL_ACCEPTANCE_SUMMARY.json").write_text(
            json.dumps({"database_sha256": database_sha, "passed": True}),
            encoding="utf-8",
        )
        (delivery / "DELIVERY_README.txt").write_text(
            "read only\n",
            encoding="utf-8",
        )
        files = []
        for path in sorted(delivery.iterdir()):
            if path.is_file():
                files.append(
                    {
                        "path": path.name,
                        "bytes": path.stat().st_size,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                )
        manifest = {
            "database_file": "semantic-index.sqlite",
            "database_sha256": database_sha,
            "delivery_version": 1,
            "files": files,
            "project_id": "project-1",
            "project_name": "Test Project",
        }
        (delivery / "IMPORT_MANIFEST.json").write_text(
            json.dumps(manifest),
            encoding="utf-8",
        )
        checksum_paths = sorted(delivery.iterdir())
        (delivery / "CHECKSUMS.sha256").write_text(
            "".join(
                f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
                for path in checksum_paths
            ),
            encoding="utf-8",
        )
        archive = root / "delivery.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for path in sorted(delivery.iterdir()):
                output.write(path, path.name)
        return archive

    def test_candidate_fact_never_controls_automatic_ranking(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "index.sqlite"
            fake_sha = "0" * 64
            self.make_database(
                database,
                [
                    {
                        "relative_path": "candidate.mp4",
                        "clip_id": "candidate",
                        "source_sha256": fake_sha,
                        "segment_index": 0,
                        "start_seconds": 0,
                        "end_seconds": 10,
                        "stable": [fact("subject.category", "snow", automatic=True)],
                        "candidate": [
                            fact("composition.shot_scale", "wide", automatic=False)
                        ],
                    },
                    {
                        "relative_path": "stable.mp4",
                        "clip_id": "stable",
                        "source_sha256": fake_sha,
                        "segment_index": 0,
                        "start_seconds": 0,
                        "end_seconds": 10,
                        "stable": [
                            fact("composition.shot_scale", "wide", automatic=True)
                        ],
                    },
                ],
            )
            brief = root / "brief.json"
            self.make_brief(brief, media_root=root, verify=False)
            plan = build_plan(database, brief)
            self.assertEqual(plan["shots"][0]["relative_path"], "stable.mp4")
            self.assertFalse(
                plan["selection_policy"]["candidate_facts_control_selection"]
            )

    def test_disputes_are_review_only_and_source_ranges_do_not_overlap(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "index.sqlite"
            fake_sha = "1" * 64
            disputed = [fact("camera_motion.model_state", "static", automatic=False)]
            self.make_database(
                database,
                [
                    {
                        "relative_path": "clip.mp4",
                        "clip_id": "clip",
                        "source_sha256": fake_sha,
                        "segment_index": 0,
                        "start_seconds": 0,
                        "end_seconds": 10,
                        "stable": [fact("camera_motion.state", "moving", automatic=True)],
                        "disputed": disputed,
                    },
                    {
                        "relative_path": "clip.mp4",
                        "clip_id": "clip",
                        "source_sha256": fake_sha,
                        "segment_index": 1,
                        "start_seconds": 8,
                        "end_seconds": 18,
                        "stable": [fact("camera_motion.state", "moving", automatic=True)],
                        "disputed": disputed,
                    },
                ],
            )
            brief = root / "brief.json"
            self.make_brief(
                brief,
                media_root=root,
                verify=False,
                target=12.0,
            )
            plan = build_plan(database, brief)
            first, second = plan["shots"]
            self.assertLessEqual(
                first["source_end_seconds"],
                second["source_start_seconds"],
            )
            self.assertEqual(plan["counts"]["review_required_segments"], 2)
            self.assertFalse(
                plan["selection_policy"]["disputed_facts_control_selection"]
            )

    def test_required_media_sha_mismatch_fails_before_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media_root = root / "media"
            media_root.mkdir()
            media = media_root / "clip.mp4"
            media.write_bytes(b"actual")
            database = root / "index.sqlite"
            self.make_database(
                database,
                [
                    {
                        "relative_path": "clip.mp4",
                        "clip_id": "clip",
                        "source_sha256": "2" * 64,
                        "segment_index": 0,
                        "start_seconds": 0,
                        "end_seconds": 10,
                        "stable": [fact("composition.shot_scale", "wide", automatic=True)],
                    }
                ],
            )
            brief = root / "brief.json"
            self.make_brief(brief, media_root=media_root, verify=True)
            with self.assertRaisesRegex(RuntimeError, "source SHA-256 mismatch"):
                build_plan(database, brief)
            self.assertFalse((root / "editing-plan.json").exists())

    def test_plan_outputs_are_deterministic_and_database_stays_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media_root = root / "media"
            media_root.mkdir()
            media = media_root / "clip.mp4"
            media.write_bytes(b"source")
            source_sha = hashlib.sha256(media.read_bytes()).hexdigest()
            database = root / "index.sqlite"
            self.make_database(
                database,
                [
                    {
                        "relative_path": "clip.mp4",
                        "clip_id": "clip",
                        "source_sha256": source_sha,
                        "segment_index": 0,
                        "start_seconds": 0,
                        "end_seconds": 10,
                        "stable": [fact("composition.shot_scale", "wide", automatic=True)],
                    }
                ],
            )
            before = database.read_bytes()
            brief = root / "brief.json"
            self.make_brief(brief, media_root=media_root, verify=True)
            first = build_plan(database, brief)
            second = build_plan(database, brief)
            self.assertEqual(first, second)
            output = root / "work"
            json_path, csv_path = write_plan(first, output)
            self.assertTrue(json_path.is_file())
            with csv_path.open(encoding="utf-8", newline="") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 1)
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(first["media_verification"]["status"], "verified")

    def test_installed_v9_database_matches_handoff(self):
        database = (
            Path(__file__).resolve().parents[1]
            / "semantic_databases"
            / "native-video-v9-r2-dji_001"
            / "semantic-index-v9-r2-editing.sqlite"
        )
        expected = (
            "f5bce9447c0d7c0eaaba5f265b54f73"
            "bb84e310ccd89e2a1e54f31f1b520642d"
        )
        if not database.is_file():
            self.skipTest("private native-video v9-r2 integration database is not present")
        summary = build_summary(database, expected)
        self.assertEqual(summary["integrity_check"], "ok")
        self.assertEqual(summary["foreign_key_errors"], 0)
        self.assertEqual(summary["current_index_count"], 10)
        self.assertEqual(summary["current_segment_count"], 32)
        self.assertEqual(
            summary["status_counts"],
            [
                {
                    "editing_status": "index_ready",
                    "semantic_status": "needs_review",
                    "count": 10,
                }
            ],
        )

    def test_delivery_import_is_verified_readonly_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "source.sqlite"
            self.make_database(
                database,
                [
                    {
                        "relative_path": "clip.mp4",
                        "clip_id": "clip",
                        "source_sha256": "a" * 64,
                        "segment_index": 0,
                        "start_seconds": 0,
                        "end_seconds": 10,
                        "stable": [
                            fact("composition.shot_scale", "wide", automatic=True)
                        ],
                    }
                ],
            )
            archive = self.make_delivery(root, database)
            database_root = root / "databases"
            active = root / "active.json"
            first = import_delivery(
                archive,
                database_root,
                active_config=active,
                activate=True,
            )
            second = import_delivery(
                archive,
                database_root,
                active_config=active,
                activate=True,
            )
            installed = Path(first["database_path"])
            self.assertTrue(installed.is_file())
            self.assertEqual(installed.stat().st_mode & 0o777, 0o444)
            self.assertFalse(first["reused_existing_database"])
            self.assertTrue(second["reused_existing_database"])
            self.assertEqual(first["database_path"], second["database_path"])
            self.assertEqual(
                json.loads(active.read_text())["database_sha256"],
                first["database_sha256"],
            )

    def test_delivery_import_rejects_tamper_before_install(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "source.sqlite"
            self.make_database(database, [])
            archive = self.make_delivery(root, database)
            tampered = root / "tampered.zip"
            with zipfile.ZipFile(archive) as source, zipfile.ZipFile(
                tampered, "w"
            ) as output:
                for info in source.infolist():
                    payload = source.read(info)
                    if info.filename == "FINAL_ACCEPTANCE_SUMMARY.json":
                        payload += b" "
                    output.writestr(info, payload)
            database_root = root / "databases"
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                import_delivery(tampered, database_root)
            self.assertEqual(list(database_root.iterdir()), [])

    def test_delivery_import_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "unsafe.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr("../outside", b"unsafe")
            with self.assertRaisesRegex(RuntimeError, "unsafe delivery path"):
                import_delivery(archive, root / "databases")
            self.assertFalse((root / "outside").exists())


if __name__ == "__main__":
    unittest.main()
