import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import macos_app_bridge as bridge
from scripts import openmontage_preview as preview
from scripts.openmontage_resolve import plan_sha256


class OpenMontageWorkingCopyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.receipt = {"project": {"id": "target", "name": "Target"},
            "source_timeline": {"id": "source"},
            "working_timeline": {"id": "work", "name": "Duplicate", "index": 99}}
        self.current = {"id": "prior", "name": "Prior"}
        self.timeline = {"id": "source", "name": "Original"}
        self.rows = [{"id": "source", "name": "Original", "index": 1},
                     {"id": "work", "name": "Duplicate", "index": 4}]
        self.projects = ["Prior", "Target"]
        self.calls = []
        self.overrides = {}

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        key = (tool, action)
        if key in self.overrides:
            value = self.overrides[key]
            return copy.deepcopy(value() if callable(value) else value)
        if key == ("resolve_control", "launch"):
            return {"success": True}
        if key == ("project_manager", "probe_project_lifecycle"):
            return {"current_project": self.current, "projects": self.projects}
        if key == ("project_manager", "get_current"):
            return copy.deepcopy(self.current)
        if key == ("render", "is_rendering"):
            return {"rendering": False}
        if key == ("project_manager", "save"):
            return {"success": True}
        if key == ("project_manager", "load"):
            self.current = copy.deepcopy(self.receipt["project"])
            return {"success": True}
        if key == ("timeline", "list"):
            return {"timelines": copy.deepcopy(self.rows)}
        if key == ("timeline", "set_current"):
            row = next(row for row in self.rows if row["index"] == params["index"])
            self.timeline = {key: row[key] for key in ("id", "name")}
            return {"success": True}
        if key == ("timeline", "get_current"):
            return copy.deepcopy(self.timeline)
        raise AssertionError((tool, action, params))  # No creation/import/editorial actions.

    async def test_switch_saves_first_and_selects_actual_index_not_receipt_index(self):
        result = await preview.open_working_copy(self.call, self.receipt)
        self.assertEqual(result["status"], "opened_existing_working_copy")
        self.assertTrue(result["previous_project_saved"])
        self.assertNotIn("picture_verification", result)
        self.assertNotIn("final_film", result)
        actions = [(tool, action) for tool, action, _ in self.calls]
        self.assertLess(actions.index(("project_manager", "save")), actions.index(("project_manager", "load")))
        self.assertIn(("timeline", "set_current", {"index": 4}), self.calls)

    async def test_current_not_in_saved_folder_refuses_without_save_load_or_selection(self):
        for name in ("Untitled Project", "未命名项目", "用户自定但尚未入库名称"):
            with self.subTest(name=name):
                self.calls.clear()
                self.current = {"id": "transient", "name": name}
                self.projects = ["Target"]
                with self.assertRaisesRegex(ValueError, "先在 Resolve 手动保存"):
                    await preview.open_working_copy(self.call, self.receipt)
                self.assertFalse(any(action in {"save", "load", "set_current", "close", "delete"}
                                     for _, action, _ in self.calls))

    async def test_ambiguous_current_saved_name_refuses_before_mutation(self):
        self.projects = ["Prior", "Prior", "Target"]
        with self.assertRaisesRegex(ValueError, "未确认当前项目已保存"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action in {"save", "load", "set_current"} for _, action, _ in self.calls))

    async def test_current_target_does_not_save_or_reload(self):
        self.current = copy.deepcopy(self.receipt["project"])
        result = await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(result["project_switched"])
        self.assertFalse(result["previous_project_saved"])
        self.assertFalse(any(action in {"save", "load"} for _, action, _ in self.calls))

    async def test_project_manager_screen_loads_without_save_or_current_probe(self):
        self.current = None
        result = await preview.open_working_copy(self.call, self.receipt)
        self.assertTrue(result["project_switched"])
        self.assertFalse(result["previous_project_saved"])
        self.assertFalse(any(action == "save" for _, action, _ in self.calls))

    async def test_missing_or_duplicate_project_refuses_before_save(self):
        for projects in ([], ["Target", "Target"]):
            self.projects = projects
            self.calls.clear()
            with self.assertRaisesRegex(ValueError, "未找到唯一"):
                await preview.open_working_copy(self.call, self.receipt)
            self.assertFalse(any(action in {"save", "load", "set_current"} for _, action, _ in self.calls))

    async def test_same_name_different_project_identity_does_not_switch(self):
        self.current["name"] = "Target"
        with self.assertRaisesRegex(ValueError, "同名"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action in {"save", "load"} for _, action, _ in self.calls))

    async def test_render_in_progress_prevents_even_timeline_selection(self):
        self.overrides["render", "is_rendering"] = {"rendering": True}
        with self.assertRaisesRegex(ValueError, "正在渲染"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action in {"save", "load", "set_current"} for _, action, _ in self.calls))

    async def test_failed_save_never_loads(self):
        self.overrides["project_manager", "save"] = {"success": False}
        with self.assertRaisesRegex(ValueError, "保存失败"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action == "load" for _, action, _ in self.calls))

    async def test_current_project_changes_during_save_does_not_load(self):
        def save():
            self.current = {"id": "other", "name": "Other"}
            return {"success": True}
        self.overrides["project_manager", "save"] = save
        with self.assertRaisesRegex(ValueError, "保存期间"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action == "load" for _, action, _ in self.calls))

    async def test_failed_load_is_not_retried(self):
        self.overrides["project_manager", "load"] = {"success": False}
        with self.assertRaisesRegex(ValueError, "打开失败"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertEqual(sum(action == "load" for _, action, _ in self.calls), 1)

    async def test_successful_load_wrong_identity_never_selects_timeline(self):
        def load():
            self.current = {"id": "wrong", "name": "Target"}
            return {"success": True}
        self.overrides["project_manager", "load"] = load
        with self.assertRaisesRegex(ValueError, "身份或名称不匹配"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action == "set_current" for _, action, _ in self.calls))

    async def test_missing_duplicate_never_falls_back_to_original(self):
        self.rows = self.rows[:1]
        with self.assertRaisesRegex(ValueError, "工作副本未找到"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertFalse(any(action == "set_current" for _, action, _ in self.calls))

    async def test_false_selection_or_mismatched_readback_is_failure(self):
        for override, expected in (({"success": False}, "选择失败"), ({"success": True}, "实际当前时间线")):
            self.current = copy.deepcopy(self.receipt["project"])
            self.overrides["timeline", "set_current"] = override
            with self.assertRaisesRegex(ValueError, expected):
                await preview.open_working_copy(self.call, self.receipt)

    async def test_source_timeline_as_working_refuses_before_launch(self):
        self.receipt["working_timeline"]["id"] = "source"
        with self.assertRaisesRegex(ValueError, "身份"):
            await preview.open_working_copy(self.call, self.receipt)
        self.assertEqual(self.calls, [])

    async def test_unbound_legacy_plan_is_retired_before_connection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            job = root / "work/openmontage-app-test"
            job.mkdir(parents=True)
            plan = {"format": "openmontage-resolve-assembly-1", "shots": []}
            plan["plan_sha256"] = plan_sha256(plan)
            path = job / "assembly-plan.json"
            path.write_text(json.dumps(plan))
            with patch.object(preview, "stdio_client") as connect:
                with self.assertRaisesRegex(ValueError, "旧 MCP 已停用"):
                    await preview.run_open_working_copy(root, str(path), "stale")
                connect.assert_not_called()

    def test_bridge_is_closed_and_model_engine_does_not_expose_navigation(self):
        with tempfile.TemporaryDirectory() as folder:
            params = {"workspace_root": folder, "plan_path": "/exact/assembly-plan.json", "plan_sha256": "sha"}
            with patch.object(preview, "run_open_working_copy", new=AsyncMock(return_value={"status": "test"})) as run:
                result = bridge._command({"command": "open_openmontage_working_copy", "params": params})
                self.assertEqual(result, {"status": "test"})
                run.assert_awaited_once_with(Path(folder), params["plan_path"], "sha")
                with self.assertRaisesRegex(bridge.BlueprintError, "only"):
                    bridge._command({"command": "open_openmontage_working_copy", "params": {**params, "project_name": "guess"}})
                self.assertEqual(run.await_count, 1)
        source = (Path(__file__).resolve().parents[1] / "scripts/montage_engine_mcp.py").read_text()
        self.assertNotIn("open_openmontage_working_copy", source)
