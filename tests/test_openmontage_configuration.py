import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts.openmontage_configuration import ENGINE_FILES, read_configuration, save_configuration


class OpenMontageConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="configuration space ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        engine = self.root / "engine"
        for name in ENGINE_FILES:
            path = engine / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}" if name.endswith(".json") else "fixture", encoding="utf-8")
        media = self.root / "media"
        media.mkdir()
        self.source = media / "source.mov"
        self.source.write_bytes(b"unchanged footage fixture")
        lock = self.root / "bundle/RETRIEVAL_MODEL_BUNDLE_LOCK.json"
        lock.parent.mkdir()
        self.authority = Path(__file__).resolve().parents[1] / "contracts/siglip2_model_lock_metadata.json"
        lock.write_bytes(self.authority.read_bytes())
        self.paths = dict(engine_root=str(engine), media_root=str(media), model_bundle_lock=str(lock))
        self.config = self.workspace / "config/openmontage-engine.json"

    def seed(self, document):
        self.config.parent.mkdir(exist_ok=True)
        self.config.write_text(json.dumps(document), encoding="utf-8")
        return read_configuration(self.workspace)

    def test_missing_read_is_read_only_and_has_no_private_fields(self):
        before = set(self.workspace.rglob("*"))
        value = read_configuration(self.workspace)
        self.assertEqual(value["revision"], "missing")
        self.assertEqual(set(value["paths"]), set(self.paths))
        self.assertEqual(set(self.workspace.rglob("*")), before)
        self.seed({**self.paths, "api_key": "private-secret", "distribution": "preserve"})
        self.assertNotIn("private-secret", json.dumps(read_configuration(self.workspace)))

    def test_fresh_save_reuses_small_lock_without_reading_weights_or_media(self):
        source_stat = self.source.stat()
        value = save_configuration(self.workspace, self.paths, "missing")
        self.assertEqual(value["paths"], self.paths)
        self.assertTrue(value["changed"])
        self.assertIsNone(value["backup_path"])
        self.assertFalse(value["model_weights_verified"])
        self.assertFalse(value["database_modified"])
        self.assertEqual(self.source.stat(), source_stat)
        self.assertFalse((self.workspace / "semantic_databases").exists())
        self.assertFalse((self.workspace / "config/semantic-acceptance.json").exists())
        # No weight file exists in this fixture. Path setup is not a bundle audit.

    def test_update_preserves_extras_and_exact_backup_with_private_permissions(self):
        current = self.seed({**self.paths, "media_root": "/old/offline", "baseline_commit": "keep",
                             "distribution": "keep", "api_key": "private-secret"})
        raw = self.config.read_bytes()
        value = save_configuration(self.workspace, self.paths, current["revision"])
        document = json.loads(self.config.read_bytes())
        self.assertEqual(document["api_key"], "private-secret")
        self.assertEqual(document["baseline_commit"], "keep")
        self.assertEqual(Path(value["backup_path"]).read_bytes(), raw)
        self.assertEqual(Path(value["backup_path"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private-secret", json.dumps(value))

    def test_unchanged_save_does_not_rewrite_or_make_backup(self):
        current = self.seed(self.paths)
        before = self.config.stat()
        value = save_configuration(self.workspace, self.paths, current["revision"])
        self.assertFalse(value["changed"])
        self.assertEqual(self.config.stat(), before)
        self.assertFalse(list(self.config.parent.glob("*.previous-*.json")))

    def test_changed_config_refuses_stale_confirmation_and_preserves_external_edit(self):
        current = self.seed(self.paths)
        self.config.write_text(json.dumps({**self.paths, "external": "preserve"}))
        raw = self.config.read_bytes()
        with self.assertRaisesRegex(ValueError, "重新读取"):
            save_configuration(self.workspace, self.paths, current["revision"])
        self.assertEqual(self.config.read_bytes(), raw)

    def test_malformed_existing_config_is_never_overwritten(self):
        self.config.parent.mkdir()
        for raw in (b"[1]", b"not JSON"):
            self.config.write_bytes(raw)
            with self.assertRaises(ValueError):
                read_configuration(self.workspace)
            with self.assertRaises(ValueError):
                save_configuration(self.workspace, self.paths, "missing")
            self.assertEqual(self.config.read_bytes(), raw)

    def test_bad_paths_do_not_create_config_or_run_folders(self):
        cases = [{**self.paths, key: value} for key in self.paths for value in ("", "relative", 3, "/bad\0path")]
        cases.extend([{**self.paths, "media_root": str(self.source)}, {**self.paths, "extra": "no"}])
        for paths in cases:
            with self.assertRaises(ValueError):
                save_configuration(self.workspace, paths, "missing")
            self.assertFalse(self.config.parent.exists())

    def test_incomplete_engine_and_bad_schema_are_rejected(self):
        required = Path(self.paths["engine_root"]) / ENGINE_FILES[1]
        required.unlink()
        with self.assertRaisesRegex(ValueError, "video-reference-analyst"):
            save_configuration(self.workspace, self.paths, "missing")
        required.write_text("fixture")
        schema = Path(self.paths["engine_root"]) / "schemas/artifacts/brief.schema.json"
        schema.write_text("[]")
        with self.assertRaisesRegex(ValueError, "Schema"):
            save_configuration(self.workspace, self.paths, "missing")

    def test_wrong_revision_and_malformed_model_lock_refused_without_weight_scan(self):
        lock = Path(self.paths["model_bundle_lock"])
        document = json.loads(lock.read_bytes())
        document["model_revision"] = "other"
        for raw in (json.dumps(document), "bad JSON", "[]"):
            lock.write_text(raw)
            with self.assertRaises(ValueError):
                save_configuration(self.workspace, self.paths, "missing")
            self.assertFalse(self.config.parent.exists())

    def test_redirected_config_directory_file_and_lock_are_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.config.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            read_configuration(self.workspace)
        with self.assertRaises(ValueError):
            save_configuration(self.workspace, self.paths, "missing")
        self.config.parent.unlink()
        self.config.parent.mkdir()
        target = outside / "private.json"
        target.write_text("private")
        self.config.symlink_to(target)
        with self.assertRaises(ValueError):
            save_configuration(self.workspace, self.paths, "missing")
        self.config.unlink()
        (self.config.parent / ".openmontage-engine.lock").symlink_to(target)
        with self.assertRaises(OSError):
            save_configuration(self.workspace, self.paths, "missing")
        self.assertEqual(target.read_text(), "private")

    def test_atomic_replace_failure_preserves_config_and_exact_backup(self):
        current = self.seed({**self.paths, "media_root": "/old"})
        raw = self.config.read_bytes()
        with mock.patch("scripts.openmontage_configuration.os.replace", side_effect=OSError("fixture failure")):
            with self.assertRaisesRegex(OSError, "fixture failure"):
                save_configuration(self.workspace, self.paths, current["revision"])
        self.assertEqual(self.config.read_bytes(), raw)
        self.assertEqual(len(list(self.config.parent.glob("openmontage-engine.previous-*.json"))), 1)
        self.assertFalse(list(self.config.parent.glob(".openmontage-engine-*")))

    def test_bridge_closed_parameters_packaging_and_no_agent_save_tool(self):
        from scripts.macos_app_bridge import _command
        from scripts.editing_blueprint import BlueprintError
        params = {"workspace_root": str(self.workspace)}
        self.assertEqual(_command({"command": "read_openmontage_configuration", "params": params})["revision"], "missing")
        value = _command({"command": "save_openmontage_configuration", "params": {
            **params, "paths": self.paths, "expected_revision": "missing"}})
        self.assertEqual(value["paths"], self.paths)
        for command in ("read_openmontage_configuration", "save_openmontage_configuration"):
            with self.assertRaises(BlueprintError):
                _command({"command": command, "params": {**params, "shell": "not a tool"}})
            for root in (None, 2):
                with self.assertRaises(BlueprintError):
                    _command({"command": command, "params": {"workspace_root": root}})
        project = Path(__file__).resolve().parents[1]
        self.assertIn("scripts/openmontage_configuration.py", (project / "packaging/macos-runtime-files.txt").read_text())
        self.assertNotIn("save_openmontage_configuration", (project / "scripts/montage_engine_mcp.py").read_text())
