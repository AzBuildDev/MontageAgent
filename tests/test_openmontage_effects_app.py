import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import macos_app_bridge as bridge, openmontage_effects as effects
from tests import test_openmontage_effects as fixtures


class EffectsAppReadbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.job = self.workspace / "work/openmontage-app-test"
        self.preparation = self.job / "effects-test"
        self.preparation.mkdir(parents=True)
        self.path = self.preparation / "operation.json"
        self.sha = "a" * 64
        self.value = {"job_id": self.job.name, "plan_sha256": self.sha,
            "receipt_path": str(self.path), "status": "effects_prepared_pending_native_import",
            "effects": [{"after_cut": 1}]}
        effects.write_json(self.path, self.value)
        effects.write_json(self.job / "effects-preparation-current.json", {"receipt_path": str(self.path)})

    def test_latest_preparation_and_single_attempt_status_are_distinct(self):
        state = effects.effects_state(self.job, self.sha)
        self.assertEqual(state["effects_prepared_count"], 1)
        self.assertNotIn("effects_execution_status", state)
        attempt = self.preparation / "import-attempt.json"
        effects.write_json(attempt, {**self.value, "receipt_path": str(attempt), "status": "started"})
        self.assertEqual(effects.effects_state(self.job, self.sha)["effects_execution_status"], "started")
        published = self.preparation / "effect-job-attempt.json"
        effects.write_json(published, {**self.value, "receipt_path": str(published),
            "status": "effects_variant_pending_review", "canonical_job_created": True, "effects_job_id": "child"})
        self.assertEqual(effects.effects_state(self.job, self.sha)["effects_job_id"], "child")
        effects.write_json(published, {**self.value, "receipt_path": str(published),
            "status": "failed_requires_inspection", "canonical_job_created": False})
        state = effects.effects_state(self.job, self.sha)
        self.assertEqual(state["effects_execution_status"], "failed_requires_inspection")
        self.assertNotIn("effects_job_id", state)

    def test_cross_job_plan_and_linked_preparations_rejected(self):
        for key, value in (("job_id", "other"), ("plan_sha256", "other"), ("receipt_path", "/other/operation.json")):
            effects.write_json(self.path, {**self.value, key: value})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "different job"):
                effects.effects_state(self.job, self.sha)
        effects.write_json(self.path, self.value)
        other = self.workspace / "other"
        other.mkdir()
        outside = other / "operation.json"
        effects.write_json(outside, self.value)
        effects.write_json(self.job / "effects-preparation-current.json", {"receipt_path": str(outside)})
        with self.assertRaisesRegex(ValueError, "remain in this job"):
            effects.effects_state(self.job, self.sha)
        linked = self.job / "effects-link"
        linked.symlink_to(other, target_is_directory=True)
        effects.write_json(self.job / "effects-preparation-current.json", {"receipt_path": str(linked / "operation.json")})
        with self.assertRaisesRegex(ValueError, "remain in this job"):
            effects.effects_state(self.job, self.sha)

    def test_bridge_closed_options_do_not_expose_author_or_import_passthrough(self):
        cases = [("inspect_openmontage_effects", "duration_frames", 12, "run_dissolve_inspection"),
            ("prepare_openmontage_effects", "requests", [{"after_cut": 1, "kind": "cross_dissolve", "duration_frames": 12}], "run_dissolve_preparation"),
            ("execute_openmontage_effects", "effects_receipt_path", str(self.path), "run_dissolve_execution")]
        for command, option, value, function in cases:
            params = {"workspace_root": str(self.workspace), "plan_path": str(self.job / "assembly-plan.json"),
                "plan_sha256": self.sha, option: value}
            with self.subTest(command=command), patch.object(effects, function, new=AsyncMock(return_value={"status": "fixture"})) as run:
                self.assertEqual(bridge._command({"command": command, "params": params}), {"status": "fixture"})
                self.assertEqual(run.await_args.args, (self.workspace, params["plan_path"], self.sha, value))
                run.reset_mock()
                for extra in ("output_path", "tool", "timeline_id", "confirm_token"):
                    with self.assertRaisesRegex(ValueError, "exact job"):
                        bridge._command({"command": command, "params": {**params, extra: "untrusted"}})
                run.assert_not_awaited()

    def test_retired_execution_preserves_consumed_or_superseded_preparation(self):
        import asyncio
        with patch.object(effects, "load_job", return_value=(self.job, {}, {})), patch.object(effects, "stdio_client") as connect:
            for path in (str(self.preparation / "older.json"), str(self.path)):
                if path == str(self.path):
                    attempt = self.preparation / "import-attempt.json"
                    effects.write_json(attempt, {**self.value, "receipt_path": str(attempt), "status": "failed_requires_inspection"})
                before={p:p.read_bytes() for p in self.preparation.rglob('*') if p.is_file()}
                with self.assertRaisesRegex(ValueError, "旧 MCP 已停用"):
                    asyncio.run(effects.run_dissolve_execution(self.workspace, "plan", self.sha, path))
                self.assertEqual(before,{p:p.read_bytes() for p in self.preparation.rglob('*') if p.is_file()})
            connect.assert_not_called()


class EffectsAppInspectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = fixtures.DissolveFixture()
        self.fixture.setUp()
        self.geometry = [{"transform": {}, "crop": {}} for _ in range(3)]
        self.checked = {"candidates": [{"picture_repair": {"transform_after": {}, "crop_after": {}}} for _ in range(3)]}
        self.basis = (self.fixture.current, self.fixture.candidates, self.geometry)

    async def inspect(self, *, basis=None):
        with (patch.object(effects, "checked_picture", return_value=self.checked),
              patch.object(effects, "inspect_live", new=AsyncMock(side_effect=basis or [self.basis] * 2)),
              patch.object(effects, "indexed_limits", return_value=self.fixture.limits)):
            call = AsyncMock(return_value={"clips": self.fixture.media})
            result = await effects.inspect_dissolve_choices(call, Path("/work/job"), {"plan_sha256": "sha"}, self.fixture.receipt, 12)
            self.assertEqual(call.await_args.args, ("media_pool", "phase18a_inventory_snapshot"))
            self.assertFalse(result["live_timeline_modified"])
            return result

    async def test_read_only_choices_report_handles_and_do_not_author(self):
        result = await self.inspect()
        self.assertEqual([row["after_cut"] for row in result["choices"]], [1, 2])
        self.assertTrue(all(row["eligible"] for row in result["choices"]))
        self.fixture.limits["clip:attempt:0"]["end_seconds"] = 3
        result = await self.inspect()
        self.assertFalse(result["choices"][0]["eligible"])
        self.assertIn("insufficient indexed source handles", result["choices"][0]["reason"])
        self.assertTrue(result["choices"][1]["eligible"])

    async def test_changed_picture_and_pending_parent_are_not_eligible(self):
        changed = copy.deepcopy(self.basis)
        changed[0]["end_frame"] += 1
        with self.assertRaisesRegex(ValueError, "parent changed"):
            await self.inspect(basis=[self.basis, changed])
        self.geometry[0]["transform"] = {"RotationAngle": 90}
        with self.assertRaisesRegex(ValueError, "geometry changed"):
            await self.inspect()
        with patch.object(effects, "checked_picture", return_value=None):
            with self.assertRaisesRegex(ValueError, "parent picture checks"):
                await effects.inspect_dissolve_choices(AsyncMock(), Path("/work/job"), {}, self.fixture.receipt, 12)


if __name__ == "__main__":
    unittest.main()
