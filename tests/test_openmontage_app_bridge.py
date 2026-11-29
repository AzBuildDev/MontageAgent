import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import macos_app_bridge as bridge
from scripts.openmontage_resolve import plan_sha256


class OpenMontageAppBridgeTests(unittest.TestCase):
    def test_job_readback_reports_global_pending_without_changing_it(self):
        params = {'workspace_root': str(self.workspace)}
        self.assertFalse(bridge._list_openmontage_jobs(params, self.workspace)['native_write_pending'])
        for name in ('.resolve-active-native-write.json', '.resolve-official-native-session.json'):
            marker = self.workspace/'work'/name
            marker.write_text('retained authority')
            self.assertTrue(bridge._list_openmontage_jobs(params, self.workspace)['native_write_pending'])
            self.assertEqual(marker.read_text(), 'retained authority')
            marker.unlink()

    def test_guidance_is_fixed_read_only_and_rejects_extra_paths(self):
        params = {"workspace_root": str(self.workspace), "section": "idea"}
        with patch("scripts.openmontage_project.project_guidance", return_value={"section": "idea"}) as read:
            result = bridge._command({"command": "read_openmontage_guidance", "params": params})
            self.assertEqual(result, {"section": "idea"})
            read.assert_called_once_with(self.workspace, "idea")
            with self.assertRaisesRegex(bridge.BlueprintError, "only"):
                bridge._command({"command": "read_openmontage_guidance", "params": {**params, "path": "/etc/passwd"}})
            self.assertEqual(read.call_count, 1)

    def test_async_group_error_keeps_actionable_cause(self):
        failure = ExceptionGroup("outer", [ExceptionGroup("inner", [ValueError("native source range differs")])])
        with patch.object(bridge, "_command", side_effect=failure):
            result = json.loads(bridge.handle_line('{"command":"execute_openmontage_edit","params":{}}'))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["message"], "native source range differs")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        (self.workspace / "work").mkdir()
        self.packet = ({"assets": []}, {"cuts": []}, {"stage": "assets"}, {"stage": "edit"})
        self.plan = {"format": "openmontage-resolve-assembly-1", "shots": [{}], "duration_seconds": 3.0,
                     "semantic_confirmation_required": False, "deferred_components": ["end_tag"]}
        self.plan["plan_sha256"] = plan_sha256(self.plan)

    def prepare(self):
        with (patch.object(bridge, "_openmontage_packet", return_value=self.packet),
              patch("scripts.openmontage_resolve.build_assembly_plan", return_value=self.plan),
              patch("scripts.semantic_acceptance.load_semantic_policy", return_value={"user": True})):
            return bridge._prepare_openmontage_edit_command(
                {"workspace_root": str(self.workspace), "project_path": str(self.workspace / "upstream")}, self.workspace)

    def test_prepare_writes_packet_but_never_executes(self):
        with patch("scripts.openmontage_resolve.execute_assembly_plan", new_callable=AsyncMock) as execute:
            result = self.prepare()
        execute.assert_not_called()
        self.assertFalse(result["editing_authorized"])
        self.assertFalse(result["semantic_confirmation_required"])
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        self.assertEqual(jobs[0]["status"], "assembly_plan_ready")
        self.assertEqual(jobs[0]["plan_path"], result["plan_path"])
        Path(result["plan_path"]).write_text(json.dumps({**self.plan, "duration_seconds": 4}))
        with self.assertRaisesRegex(bridge.BlueprintError, "changed"):
            bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)

    def test_jobs_follow_plan_time_not_uuid_or_recent_render_activity(self):
        paths = []
        for name, stamp in (("openmontage-app-zzz-old", 100), ("openmontage-app-aaa-new", 200)):
            output = self.workspace / "work" / name
            output.mkdir()
            plan = output / "assembly-plan.json"
            plan.write_text(json.dumps(self.plan))
            os.utime(plan, ns=(stamp, stamp))
            paths.append(plan)
        old_output = paths[0].parent
        (old_output / "later-diagnostic.txt").write_text("not a new plan")
        os.utime(old_output, ns=(900, 900))
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        self.assertEqual([job["plan_path"] for job in jobs], [str(path) for path in paths])
        self.assertEqual(jobs[-1]["job_id"], "openmontage-app-aaa-new")

    def test_equal_plan_times_have_stable_order_and_skip_non_jobs(self):
        for name in ("openmontage-app-b", "openmontage-app-a"):
            output = self.workspace / "work" / name
            output.mkdir()
            plan = output / "assembly-plan.json"
            plan.write_text(json.dumps(self.plan))
            os.utime(plan, ns=(100, 100))
        (self.workspace / "work" / "openmontage-app-empty").mkdir()
        (self.workspace / "work" / "openmontage-app-link").symlink_to(
            self.workspace / "work" / "openmontage-app-a", target_is_directory=True)
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        self.assertEqual([job["job_id"] for job in jobs], ["openmontage-app-a", "openmontage-app-b"])

    def test_ordinary_import_preserves_direction_and_coverage_without_approval(self):
        project = self.workspace / "upstream"
        project.mkdir()
        brief = {"direction": "quiet coast", "metadata": {"coverage_gap": "no mountain"}}
        scenes = {"scenes": [{"id": "coast", "start_seconds": 0, "end_seconds": 3}]}
        for name, value in (("brief", brief), ("scene_plan", scenes)):
            (project / (name + ".json")).write_text(json.dumps(value))
        with patch("scripts.openmontage_project.validate_documents") as validate:
            result = self.prepare()
        self.assertEqual(validate.call_args.args[1], {"brief": brief, "scene_plan": scenes,
            "asset_manifest": self.packet[0], "edit_decisions": self.packet[1]})
        output = Path(result["plan_path"]).parent
        self.assertEqual(json.loads((output / "brief.json").read_text()), brief)
        self.assertEqual(json.loads((output / "scene_plan.json").read_text()), scenes)
        self.assertEqual(json.loads((output / "checkpoints/assets.json").read_text()), self.packet[2])

    def test_partial_or_invalid_direction_import_does_not_create_a_job(self):
        project = self.workspace / "upstream"
        project.mkdir()
        for name in ("brief", "scene_plan"):
            with self.subTest(name=name):
                file = project / (name + ".json")
                file.write_text("{}")
                with self.assertRaises((bridge.BlueprintError, FileNotFoundError)):
                    self.prepare()
                file.unlink()
        for name in ("brief", "scene_plan"):
            (project / (name + ".json")).write_text("{}")
        with patch("scripts.openmontage_project.validate_documents", side_effect=ValueError("invalid direction")):
            with self.assertRaisesRegex(ValueError, "invalid direction"):
                self.prepare()
        self.assertEqual(list((self.workspace / "work").iterdir()), [])

    def test_wrong_hash_does_not_attempt_resolve_and_failure_not_repeatable(self):
        result = self.prepare()
        params = {"workspace_root": str(self.workspace), "plan_path": result["plan_path"], "plan_sha256": "0" * 64}
        with patch("scripts.openmontage_resolve.execute_assembly_plan", new_callable=AsyncMock) as execute:
            with self.assertRaisesRegex(bridge.BlueprintError, "approved plan"):
                bridge._execute_openmontage_edit_command(params, self.workspace)
        execute.assert_not_called()
        self.assertFalse(Path(result["plan_path"]).with_name("execution-attempt.json").exists())
        params["plan_sha256"] = result["plan_sha256"]
        with patch("scripts.resolve_production_backend.execute_official_business", new_callable=AsyncMock,
                   side_effect=ValueError("live operation failed")) as execute:
            with self.assertRaisesRegex(ValueError, "live operation"):
                bridge._execute_openmontage_edit_command(params, self.workspace)
            with self.assertRaisesRegex(bridge.BlueprintError, "already executed"):
                bridge._execute_openmontage_edit_command(params, self.workspace)
        self.assertEqual(execute.await_count, 1)
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        self.assertEqual(jobs[0]["status"], "execution_failed_requires_inspection")
        self.assertEqual(jobs[0]["execution_failure_message"], "live operation failed")
        record = Path(jobs[0]["execution_record_path"])
        self.assertEqual(record, Path(result["plan_path"]).with_name("execution-attempt.json"))
        self.assertEqual(json.loads(record.read_text())["failure_message"], "live operation failed")

    def test_old_failed_receipt_has_no_invented_cause_and_readback_is_readonly(self):
        result = self.prepare()
        record = Path(result["plan_path"]).with_name("execution-attempt.json")
        record.write_text(json.dumps({"status": "execution_failed_requires_inspection", "plan_sha256": result["plan_sha256"]}))
        before = record.read_bytes()
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        self.assertEqual(jobs[0]["execution_record_path"], str(record))
        self.assertNotIn("execution_failure_message", jobs[0])
        self.assertEqual(record.read_bytes(), before)

    def test_group_failure_records_leaf_cause_without_permitting_reexecution(self):
        result = self.prepare()
        params = {"workspace_root": str(self.workspace), "plan_path": result["plan_path"], "plan_sha256": result["plan_sha256"]}
        failure = ExceptionGroup("outer", [ValueError("source range changed"), RuntimeError("Resolve not connected")])
        with patch("scripts.resolve_production_backend.execute_official_business", new_callable=AsyncMock, side_effect=failure) as execute:
            with self.assertRaises(ExceptionGroup):
                bridge._execute_openmontage_edit_command(params, self.workspace)
            with self.assertRaisesRegex(bridge.BlueprintError, "already executed"):
                bridge._execute_openmontage_edit_command(params, self.workspace)
        self.assertEqual(execute.await_count, 1)
        job = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"][0]
        self.assertEqual(job["execution_failure_message"], "source range changed; Resolve not connected")

    def test_official_attempt_allows_fresh_gate_and_serializes_dispatch(self):
        result=self.prepare()
        params={'workspace_root':str(self.workspace),'plan_path':result['plan_path'],'plan_sha256':result['plan_sha256']}
        from scripts.resolve_internal_bootstrap import load_fresh_plan
        from scripts.resolve_task_backend import _task_lock
        async def official(workspace, action, binding):
            job, _=load_fresh_plan(workspace,binding['plan_path'],binding['plan_sha256'])
            self.assertEqual(action,'assemble')
            with self.assertRaises(BlockingIOError):
                with _task_lock(job): pass
            return {'status':'fixture_returned'}
        with patch('scripts.resolve_production_backend.execute_official_business',side_effect=official) as dispatch:
            self.assertEqual(bridge._execute_openmontage_edit_command(params,self.workspace)['status'],'fixture_returned')
            with self.assertRaisesRegex(bridge.BlueprintError,'already executed'):
                bridge._execute_openmontage_edit_command(params,self.workspace)
            self.assertEqual(dispatch.call_count,1)

    def test_json_project_records_pending_checkpoints_not_human_approval(self):
        docs = {"brief": {}, "scene_plan": {}, "asset_manifest": {}, "edit_decisions": {}}
        with (patch("scripts.openmontage_project.validate_documents"),
              patch("scripts.semantic_acceptance.load_semantic_policy", return_value={"user": True}),
              patch("scripts.openmontage_resolve.build_assembly_plan", return_value=self.plan) as build):
            result = bridge._prepare_openmontage_edit_command({"workspace_root": str(self.workspace),
                "project_json": json.dumps(docs)}, self.workspace)
        checkpoint = build.call_args.args[2]
        self.assertFalse(checkpoint["human_approved"])
        self.assertEqual(checkpoint["status"], "awaiting_human")
        self.assertIn("timestamp", checkpoint)
        self.assertTrue(Path(result["plan_path"]).with_name("brief.json").is_file())
        self.assertTrue(Path(result["plan_path"]).with_name("scene_plan.json").is_file())
