import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest import mock

from scripts.macos_environment import inspect_environment


class EnvironmentInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.resolve = self.root / "Resolve.app"

    def inspect(self):
        with mock.patch("scripts.macos_environment.shutil.which", return_value=None), \
             mock.patch("scripts.macos_environment.importlib.util.find_spec", return_value=None):
            return inspect_environment(self.root, resolve_app=self.resolve)

    def test_missing_paths_have_actions_without_creating_directories(self):
        before = list(self.root.rglob("*"))
        report = self.inspect()
        self.assertEqual(list(self.root.rglob("*")), before)
        self.assertTrue(all(row["status"] == "missing" and row["action"] for row in report["items"]))
        self.assertIn("python_version", report)
        self.assertNotIn("editing_authorized", report)
        self.assertTrue({"python_mcp", "python_pydantic"}.issubset({row["id"] for row in report["items"]}))

    def test_present_files_are_presence_not_database_or_weight_validation(self):
        config_dir = self.root / "config"
        config_dir.mkdir()
        engine = self.root / "engine"
        (engine / "pipeline_defs").mkdir(parents=True)
        (engine / "pipeline_defs/documentary-montage.yaml").write_text("fixture")
        media = self.root / "media"
        media.mkdir()
        lock = self.root / "lock.json"
        lock.write_text("not a verified model lock")
        database = self.root / "index/semantic-index.sqlite"
        database.parent.mkdir()
        database.write_bytes(b"not a database")
        contract = database.parent / "RETRIEVAL_V2_CONTRACT.json"
        contract.write_text("not a verified contract")
        (self.root / "semantic_databases").mkdir()
        (self.root / "semantic_databases/native-video-retrieval-v2-active.json").write_text(
            json.dumps({"database_path": str(database)}))
        (config_dir / "openmontage-engine.json").write_text(json.dumps({
            "engine_root": str(engine), "media_root": str(media), "model_bundle_lock": str(lock),
            "api_key": "DO_NOT_ECHO_SECRET"}))
        (self.resolve / "Contents").mkdir(parents=True)
        with (self.resolve / "Contents/Info.plist").open("wb") as stream:
            plistlib.dump({"CFBundleShortVersionString": "21.1.0"}, stream)
        before = {path: path.stat().st_mtime_ns for path in self.root.rglob("*")}
        report = self.inspect()
        rows = {row["id"]: row for row in report["items"]}
        for key in ("engine", "media", "model_lock", "retrieval", "resolve"):
            self.assertEqual(rows[key]["status"], "present")
        self.assertIn("尚未检查脚本连接", rows["resolve"]["detail"])
        self.assertNotIn("DO_NOT_ECHO_SECRET", json.dumps(report))
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.root.rglob("*")}, before)
        self.assertFalse(Path(str(database) + "-wal").exists())

    def test_malformed_configs_and_relative_paths_never_use_cwd(self):
        (self.root / "config").mkdir()
        config = self.root / "config/openmontage-engine.json"
        for value in ("invalid", "[]", json.dumps({"engine_root": "relative", "media_root": 2})):
            config.write_text(value)
            rows = {row["id"]: row for row in self.inspect()["items"]}
            self.assertEqual(rows["engine"]["status"], "missing")
            self.assertEqual(rows["media"]["status"], "missing")

    def test_bridge_command_is_read_only_and_packaged(self):
        from scripts.macos_app_bridge import _command
        before = list(self.root.rglob("*"))
        with mock.patch("scripts.macos_app_bridge.inspect_environment", wraps=inspect_environment):
            report = _command({"command": "inspect_environment", "params": {
                "workspace_root": str(self.root), "run_root": str(self.root / "not-created")}})
        self.assertTrue(report["items"])
        self.assertEqual(list(self.root.rglob("*")), before)
        root = Path(__file__).resolve().parents[1]
        self.assertIn("scripts/macos_environment.py", (root / "packaging/macos-runtime-files.txt").read_text().splitlines())
