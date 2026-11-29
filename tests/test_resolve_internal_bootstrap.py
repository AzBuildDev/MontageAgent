import asyncio
import json
from pathlib import Path
import tempfile
import sys
import types
import time
import hashlib
import os
import stat
import subprocess
import unittest
from unittest.mock import Mock, patch

from scripts import resolve_internal_bootstrap as fresh
from scripts import resolve_internal_host as host
from scripts import resolve_internal_transport as transport
from scripts import resolve_internal_connection as connection
from scripts.openmontage_resolve import plan_sha256
from scripts.resolve_internal_queue import FileQueue


class FreshConnectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        root_patch = patch.object(host, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.job = self.root / "work/openmontage-app-new"
        (self.job / "checkpoints").mkdir(parents=True)
        plan = {"format": "openmontage-resolve-assembly-1", "shots": [], "duration_seconds": 45}
        self.sha = plan_sha256(plan)
        plan["plan_sha256"] = self.sha
        self.plan = self.job / "assembly-plan.json"
        self.plan.write_text(json.dumps(plan))
        for name in ("asset_manifest.json", "edit_decisions.json", "checkpoints/assets.json", "checkpoints/edit.json"):
            (self.job / name).write_text("{}")
        self.binding = fresh.binding(self.root, str(self.plan), self.sha, host._read_source)
        self.context = fresh.context(str(self.plan), self.sha)

    def test_no_receipt_is_valid_but_changed_packet_is_not(self):
        host.verify_business_binding(self.binding, self.context)
        (self.job / "edit_decisions.json").write_text('{"changed": true}')
        with self.assertRaises(host.HostError):
            host.verify_business_binding(self.binding, self.context)

    def test_attempt_blocks_replay_even_without_receipt(self):
        (self.job / "execution-attempt.json").write_text('{"status":"execution_failed_requires_inspection"}')
        with self.assertRaisesRegex(ValueError, "already attempted"):
            host.verify_business_binding(self.binding, self.context)

    def test_receipt_or_recovery_or_symlink_blocks_fresh(self):
        for name in ("resolve-receipt.json", "native-recovery-intent.json", "native-recovery-current.json"):
            target = self.job / name
            target.symlink_to(self.job / "absent")
            with self.assertRaises(ValueError):
                fresh.load_fresh_plan(self.root, str(self.plan), self.sha)
            target.unlink()
        with self.assertRaises(ValueError):
            fresh.load_fresh_plan(self.root, str(self.plan), "a" * 64)

    def resolve(self, database=None):
        resolve = Mock()
        manager = resolve.GetProjectManager.return_value
        manager.GetCurrentDatabase.return_value = database or {"DbType": "Disk", "DbName": "Local"}
        manager.GetCurrentProject.return_value = None
        return resolve

    def test_empty_local_project_allowed_cloud_unknown_rejected(self):
        self.assertIsNone(fresh.native_context(self.resolve())["project_id"])
        for database in ({"DbType": "Cloud", "DbName": "Cloud"}, {"DbName": "unknown"}):
            with self.assertRaisesRegex(ValueError, "local Disk"):
                fresh.native_context(self.resolve(database))

    def test_software_bootstrap_requires_exact_empty_local_project(self):
        directory = self.root / ("resolve-connection-" + "a" * 32)
        directory.mkdir()
        launcher = directory / "console_launcher.py"
        launcher.write_text("verified launcher")
        name = "_mcp_Montage_Connection_" + "a" * 32
        attempt = directory / "software-bootstrap-attempt.json"
        record = {"project_name": name, "launcher_sha256": hashlib.sha256(launcher.read_bytes()).hexdigest()}
        attempt.write_text(json.dumps(record))
        resolve = self.resolve()
        project = Mock()
        resolve.GetProjectManager.return_value.GetCurrentProject.return_value = project
        project.GetName.return_value = name
        project.GetTimelineCount.return_value = 0
        folder = project.GetMediaPool.return_value.GetRootFolder.return_value
        folder.GetClipList.return_value = []
        folder.GetSubFolderList.return_value = []
        fresh.verify_software_bootstrap(resolve, directory)
        for method, bad, good in [(project.GetName, "user project", name),
                (project.GetTimelineCount, 1, 0), (folder.GetClipList, ["clip"], []),
                (folder.GetSubFolderList, ["folder"], [])]:
            method.return_value = bad
            with self.assertRaises(ValueError):
                fresh.verify_software_bootstrap(resolve, directory)
            method.return_value = good
        resolve.GetProjectManager.return_value.GetCurrentDatabase.return_value = {"DbType": "Cloud", "DbName": "Cloud"}
        with self.assertRaisesRegex(ValueError, "local Disk"):
            fresh.verify_software_bootstrap(resolve, directory)
        resolve.GetProjectManager.return_value.GetCurrentDatabase.return_value = {"DbType": "Disk", "DbName": "Local"}
        launcher.write_text("changed")
        with self.assertRaisesRegex(ValueError, "evidence changed"):
            fresh.verify_software_bootstrap(resolve, directory)

    def test_real_queue_fresh_verification_and_context_change(self):
        resolve = self.resolve()
        server = Mock()
        server.get_resolve.return_value = resolve
        with FileQueue.create(self.root / "queue", context=self.context,
                allowlist={transport.BUSINESS_TOOL: ["inspect_live", "assemble"]}) as queue:
            controller = host.InternalHost(resolve, Mock(), queue, server,
                session_sha256=queue.session_sha256, code_guard=lambda: None,
                business_binding=self.binding)
            params = {"plan_path": str(self.plan), "plan_sha256": self.sha}
            queue.submit(transport.BUSINESS_TOOL, "inspect_live", params)
            response = queue.process_one(controller._context, controller._dispatch)
            self.assertEqual(response["status"], "ok")
            self.assertEqual(response["result"]["status"], "first_assembly_ready")
            resolve.GetProjectManager.return_value.GetCurrentDatabase.return_value = {
                "DbType": "Disk", "DbName": "Other"}
            queue.submit(transport.BUSINESS_TOOL, "assemble", params)
            response = queue.process_one(controller._context, controller._dispatch)
            self.assertEqual(response["status"], "context_unverified")
            server.project_manager.assert_not_called()

    def test_native_call_injection_is_scoped_and_reset_on_failure(self):
        async def call(*args):
            pass
        async def fail(*args):
            self.assertIs(transport.native_business_call(), call)
            raise ValueError("injected failure")
        with patch.object(transport, "_execute_business_with_call", side_effect=fail):
            with self.assertRaisesRegex(ValueError, "injected"):
                asyncio.run(transport.execute_business_with_call(call, self.root, "assemble",
                    {"plan_path": str(self.plan), "plan_sha256": self.sha}))
        self.assertIsNone(transport.native_business_call())

    def test_chinese_plan_does_not_use_process_text_encoding(self):
        plan = json.loads(self.plan.read_bytes())
        plan["title"] = "雪岸与小镇"
        plan["plan_sha256"] = plan_sha256(plan)
        self.plan.write_bytes(json.dumps(plan, ensure_ascii=False).encode("utf-8"))
        with patch.object(Path, "read_text", side_effect=AssertionError("locale text read")):
            _, actual = fresh.load_fresh_plan(self.root, str(self.plan), plan["plan_sha256"])
        self.assertEqual(actual["title"], "雪岸与小镇")

    def test_job_receipts_remain_private_with_resolve_umask_zero(self):
        from scripts.candidate_geometry_plan import write_json
        path = self.job / "private-test.json"
        previous = os.umask(0)
        try:
            write_json(path, {"status": "test"})
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_native_semantic_readback_has_no_numerical_runtime_dependency(self):
        code = """import importlib.abc, sys
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in {'numpy', 'torch', 'transformers'}:
   raise ImportError('numerical runtime forbidden')
sys.meta_path.insert(0, Block())
from scripts.retrieval_v2_semantic_readback import _open_immutable, _segment_conflicts
from scripts.semantic_acceptance import segment_semantics
from scripts.openmontage_resolve import build_assembly_plan
assert 'numpy' not in sys.modules
"""
        result = subprocess.run([sys.executable, "-B", "-c", code],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])

    def test_only_exact_drx_confirmation_is_passthrough(self):
        value = {"status": "confirmation_required", "confirm_token": "a" * 32,
                 "error": {"code": "CONFIRMATION_REQUIRED", "category": "pending_user_decision"}}
        self.assertTrue(host._pending_drx_confirmation("timeline_item_color", "safe_apply_drx", value))
        self.assertFalse(host._pending_drx_confirmation("project_manager", "safe_apply_drx", value))
        for changed in ({"confirm_token": "not-token"}, {"status": "failed"},
                        {"error": {"code": "OTHER", "category": "pending_user_decision"}}):
            self.assertFalse(host._pending_drx_confirmation("timeline_item_color", "safe_apply_drx", {**value, **changed}))

    def test_session_modules_are_not_reused_via_package_attributes(self):
        import scripts
        name = "scripts._montage_test_session_module"
        first = types.ModuleType(name)
        sys.modules[name] = first
        scripts._montage_test_session_module = first
        try:
            host._forget_modules({name})
            self.assertNotIn(name, sys.modules)
            self.assertFalse(hasattr(scripts, "_montage_test_session_module"))
            scripts._montage_test_session_module = first
            host._clear_orphan_script_attributes()
            self.assertFalse(hasattr(scripts, "_montage_test_session_module"))
        finally:
            sys.modules.pop(name, None)
            if hasattr(scripts, "_montage_test_session_module"):
                del scripts._montage_test_session_module

    def failed_origin(self):
        directory = self.root / "work" / ("resolve-connection-" + "a" * 32) / "session"
        directory.parent.mkdir()
        params = {"plan_path": str(self.plan), "plan_sha256": self.sha}
        with FileQueue.create(directory, context=self.context,
                allowlist={transport.BUSINESS_TOOL: ["inspect_live", "assemble"]}) as queue:
            queue.submit(transport.BUSINESS_TOOL, "inspect_live", params)
            queue.process_one(lambda: self.context, lambda *_: {
                "status": "first_assembly_ready", "native_context": fresh.native_context(self.resolve())})
            queue.submit(transport.BUSINESS_TOOL, "assemble", params)
            def fail(*args):
                raise ValueError("failure")
            queue.process_one(lambda: self.context, fail)
            queue.publish_host_record("stopped", {"status": "failed"})
            origin = {"session_directory": str(directory), "session_sha256": queue.session_sha256}
        (self.job / "execution-attempt.json").write_text(json.dumps({
            "status": "execution_failed_requires_inspection", "plan_sha256": self.sha}))
        return origin

    def test_failed_readback_cannot_mutate_and_preserves_original_unknown(self):
        origin = self.failed_origin()
        directory = Path(origin["session_directory"])
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        binding = fresh.failed_binding(self.root, str(self.plan), self.sha, origin, host._read_source)
        resolve = self.resolve()
        server = Mock()
        server.get_resolve.return_value = resolve
        server.project_manager.return_value = {"projects": ["Existing"]}
        with FileQueue.create(self.root / "recovery", context=self.context,
                allowlist={transport.BUSINESS_TOOL: ["inspect_live"]}) as queue:
            controller = host.InternalHost(resolve, Mock(), queue, server,
                session_sha256=queue.session_sha256, code_guard=lambda: None,
                business_binding=binding)
            params = {"plan_path": str(self.plan), "plan_sha256": self.sha}
            with self.assertRaises(host.HostError):
                controller._dispatch_business("assemble", params)
            with patch.object(fresh, "inspect_library_projects", return_value=[{"folder": [], "name": "Existing"}]):
                result = controller._dispatch_business("inspect_live", params)
            self.assertTrue(result["target_project_absent"])
            self.assertTrue(controller._context_changing_dispatched)
            server.project_manager.assert_not_called()
            with patch.object(fresh, "inspect_library_projects", return_value=[
                    {"folder": ["DifferentFolder"], "name": result["target_project"]}]):
                with self.assertRaisesRegex(host.HostError, "may have created"):
                    controller._dispatch_business("inspect_live", params)
        self.assertEqual(before, {p.name: p.read_bytes() for p in directory.iterdir()})
        with self.assertRaisesRegex(ValueError, "already attempted"):
            fresh.load_fresh_plan(self.root, str(self.plan), self.sha)

    def test_library_readback_finds_other_folders_and_restores_selection(self):
        class Manager:
            path = ["Selected"]
            projects = {(): ["RootProject"], ("Selected",): [], ("Hidden",): ["Target"]}
            def GetCurrentDatabase(self): return {"DbType": "Disk", "DbName": "Local"}
            def GetCurrentProject(self): return None
            def GetCurrentFolder(self): return self.path[-1] if self.path else "Root"
            def GetProjectListInCurrentFolder(self): return self.projects[tuple(self.path)]
            def GetFolderListInCurrentFolder(self): return ["Selected", "Hidden"] if not self.path else []
            def GotoParentFolder(self):
                if not self.path: return False
                self.path = self.path[:-1]
                return True
            def GotoRootFolder(self):
                self.path = []
                return True
            def OpenFolder(self, name):
                if tuple([*self.path, name]) not in self.projects: return False
                self.path = [*self.path, name]
                return True
        manager = Manager()
        resolve = Mock()
        resolve.GetProjectManager.return_value = manager
        rows = fresh.inspect_library_projects(resolve)
        self.assertIn({"folder": ["Hidden"], "name": "Target"}, rows)
        self.assertEqual(manager.path, ["Selected"])
        manager.GotoParentFolder = lambda: False
        with self.assertRaises(ValueError):
            fresh.inspect_library_projects(resolve)

    def test_recovery_marker_never_unlocks_ready_or_pending_results(self):
        origin = self.failed_origin()
        binding = fresh.failed_binding(self.root, str(self.plan), self.sha, origin, host._read_source)
        folder = self.root / "work" / ("resolve-connection-" + "b" * 32)
        folder.mkdir()
        with FileQueue.create(folder / "session", context=self.context,
                allowlist={transport.BUSINESS_TOOL: ["inspect_live"]}) as queue:
            connection._new(folder / "recovery-origin.json", origin)
            launcher = folder / "console_launcher.py"
            connection._new(launcher, b"# test\n")
            connection._new(folder / "connection.json", {
                "format": connection.FORMAT, "session_id": queue.session_id,
                "session_sha256": queue.session_sha256, "plan_path": str(self.plan),
                "plan_sha256": self.sha, "launcher_sha256": hashlib.sha256(launcher.read_bytes()).hexdigest()})
            connection._new(self.root / "work" / transport.CONFIG_FILENAME, {
                "format": "resolve-internal-transport-1", "session_directory": str(queue.directory),
                "session_sha256": queue.session_sha256, "client_code_sha256": transport.client_code_sha256()})
            queue.publish_host_record("started", {"started_at": time.time() - 1, "expires_at": time.time() + 60})
            queue.publish_host_record("stopped", {"status": "readback_finished"})
            params = {"plan_path": str(self.plan), "plan_sha256": self.sha}
            ready = {"status": "first_assembly_ready", "context": self.context,
                     "native_context": fresh.native_context(self.resolve()), "final_film": False}
            queue.submit(transport.BUSINESS_TOOL, "inspect_live", params)
            queue.process_one(lambda: self.context, lambda *_: ready)
            self.assertFalse(connection.inspect(self.root)["can_prepare"])
            recovered = {**ready, "status": "first_assembly_failed_no_project",
                "target_project_absent": True, "target_project": "_mcp_new",
                "native_project_names": [], "library_coverage": "all_folders",
                "failed_request_id": binding["failed_request_id"]}
            queue.submit(transport.BUSINESS_TOOL, "inspect_live", params)
            queue.process_one(lambda: self.context, lambda *_: recovered)
            self.assertTrue(connection.inspect(self.root)["can_prepare"])
            queue.submit(transport.BUSINESS_TOOL, "inspect_live", params)
            self.assertFalse(connection.inspect(self.root)["can_prepare"])


if __name__ == "__main__":
    unittest.main()
