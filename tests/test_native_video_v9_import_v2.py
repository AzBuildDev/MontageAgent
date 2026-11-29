import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import scripts.native_video_v9_import as importer
from tests.test_native_video_retrieval_v1_contract import RetrievalV1Fixture


class NativeVideoV9ImportV2Tests(unittest.TestCase):
    def make_database(self, path: Path) -> None:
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

    @staticmethod
    def write_inventory(delivery: Path) -> None:
        database = delivery / "semantic-index.sqlite"
        database_sha = hashlib.sha256(database.read_bytes()).hexdigest()
        (delivery / "DELIVERY_LOCK.json").write_text(
            json.dumps(
                {
                    "database_sha256": database_sha,
                    "delivery_version": 1,
                    "immutable_delivery": True,
                    "project_id": "marker-test",
                }
            ),
            encoding="utf-8",
        )
        (delivery / "FINAL_ACCEPTANCE_SUMMARY.json").write_text(
            json.dumps({"database_sha256": database_sha, "passed": True}),
            encoding="utf-8",
        )
        (delivery / "DELIVERY_README.txt").write_text(
            "marker dispatch fixture\n",
            encoding="utf-8",
        )
        manifest_files = []
        for path in sorted(delivery.iterdir()):
            if path.is_file():
                manifest_files.append(
                    {
                        "path": path.name,
                        "bytes": path.stat().st_size,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                )
        (delivery / "IMPORT_MANIFEST.json").write_text(
            json.dumps(
                {
                    "database_file": "semantic-index.sqlite",
                    "database_sha256": database_sha,
                    "delivery_version": 1,
                    "files": manifest_files,
                    "project_id": "marker-test",
                    "project_name": "Marker Test",
                }
            ),
            encoding="utf-8",
        )
        checksum_lines = []
        for path in sorted(delivery.iterdir()):
            if path.name != "CHECKSUMS.sha256":
                checksum_lines.append(
                    f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
                )
        (delivery / "CHECKSUMS.sha256").write_text(
            "".join(checksum_lines),
            encoding="utf-8",
        )

    def make_delivery(
        self,
        root: Path,
        marker_payloads: dict[str, bytes] | None = None,
        *,
        archive: bool = False,
    ) -> Path:
        delivery = root / "delivery"
        delivery.mkdir()
        self.make_database(delivery / "semantic-index.sqlite")
        for name, payload in (marker_payloads or {}).items():
            (delivery / name).write_bytes(payload)
        self.write_inventory(delivery)
        if not archive:
            return delivery
        return self.archive_delivery(root, delivery)

    @staticmethod
    def archive_delivery(root: Path, delivery: Path) -> Path:
        result = root / "delivery.zip"
        with zipfile.ZipFile(result, "w") as output:
            for path in sorted(delivery.iterdir()):
                output.write(path, path.name)
        return result

    def assert_rejected_without_side_effects(
        self,
        source: Path,
        database_root: Path,
        active_config: Path,
        pattern: str,
    ) -> None:
        active_config.write_text("unchanged\n", encoding="utf-8")
        before_active = active_config.read_bytes()
        with self.assertRaisesRegex(RuntimeError, pattern):
            importer.import_delivery(
                source,
                database_root,
                active_config=active_config,
                activate=True,
            )
        self.assertEqual(active_config.read_bytes(), before_active)
        self.assertEqual(list(database_root.iterdir()), [])

    def test_rehashed_v1_delivery_with_v2_sidecar_is_mixed_and_not_v1_validated(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            try:
                v1_root = root / "v1"
                v1_root.mkdir()
                v1_fixture = RetrievalV1Fixture(v1_root)
            except FileNotFoundError:
                self.skipTest("private native-video v9-r2 integration database is not present")
            delivery = v1_fixture.make_delivery()
            (delivery / "RETRIEVAL_V2_CONTRACT.json").write_bytes(
                b"v2 contract\n"
            )
            (delivery / "RETRIEVAL_V2_BUILD_SUMMARY.json").write_bytes(
                b"v2 summary\n"
            )
            self.write_inventory(delivery)
            source = self.archive_delivery(root, delivery)
            database_root = root / "databases"
            database_root.mkdir()
            active_config = root / "active.json"
            with patch.object(
                importer,
                "validate_retrieval_database",
                side_effect=AssertionError("v1 validator must not run"),
            ) as validate_database, patch.object(
                importer,
                "validate_retrieval_selftest",
                side_effect=AssertionError("v1 selftest must not run"),
            ) as validate_selftest:
                self.assert_rejected_without_side_effects(
                    source,
                    database_root,
                    active_config,
                    "mixed/partial",
                )
            validate_database.assert_not_called()
            validate_selftest.assert_not_called()

    def test_pure_v2_pair_is_unsupported_before_copy(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = self.make_delivery(
                root,
                {
                    "RETRIEVAL_V2_CONTRACT.json": b"contract\n",
                    "RETRIEVAL_V2_BUILD_SUMMARY.json": b"summary\n",
                },
                archive=True,
            )
            database_root = root / "databases"
            database_root.mkdir()
            self.assert_rejected_without_side_effects(
                source,
                database_root,
                root / "active.json",
                "unsupported-v2",
            )

    def test_partial_v2_marker_is_mixed_partial(self):
        for marker in importer.RETRIEVAL_V2_MARKERS:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                source = self.make_delivery(root, {marker: b"partial\n"})
                database_root = root / "databases"
                database_root.mkdir()
                self.assert_rejected_without_side_effects(
                    source,
                    database_root,
                    root / "active.json",
                    "mixed/partial",
                )

    def test_unknown_retrieval_marker_is_not_a_manifest_extra(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = self.make_delivery(
                root,
                {"RETRIEVAL_FUTURE_MARKER.json": b"unknown\n"},
            )
            database_root = root / "databases"
            database_root.mkdir()
            self.assert_rejected_without_side_effects(
                source,
                database_root,
                root / "active.json",
                "unsupported-v2",
            )

    def test_legacy_without_retrieval_marker_still_imports(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = self.make_delivery(
                root,
                {
                    "DATABASE_DICTIONARY.md": b"legacy dictionary\n",
                    "DATABASE_SCHEMA.sql": b"legacy schema\n",
                },
            )
            database_root = root / "databases"
            active_config = root / "active.json"
            result = importer.import_delivery(
                source,
                database_root,
                active_config=active_config,
                activate=True,
            )
            self.assertTrue(Path(result["database_path"]).is_file())
            self.assertEqual(
                json.loads(active_config.read_text(encoding="utf-8"))["database_sha256"],
                result["database_sha256"],
            )

    def test_complete_v1_markers_keep_the_existing_v1_route(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = self.make_delivery(
                root,
                {
                    "DATABASE_DICTIONARY.md": b"v1 dictionary\n",
                    "DATABASE_SCHEMA.sql": b"v1 schema\n",
                    "RETRIEVAL_CONTRACT.json": b"v1 contract\n",
                    "RETRIEVAL_SELFTEST.json": b"v1 selftest\n",
                    "RETRIEVAL_V1_FROZEN_CONTRACT.md": b"v1 frozen\n",
                    "RETRIEVAL_V1_SCHEMA.sql": b"v1 retrieval schema\n",
                },
            )
            database_root = root / "databases"
            active_config = root / "active.json"
            retrieval_summary = {
                "contract_version": "native-video-retrieval-contract-1",
                "build_id": "v1-test-build",
                "model_key": "v1-test-model",
                "model_id": "v1-model",
                "model_revision": "v1-revision",
                "embedding_dim": 32,
                "embedded_segment_count": 0,
            }
            with patch.object(
                importer,
                "validate_retrieval_database",
                return_value=retrieval_summary,
            ) as validate_database, patch.object(
                importer,
                "validate_retrieval_selftest",
                return_value={},
            ) as validate_selftest:
                result = importer.import_delivery(
                    source,
                    database_root,
                    active_config=active_config,
                    activate=True,
                )
            validate_database.assert_called_once()
            validate_selftest.assert_called_once()
            self.assertEqual(
                result["retrieval_contract_version"],
                "native-video-retrieval-contract-1",
            )


if __name__ == "__main__":
    unittest.main()
