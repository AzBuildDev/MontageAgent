import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts import macos_app_bridge as bridge
from scripts import semantic_search
from tests.fixtures.build_synthetic_v9 import build_database as build_synthetic_v9


class LocalSemanticAppIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "delivery"
        self.source.mkdir()
        self.media = self.root / "media"
        self.media.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.database = self.source / semantic_search.INDEX_FILENAME
        self.contract = self.source / semantic_search.LOCAL_CONTRACT_FILENAME
        self._build_database()
        self._write_contract()

    @staticmethod
    def _sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _build_database(self):
        lighthouse = self.media / "coast/lighthouse.mp4"
        phone = self.media / "street/phone.mp4"
        rejected = self.media / "bad/sideways.mp4"
        for path, data in ((lighthouse, b"lighthouse-source"), (phone, b"phone-source"),
                           (rejected, b"sideways-source")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        connection = sqlite3.connect(self.database)
        connection.executescript("""
            CREATE TABLE media_files(
              clip_id TEXT PRIMARY KEY, source_sha256 TEXT NOT NULL, file_path TEXT NOT NULL,
              file_name TEXT NOT NULL, media_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,
              duration_seconds REAL, source_status TEXT NOT NULL, verification_status TEXT NOT NULL,
              profile TEXT NOT NULL, clip_dir TEXT NOT NULL, technical_json TEXT,
              error TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE shots(
              shot_id TEXT PRIMARY KEY, clip_id TEXT NOT NULL, source_in REAL, source_out REAL,
              summary TEXT NOT NULL, camera TEXT, editorial_uses TEXT,
              verification_status TEXT NOT NULL, searchable_text TEXT NOT NULL);
            CREATE VIRTUAL TABLE shots_fts USING fts5(shot_id UNINDEXED, clip_id UNINDEXED, summary, searchable_text);
            CREATE TABLE verification_results(
              id INTEGER PRIMARY KEY AUTOINCREMENT, clip_id TEXT NOT NULL, status TEXT NOT NULL,
              checked_at TEXT NOT NULL, checker TEXT NOT NULL, notes TEXT);
        """)
        rows = [
            ("light", lighthouse, "active", "verified", 0.0, 12.0,
             "A red white lighthouse above a snowy harbor.", "High aerial drift.",
             "winter coast lighthouse harbor aerial drone"),
            ("phone", phone, "active", "verified", 1.0, 9.0,
             "A person shovels snow beside a public telephone booth.", "Static eye level.",
             "winter snow public telephone booth payphone shoveling snow red shovel"),
            ("bad", rejected, "excluded_qc", "rejected", 0.0, 5.0,
             "Sideways rejected frame.", "Sideways.", "sideways rejected"),
        ]
        for clip_id, path, source_status, status, start, end, summary, camera, text in rows:
            shot_id = clip_id + ":shot-0001"
            connection.execute("INSERT INTO media_files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                clip_id, self._sha(path), str(path), path.name, "video", path.stat().st_size,
                end, source_status, status, "standard", str(self.source / clip_id), None, None,
                "2026-10-09T00:00:00Z"))
            connection.execute("INSERT INTO shots VALUES(?,?,?,?,?,?,?,?,?)", (
                shot_id, clip_id, start, end, summary, camera, "candidate", status, text))
            connection.execute("INSERT INTO shots_fts VALUES(?,?,?,?)", (shot_id, clip_id, summary, text))
            connection.execute("INSERT INTO verification_results(clip_id,status,checked_at,checker,notes) VALUES(?,?,?,?,?)",
                               (clip_id, status, "2026-10-09T00:00:00Z", "main_codex_agent", "fixture"))
        connection.commit()
        connection.close()

    def _contract_document(self):
        return {
            "format": semantic_search.LOCAL_CONTRACT_FORMAT,
            "status": "accepted_as_derived_validation_index",
            "database_file": semantic_search.INDEX_FILENAME,
            "database_sha256": self._sha(self.database),
            "selection": {"selected": 3, "active_verified": 2, "excluded_rejected": 1,
                          "pending_or_unverified": 0, "supplied_frames": 12,
                          "all_supplied_frames_read": True},
            "quality_gate": {"success": True, "verified": 2, "resample_required_count": 0},
            "random_frame_spotcheck": {"checked": 2, "passed": 2, "failed": 0,
                                       "all_selected_frames_read": True},
            "source_boundary": {"source_count": 3, "matched": 3, "mismatches": 0,
                                "source_media_mutated": False},
            "audio_status": "audio_not_reviewed",
            "acceptance_scope": "test local verified index",
        }

    def _write_contract(self):
        self.contract.write_text(json.dumps(self._contract_document(), ensure_ascii=False, indent=2) + "\n")

    def _point_fixture_source(self, clip_id: str, path: Path, *, text: str | None = None):
        """Change only this test's derived fixture; keep its contract current."""
        connection = sqlite3.connect(self.database)
        try:
            previous = Path(connection.execute(
                "SELECT file_path FROM media_files WHERE clip_id=?", (clip_id,)).fetchone()[0])
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(previous.read_bytes())
            connection.execute("UPDATE media_files SET file_path=?,file_name=? WHERE clip_id=?",
                               (str(path), path.name, clip_id))
            if text is not None:
                connection.execute("UPDATE shots SET searchable_text=? WHERE clip_id=?", (text, clip_id))
                connection.execute("UPDATE shots_fts SET searchable_text=? WHERE clip_id=?", (text, clip_id))
            connection.commit()
        finally:
            connection.close()
        self._write_contract()

    def _install_local_index(self):
        inspection = bridge._local_semantic_import_command(
            {"workspace_root": str(self.workspace), "source_path": str(self.source)},
            self.workspace, activate=False)
        installed = bridge._local_semantic_import_command({
            "workspace_root": str(self.workspace), "source_path": str(self.source),
            "expected_contract_sha256": inspection["contract_sha256"],
            "expected_database_sha256": inspection["database_sha256"],
            "expected_active_revision": inspection["active_revision"],
        }, self.workspace, activate=True)
        return installed

    def _phone_handoff_request(self):
        installed = self._install_local_index()
        result = bridge._search_local_semantic_command({
            "workspace_root": str(self.workspace),
            "database_path": installed["database_path"],
            "contract_path": installed["contract_path"],
            "media_root": str(self.media), "query": "电话亭 铲雪", "top_k": 5,
        })
        hit = result["results"][0]
        selection = {
            "candidate_id": hit["candidate_id"], "clip_id": hit["clip_id"],
            "relative_path": hit["source"]["relative_path"],
            "source_sha256": hit["source"]["source_sha256"],
            "start_seconds": hit["start_seconds"], "end_seconds": hit["end_seconds"],
            "summary": hit["summary"], "camera": hit["camera"],
        }
        request = {
            "workspace_root": str(self.workspace),
            "database_path": installed["database_path"],
            "contract_path": installed["contract_path"],
            "media_root": str(self.media), "query": "电话亭 铲雪",
            "selections": [selection],
        }
        return request, selection

    def _activate_v9(self, source_sha256: str):
        database = self.workspace / "semantic_databases/native-v9-test/semantic-index.sqlite"
        build_synthetic_v9(database)
        connection = sqlite3.connect(database)
        row = connection.execute(
            "SELECT index_json FROM native_video_editing_indexes WHERE is_current=1"
        ).fetchone()
        index_json = json.loads(row[0]); index_json["source_sha256"] = source_sha256
        connection.execute(
            "UPDATE native_video_editing_indexes SET source_sha256=?, index_json=? WHERE is_current=1",
            (source_sha256, json.dumps(index_json, sort_keys=True)),
        )
        connection.execute("UPDATE native_video_attempts SET source_sha256=?", (source_sha256,))
        connection.commit(); connection.close()
        pointer = self.workspace / "semantic_databases/native-video-v9-active.json"
        pointer.write_text(json.dumps({
            "format": "native-video-active-database-1",
            "database_path": str(database),
            "database_sha256": self._sha(database),
        }) + "\n")
        return database, pointer

    def test_validation_and_chinese_app_search_are_read_only_and_truthful(self):
        identity = semantic_search.validate_local_semantic_index(self.database, self.contract)
        self.assertEqual(identity["verified_count"], 2)
        self.assertEqual(identity["rejected_count"], 1)
        before = (self._sha(self.database), self.database.stat().st_mtime_ns)
        result = semantic_search.search_local_semantic_index_for_app(
            self.database, self.contract, "灯塔 港湾", limit=10, media_root=self.media)
        self.assertEqual(result["result_count"], 1)
        hit = result["results"][0]
        self.assertEqual(hit["source"]["relative_path"], "coast/lighthouse.mp4")
        self.assertEqual(hit["review_mode"], "local_verified")
        self.assertEqual(hit["semantic_status"], "verified")
        self.assertTrue(hit["recall_only"])
        self.assertFalse(hit["editing_authorized"])
        self.assertFalse(hit["auto_edit"])
        self.assertIn("lighthouse", hit["summary"])
        self.assertEqual(before, (self._sha(self.database), self.database.stat().st_mtime_ns))
        self.assertFalse(Path(str(self.database) + "-wal").exists())
        self.assertFalse(Path(str(self.database) + "-shm").exists())

    def test_selected_root_filters_higher_rank_other_root_before_limit(self):
        other = self.root / "DJI"
        self._point_fixture_source("light", other / "lighthouse.mp4", text="scopematch " * 8)
        self._point_fixture_source("phone", self.media / "street/phone.mp4", text="scopematch " + "filler " * 50)
        global_result = semantic_search.search(self.database, "scopematch", limit=1, status="verified")
        self.assertEqual(global_result["results"][0]["clip_id"], "light", "fixture must rank the other root first")
        before = (self._sha(self.database), self.database.stat().st_mtime_ns,
                  self._sha(self.contract), self.contract.stat().st_mtime_ns)
        result = semantic_search.search_local_semantic_index_for_app(
            self.database, self.contract, "scopematch", limit=1, media_root=self.media)
        self.assertEqual(result["result_count"], 1)
        self.assertEqual(result["results"][0]["clip_id"], "phone")
        self.assertEqual(result["results"][0]["rank"], 1)
        self.assertEqual(result["results"][0]["source"]["relative_path"], "street/phone.mp4")
        other_result = semantic_search.search_local_semantic_index_for_app(
            self.database, self.contract, "scopematch", limit=1, media_root=other)
        self.assertEqual([row["clip_id"] for row in other_result["results"]], ["light"])
        broad = semantic_search.search_local_semantic_index_for_app(
            self.database, self.contract, "scopematch", limit=2, media_root=self.root)
        self.assertEqual([row["clip_id"] for row in broad["results"]], ["light", "phone"])
        self.assertEqual(before, (self._sha(self.database), self.database.stat().st_mtime_ns,
                                 self._sha(self.contract), self.contract.stat().st_mtime_ns))
        for suffix in semantic_search.SQLITE_SIDECAR_SUFFIXES:
            self.assertFalse(Path(str(self.database) + suffix).exists())

    def test_selected_root_does_not_include_sibling_prefix_collision(self):
        self._point_fixture_source("light", self.root / "media-backup/lighthouse.mp4")
        result = semantic_search.search_local_semantic_index_for_app(
            self.database, self.contract, "winter", limit=1, media_root=self.media)
        self.assertEqual([row["clip_id"] for row in result["results"]], ["phone"])
        self.assertEqual(result["results"][0]["source"]["relative_path"], "street/phone.mp4")

    def test_selected_root_escapes_like_wildcards_and_escape_character(self):
        selected = self.root / "camera_%\\folder"
        sibling = self.root / "camera_AX\\folder"
        self._point_fixture_source("light", sibling / "lighthouse.mp4", text="scopematch " * 8)
        self._point_fixture_source("phone", selected / "street/phone.mp4", text="scopematch " + "filler " * 50)
        result = semantic_search.search_local_semantic_index_for_app(
            self.database, self.contract, "scopematch", limit=1, media_root=selected)
        self.assertEqual([row["clip_id"] for row in result["results"]], ["phone"])
        self.assertEqual(result["results"][0]["source"]["relative_path"], "street/phone.mp4")

    def test_selected_root_still_rejects_in_root_symlink_escape(self):
        outside = self.root / "outside-media"
        outside.mkdir()
        source = outside / "phone.mp4"
        source.write_bytes((self.media / "street/phone.mp4").read_bytes())
        for escape in (self.media / "escape-file.mp4", self.media / "escape-directory/phone.mp4"):
            with self.subTest(path=escape):
                if escape.name == "escape-file.mp4":
                    escape.symlink_to(source)
                else:
                    escape.parent.symlink_to(outside, target_is_directory=True)
                self._point_fixture_source("phone", escape)
                before = (self._sha(self.database), self.database.stat().st_mtime_ns)
                with self.assertRaisesRegex(ValueError, "outside media_root"):
                    semantic_search.search_local_semantic_index_for_app(
                        self.database, self.contract, "电话亭", limit=1, media_root=self.media)
                self.assertEqual(before, (self._sha(self.database), self.database.stat().st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "non-symlink directory"):
            semantic_search.search_local_semantic_index_for_app(
                self.database, self.contract, "电话亭", limit=1, media_root=self.media / "escape-directory")

    def test_contract_database_and_sidecar_mismatches_are_rejected(self):
        original = self.contract.read_bytes()
        cases = [
            ("database_sha256", "0" * 64),
            ("status", "pending"),
            ("audio_status", "reviewed"),
        ]
        for key, value in cases:
            with self.subTest(key=key):
                document = self._contract_document(); document[key] = value
                self.contract.write_text(json.dumps(document))
                with self.assertRaises(ValueError):
                    semantic_search.validate_local_semantic_index(self.database, self.contract)
        self.contract.write_bytes(original)
        sidecar = Path(str(self.database) + "-wal")
        sidecar.write_bytes(b"unexpected")
        with self.assertRaisesRegex(ValueError, "sidecars"):
            semantic_search.validate_local_semantic_index(self.database, self.contract)
        sidecar.unlink()

    def test_contract_can_contain_only_verified_clips(self):
        with sqlite3.connect(self.database) as connection:
            for table in ("media_files", "shots", "shots_fts", "verification_results"):
                connection.execute(f"DELETE FROM {table} WHERE clip_id = ?", ("bad",))
        document = self._contract_document()
        document["selection"].update(selected=2, excluded_rejected=0)
        document["source_boundary"].update(source_count=2, matched=2)
        self.contract.write_text(json.dumps(document))
        verified = semantic_search.validate_local_semantic_index(self.database, self.contract)
        self.assertEqual(verified["verified_count"], 2)
        self.assertEqual(verified["rejected_count"], 0)

    def test_contract_requires_exact_scalar_types_and_bounded_scope(self):
        cases = [
            ("quality_gate", {"success": 1, "verified": 2, "resample_required_count": 0}),
            ("quality_gate", {"success": True, "verified": True, "resample_required_count": 0}),
            ("random_frame_spotcheck", {"checked": False, "passed": 0, "failed": 0,
                                         "all_selected_frames_read": True}),
            ("source_boundary", {"source_count": 3, "matched": 3, "mismatches": False,
                                  "source_media_mutated": False}),
            ("acceptance_scope", ""),
            ("acceptance_scope", "x" * 1001),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=str(value)[:80]):
                document = self._contract_document()
                document[key] = value
                self.contract.write_text(json.dumps(document))
                with self.assertRaises(ValueError):
                    semantic_search.validate_local_semantic_index(self.database, self.contract)
        self._write_contract()

    def test_database_history_fts_hash_and_ranges_must_match_current_rows(self):
        original_database = self.database.read_bytes()
        mutations = [
            "INSERT INTO verification_results(clip_id,status,checked_at,checker,notes) "
            "VALUES('light','rejected','2026-10-09T01:00:00Z','test','mismatch')",
            "UPDATE shots_fts SET summary='wrong FTS text' WHERE shot_id='light:shot-0001'",
            "UPDATE media_files SET source_sha256='gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg' "
            "WHERE clip_id='light'",
            "UPDATE shots SET source_out=source_in WHERE shot_id='light:shot-0001'",
        ]
        for sql in mutations:
            with self.subTest(sql=sql[:55]):
                connection = sqlite3.connect(self.database)
                connection.execute(sql)
                connection.commit()
                connection.close()
                self._write_contract()
                with self.assertRaises(ValueError):
                    semantic_search.validate_local_semantic_index(self.database, self.contract)
                self.database.write_bytes(original_database)
                self._write_contract()

    def test_bridge_inspects_imports_activates_and_searches_snapshot(self):
        before_sources = {path: (self._sha(path), path.stat().st_mtime_ns)
                          for path in self.media.rglob("*.mp4")}
        inspection = bridge._local_semantic_import_command(
            {"workspace_root": str(self.workspace), "source_path": str(self.source)},
            self.workspace, activate=False)
        self.assertFalse(inspection["activated"])
        self.assertFalse(inspection["database_installed"])
        request = {
            "workspace_root": str(self.workspace), "source_path": str(self.source),
            "expected_contract_sha256": inspection["contract_sha256"],
            "expected_database_sha256": inspection["database_sha256"],
            "expected_active_revision": inspection["active_revision"],
        }
        installed = bridge._local_semantic_import_command(request, self.workspace, activate=True)
        self.assertTrue(installed["activated"])
        self.assertTrue(installed["database_installed"])
        self.assertFalse(installed["reused_existing_database"])
        pointer = json.loads((self.workspace / "semantic_databases/local-semantic-active.json").read_text())
        self.assertEqual(pointer["database_sha256"], inspection["database_sha256"])
        self.assertTrue(Path(pointer["database_path"]).is_file())
        self.assertIn(
            inspection["database_sha256"][:16] + "-" + inspection["contract_sha256"][:16],
            pointer["database_path"],
        )
        result = bridge._search_local_semantic_command({
            "workspace_root": str(self.workspace), "database_path": pointer["database_path"],
            "contract_path": pointer["contract_path"], "media_root": str(self.media),
            "query": "电话亭 铲雪", "top_k": 5,
        })
        self.assertGreaterEqual(result["result_count"], 1)
        self.assertEqual(result["results"][0]["source"]["relative_path"], "street/phone.mp4")
        self.assertEqual(before_sources, {path: (self._sha(path), path.stat().st_mtime_ns)
                                         for path in self.media.rglob("*.mp4")})
        second = bridge._local_semantic_import_command(
            {**request, "expected_active_revision": installed["active_revision"]},
            self.workspace, activate=True)
        self.assertTrue(second["reused_existing_database"])

    def test_verified_shortlist_creates_immutable_recall_only_preparation_handoff(self):
        request, selection = self._phone_handoff_request()
        source = self.media / selection["relative_path"]
        before = (self._sha(source), source.stat().st_mtime_ns)
        receipt = bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        self.assertEqual(receipt["format"], semantic_search.LOCAL_HANDOFF_FORMAT)
        self.assertEqual(receipt["status"], semantic_search.LOCAL_HANDOFF_STATUS)
        self.assertEqual(receipt["candidate_ids"], [selection["candidate_id"]])
        self.assertEqual(receipt["candidate_count"], 1)
        self.assertTrue(receipt["recall_only"])
        self.assertFalse(receipt["editing_authorized"])
        self.assertFalse(receipt["phase17_compatible"])
        self.assertFalse(receipt["run_created"])
        self.assertEqual(receipt["next_action"], "prepare_native_v9_material_evidence")
        self.assertFalse(receipt["reused_existing"])
        path = Path(receipt["handoff_path"])
        self.assertTrue(path.is_file())
        artifact = json.loads(path.read_text())
        self.assertEqual(artifact["handoff_sha256"], receipt["handoff_sha256"])
        self.assertEqual(self._sha(path), receipt["handoff_file_sha256"])
        self.assertEqual(artifact["candidates"][0]["local_evidence_use"], "recall_seed_only")
        self.assertEqual(artifact["candidates"][0]["audio_status"], "audio_not_reviewed")
        self.assertEqual(artifact["candidates"][0]["source"]["absolute_path"], str(source.resolve()))
        self.assertEqual(artifact["candidates"][0]["source"]["source_sha256"], self._sha(source))
        self.assertEqual(before, (self._sha(source), source.stat().st_mtime_ns))
        self.assertFalse((self.workspace / ".montage-agent-runs").exists())
        repeated = bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        self.assertEqual(repeated["handoff_path"], receipt["handoff_path"])
        self.assertTrue(repeated["reused_existing"])

    def test_handoff_revalidates_exact_index_fields_source_bytes_and_selection_bounds(self):
        request, selection = self._phone_handoff_request()
        mutations = {
            "candidate_id": "local:missing:missing",
            "clip_id": "wrong",
            "relative_path": "street/wrong.mp4",
            "source_sha256": "0" * 64,
            "start_seconds": selection["start_seconds"] + 0.25,
            "end_seconds": selection["end_seconds"] - 0.25,
            "summary": selection["summary"] + " changed",
            "camera": selection["camera"] + " changed",
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                candidate = dict(selection); candidate[field] = value
                with self.assertRaisesRegex(Exception, "交接失败"):
                    bridge._prepare_local_candidate_review_handoff_command(
                        {**request, "selections": [candidate]}, self.workspace)
        with self.assertRaisesRegex(Exception, "交接失败"):
            bridge._prepare_local_candidate_review_handoff_command(
                {**request, "selections": [selection, selection]}, self.workspace)
        with self.assertRaisesRegex(Exception, "交接失败"):
            bridge._prepare_local_candidate_review_handoff_command(
                {**request, "selections": [dict(selection) for _ in range(16)]}, self.workspace)
        source = self.media / selection["relative_path"]
        original = source.read_bytes()
        source.write_bytes(original + b"changed")
        try:
            with self.assertRaisesRegex(Exception, "SHA-256"):
                bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        finally:
            source.write_bytes(original)

    def test_handoff_refuses_tampered_existing_artifact_and_unknown_fields(self):
        request, _ = self._phone_handoff_request()
        receipt = bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        path = Path(receipt["handoff_path"])
        path.write_text('{}\n')
        with self.assertRaisesRegex(Exception, "现有本地候选交接"):
            bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        with self.assertRaisesRegex(Exception, "只接受"):
            bridge._prepare_local_candidate_review_handoff_command(
                {**request, "editing_authorized": True}, self.workspace)

    def test_native_v9_coverage_binds_only_exact_source_and_continuous_range(self):
        request, selection = self._phone_handoff_request()
        receipt = bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        database, _ = self._activate_v9(selection["source_sha256"])
        params = {
            "workspace_root": str(self.workspace),
            "handoff_path": receipt["handoff_path"],
            "expected_handoff_sha256": receipt["handoff_sha256"],
            "expected_handoff_file_sha256": receipt["handoff_file_sha256"],
        }
        result = bridge._inspect_local_candidate_native_v9_coverage_command(params, self.workspace)
        self.assertEqual(result["status"], "native_v9_evidence_available")
        self.assertEqual(result["native_v9"]["database_path"], str(database.resolve()))
        self.assertEqual(result["native_v9"]["semantic_database_sha256"], self._sha(database))
        self.assertEqual(result["available_count"], 1)
        self.assertEqual(result["missing_count"], 0)
        self.assertEqual(result["candidates"][0]["native_clip_id"], "clip-synthetic")
        self.assertEqual([row["segment_index"] for row in result["candidates"][0]["segments"]], [0, 1])
        self.assertEqual(result["next_action"], "select_openmontage_intent_and_build_deterministic_candidate_set")
        self.assertTrue(result["authority"]["recall_only"])
        self.assertFalse(result["authority"]["editing_authorized"])
        self.assertFalse(result["authority"]["phase17_compatible"])
        self.assertFalse(result["authority"]["run_created"])
        before = (self._sha(database), database.stat().st_mtime_ns)
        self.assertEqual(before, (self._sha(database), database.stat().st_mtime_ns))
        self.assertFalse((self.workspace / ".montage-agent-runs").exists())

    def test_native_v9_coverage_reports_missing_and_rejects_identity_drift(self):
        request, _ = self._phone_handoff_request()
        receipt = bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        _, pointer = self._activate_v9("b" * 64)
        params = {
            "workspace_root": str(self.workspace),
            "handoff_path": receipt["handoff_path"],
            "expected_handoff_sha256": receipt["handoff_sha256"],
            "expected_handoff_file_sha256": receipt["handoff_file_sha256"],
        }
        result = bridge._inspect_local_candidate_native_v9_coverage_command(params, self.workspace)
        self.assertEqual(result["status"], "requires_native_v9_analysis")
        self.assertEqual(result["available_count"], 0)
        self.assertEqual(result["candidates"][0]["status"], "missing_native_v9_source")
        self.assertEqual(result["next_action"], "generate_missing_native_v9_evidence")
        with self.assertRaisesRegex(bridge.BlueprintError, "路径或字节身份"):
            bridge._inspect_local_candidate_native_v9_coverage_command(
                {**params, "expected_handoff_file_sha256": "0" * 64}, self.workspace)
        document = json.loads(pointer.read_text()); document["database_sha256"] = "0" * 64
        pointer.write_text(json.dumps(document))
        with self.assertRaisesRegex(bridge.BlueprintError, "数据库与指针"):
            bridge._inspect_local_candidate_native_v9_coverage_command(params, self.workspace)

    def test_saved_handoff_validator_rejects_unsafe_relative_path_and_boolean_identity(self):
        request, _ = self._phone_handoff_request()
        receipt = bridge._prepare_local_candidate_review_handoff_command(request, self.workspace)
        original = json.loads(Path(receipt["handoff_path"]).read_text())
        for field, value, message in (
            ("relative_path", "../phone.mp4", "relative path"),
            ("size_bytes", True, "source identity"),
        ):
            with self.subTest(field=field):
                artifact = json.loads(json.dumps(original))
                artifact["candidates"][0]["source"][field] = value
                unsigned = {key: item for key, item in artifact.items() if key != "handoff_sha256"}
                artifact["handoff_sha256"] = semantic_search._canonical_sha256(unsigned)
                with self.assertRaisesRegex(ValueError, message):
                    semantic_search.validate_local_candidate_review_handoff_artifact(artifact)

    def test_import_keeps_v2_pointer_and_rejects_partial_or_linked_snapshot_roots(self):
        inspection = bridge._local_semantic_import_command(
            {"workspace_root": str(self.workspace), "source_path": str(self.source)},
            self.workspace, activate=False)
        request = {
            "workspace_root": str(self.workspace), "source_path": str(self.source),
            "expected_contract_sha256": inspection["contract_sha256"],
            "expected_database_sha256": inspection["database_sha256"],
            "expected_active_revision": inspection["active_revision"],
        }
        semantic_root = self.workspace / "semantic_databases"
        semantic_root.mkdir()
        v2_pointer = semantic_root / "native-video-retrieval-v2-active.json"
        v2_pointer.write_bytes(b'{"keep":"exact"}\n')
        snapshot = semantic_root / "local-verified" / (
            inspection["database_sha256"][:16] + "-" + inspection["contract_sha256"][:16])
        snapshot.mkdir(parents=True)
        (snapshot / semantic_search.INDEX_FILENAME).write_bytes(b"partial")
        with self.assertRaisesRegex(bridge.BlueprintError, "不完整或已改变"):
            bridge._local_semantic_import_command(request, self.workspace, activate=True)
        self.assertEqual(v2_pointer.read_bytes(), b'{"keep":"exact"}\n')
        self.assertFalse((semantic_root / "local-semantic-active.json").exists())
        (snapshot / semantic_search.INDEX_FILENAME).unlink()
        snapshot.rmdir()
        (semantic_root / "local-verified").rmdir()
        outside = self.root / "outside-snapshots"
        outside.mkdir()
        (semantic_root / "local-verified").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(bridge.BlueprintError, "不能是链接"):
            bridge._local_semantic_import_command(request, self.workspace, activate=True)
        self.assertEqual(v2_pointer.read_bytes(), b'{"keep":"exact"}\n')

    def test_bridge_search_rejects_external_snapshot_unknown_parameters_and_scopes_empty_root(self):
        base = {
            "workspace_root": str(self.workspace), "database_path": str(self.database),
            "contract_path": str(self.contract), "media_root": str(self.media),
            "query": "灯塔", "top_k": 5,
        }
        with self.assertRaisesRegex(bridge.BlueprintError, "inside workspace_root"):
            bridge._search_local_semantic_command(base)
        with self.assertRaisesRegex(bridge.BlueprintError, "只接受"):
            bridge._search_local_semantic_command({**base, "unexpected": True})
        inspection = bridge._local_semantic_import_command(
            {"workspace_root": str(self.workspace), "source_path": str(self.source)},
            self.workspace, activate=False)
        installed = bridge._local_semantic_import_command({
            "workspace_root": str(self.workspace), "source_path": str(self.source),
            "expected_contract_sha256": inspection["contract_sha256"],
            "expected_database_sha256": inspection["database_sha256"],
            "expected_active_revision": inspection["active_revision"],
        }, self.workspace, activate=True)
        outside_media = self.root / "outside-media"
        outside_media.mkdir()
        result = bridge._search_local_semantic_command({
            **base,
            "database_path": installed["database_path"],
            "contract_path": installed["contract_path"],
            "media_root": str(outside_media),
        })
        self.assertEqual(result["result_count"], 0)
        self.assertEqual(result["results"], [])
        self.assertTrue(result["recall_only"])
        self.assertFalse(result["editing_authorized"])

    def test_stale_pointer_and_changed_source_refuse_activation(self):
        inspection = bridge._local_semantic_import_command(
            {"workspace_root": str(self.workspace), "source_path": str(self.source)},
            self.workspace, activate=False)
        pointer = self.workspace / "semantic_databases/local-semantic-active.json"
        pointer.parent.mkdir(parents=True)
        pointer.write_text("{}\n")
        request = {
            "workspace_root": str(self.workspace), "source_path": str(self.source),
            "expected_contract_sha256": inspection["contract_sha256"],
            "expected_database_sha256": inspection["database_sha256"],
            "expected_active_revision": inspection["active_revision"],
        }
        with self.assertRaisesRegex(bridge.BlueprintError, "选择已改变"):
            bridge._local_semantic_import_command(request, self.workspace, activate=True)
        pointer.unlink()
        self.contract.write_text(json.dumps({**self._contract_document(), "status": "pending"}))
        with self.assertRaisesRegex(bridge.BlueprintError, "检查失败"):
            bridge._local_semantic_import_command(request, self.workspace, activate=True)


if __name__ == "__main__":
    unittest.main()
