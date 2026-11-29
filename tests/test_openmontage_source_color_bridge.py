import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts.macos_app_bridge import handle_line


class SourceColorBridgeTests(unittest.TestCase):
    def test_partial_color_resume_cannot_supply_another_target_or_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            params = {'workspace_root':str(workspace),'plan_path':str(workspace/'work/task/assembly-plan.json'),
                      'plan_sha256':'a'*64}
            with patch('scripts.resolve_color_recovery_publication.resume_interrupted_color',
                       new_callable=AsyncMock,return_value={'job_id':'recovered'}) as resume:
                for extra in ({},{'cut_index':1},{'drx_path':'/another.drx'}):
                    result = json.loads(handle_line(json.dumps({'command':'resume_openmontage_source_color',
                                                               'params':{**params,**extra}})))
                    self.assertEqual(result['ok'],not extra)
                resume.assert_awaited_once_with(workspace,params['plan_path'],params['plan_sha256'])

    def test_preparation_dispatch_requires_bound_inspection_and_forbids_custom_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = str(Path(directory).resolve())
            params = {"workspace_root": workspace, "plan_path": workspace + "/work/openmontage-app-test/assembly-plan.json",
                      "plan_sha256": "a" * 64, "inspection_receipt_path": workspace + "/work/openmontage-app-test/source-color-inspection-x.json"}
            with patch("scripts.openmontage_source_color_preparation.run_source_color_preparation",
                       new_callable=AsyncMock, return_value={"source_color_preparation_status": "source_color_preparation_blocked"}) as run:
                response = json.loads(handle_line(json.dumps({"command": "prepare_openmontage_source_color", "params": params})))
                self.assertTrue(response["ok"], response)
                run.assert_awaited_once_with(Path(workspace), params["plan_path"], params["plan_sha256"], params["inspection_receipt_path"], look=None)
            for invalid in [{k: v for k, v in params.items() if k != "inspection_receipt_path"},
                            *[{**params, key: value} for key, value in (("drx_path", "/tmp/fake.drx"),
                              ("registry_root", workspace), ("profile", "invented"), ("target_pipeline", "pq"), ("apply", True), ("look", "arbitrary"))]]:
                with patch("scripts.openmontage_source_color_preparation.run_source_color_preparation", new_callable=AsyncMock) as run:
                    response = json.loads(handle_line(json.dumps({"command": "prepare_openmontage_source_color", "params": invalid})))
                    self.assertFalse(response["ok"])
                    run.assert_not_called()

    def test_exact_job_dispatch_and_no_extra_mutation_parameters(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = str(Path(directory).resolve())
            params = {"workspace_root": workspace,
                      "plan_path": workspace + "/work/openmontage-app-test/assembly-plan.json",
                      "plan_sha256": "a" * 64}
            result = {"source_color_status": "metadata_inspected_pending_normalization",
                      "source_color_known_count": 1, "source_color_total_count": 2}
            with patch("scripts.openmontage_source_color_job.run_source_color_inspection",
                       new_callable=AsyncMock, return_value=result) as run:
                response = json.loads(handle_line(json.dumps({"command": "inspect_openmontage_source_color", "params": params})))
                self.assertTrue(response["ok"], response)
                self.assertEqual(response["result"], result)
                run.assert_awaited_once_with(Path(workspace), params["plan_path"], params["plan_sha256"])
            for extra in ({"target_pipeline": "pq"}, {"apply": True}, {"inputGamma": "made-up"},
                          {"run_root": workspace + "/runs"}, {"timeline_id": "other"}):
                with self.subTest(extra=extra), patch(
                        "scripts.openmontage_source_color_job.run_source_color_inspection", new_callable=AsyncMock) as run:
                    response = json.loads(handle_line(json.dumps({"command": "inspect_openmontage_source_color", "params": {**params, **extra}})))
                    self.assertFalse(response["ok"])
                    run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
