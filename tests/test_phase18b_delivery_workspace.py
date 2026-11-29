from __future__ import annotations

import copy
import unittest
from pathlib import Path

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.phase18b_delivery_workspace import (
    build_delivery_live_handoff,
    complete_delivery_live_workspace,
    prepare_delivery_live_profile,
    validate_delivery_live_handoff,
)


class Phase18BDeliveryWorkspaceTests(unittest.TestCase):
    def setUp(self):
        from tests.test_phase21e_b2_bridge import Phase21EB2BridgeTests

        self.fixture = Phase21EB2BridgeTests("test_legal_test_only_pending_bundle_projects_without_mutation")
        self.fixture.setUp()
        live = self.fixture._live_bundle()
        self.b2 = {
            "style_card": live["style_card"],
            "grade_plan": live["grade_plan"],
            "grade_request": live["grade_request"],
            "grade_execution": live["grade_receipt"],
            "qc": live["qc"],
        }
        self.context = self.fixture.ctx
        self.run_root = Path(self.fixture.p19.temp.name)
        self.output = self.run_root / "delivery-workspace"
        self.output.mkdir()

    def tearDown(self):
        self.fixture.tearDown()

    def _decision_log(self, *, variants=None):
        prepared = prepare_delivery_live_profile(
            self.context,
            output_root=str(self.output),
            variants=variants,
        )
        row = {
            "id": "delivery-live-approval",
            "revision": 1,
            "actor": "human",
            "created_at": "2026-08-10T00:00:00Z",
            "decision": "human_approval",
            "payload": {
                "stage": "delivery_profile",
                "subject_sha256": prepared["subject_sha256"],
                "approved": True,
            },
            "prev_hash": "0" * 64,
        }
        row["entry_hash"] = canonical_sha256(row)
        return [row]

    def _handoff(self, *, variants=None):
        return build_delivery_live_handoff(
            self.context,
            self.b2,
            run_id="run-phase18b-delivery-live",
            run_root=str(self.run_root),
            output_root=str(self.output),
            decision_log=self._decision_log(variants=variants),
            variants=variants,
        )

    def _responses(self, handoff, *, versioning=False):
        rows = []
        for step in handoff["request_steps"]:
            action = step["action"]
            params = step["params"]
            if action == "export_render_boundary_report":
                result = {"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}
            elif action == "validate_render_settings":
                result = {"valid": True, "unknown_keys": [], "errors": [], "settings": copy.deepcopy(params["settings"])}
            elif action == "safe_execute_delivery":
                output = Path(params["output_path"])
                output.write_bytes(b"rendered-media-without-large-file-hash")
                stat = output.stat()
                result = {
                    "success": True,
                    "kind": "safe_delivery_render_receipt",
                    "job_id": "job-1",
                    "job_status": {"JobStatus": "Complete"},
                    "job_status_text": "Complete",
                    "output_path": str(output),
                    "output_exists": True,
                    "output_size": stat.st_size,
                    "output_mtime_ns": stat.st_mtime_ns,
                    "format": params["format"],
                    "codec": params["codec"],
                    "settings": copy.deepcopy(params["settings"]),
                    "validation": {"valid": True},
                    "upload_enabled": False,
                    "timed_out": False,
                    "job_deleted": True,
                    "render_state_restored": {"settings": True, "format_and_codec": True, "mode": True},
                }
            elif action == "deliverable_qc":
                fields = []
                for key, expected in params["spec"]["video"].items():
                    fields.append({"field": f"video.{key}", "expected": expected, "actual": expected, "pass": True})
                fields.append({"field": "filename", "expected": params["spec"]["filenameRegex"], "actual": params["filename"], "pass": True})
                result = {
                    "file": params["file"], "probe": {}, "pass": True,
                    "fieldCount": len(fields), "failedCount": 0, "fields": fields,
                    "failed": [], "gate": "review", "note": "measurement only",
                }
            else:
                result = {
                    "file": params["file"],
                    "measured": {"integratedLufs": -23.0, "truePeakDbtp": -2.0, "lra": 5.0},
                    "pass": True,
                    "checks": [{"field": "integratedLufs", "expected": "-23 ±1", "actual": -23.0, "pass": True}],
                    "failed": [], "gate": "review",
                }
            if versioning:
                result["_versioning"] = {"timeline": "unchanged"}
            rows.append({key: step[key] for key in ("sequence", "server", "tool", "action")} | {"result": result})
        return rows

    def test_approved_handoff_and_live_verified_bundle_roundtrip(self):
        handoff = self._handoff()
        validate_delivery_live_handoff(handoff, self.context, self.b2)
        self.assertEqual([row["action"] for row in handoff["request_steps"]], [
            "export_render_boundary_report", "validate_render_settings",
            "safe_execute_delivery", "deliverable_qc",
        ])
        workspace = complete_delivery_live_workspace(
            self.context, self.b2, handoff, self._responses(handoff, versioning=True)
        )
        self.assertEqual(workspace["status"], "verified")
        self.assertEqual(workspace["bundle"]["receipt"]["status"], "verified")
        self.assertEqual(workspace["bundle"]["receipt"]["evidence_origin"], "davinci_resolve_live")
        self.assertIsNone(workspace["large_file_hashes"])

    def test_extra_response_wrong_codec_and_wrong_pq_are_rejected(self):
        handoff = self._handoff()
        responses = self._responses(handoff)
        with self.assertRaises(BlueprintError):
            complete_delivery_live_workspace(self.context, self.b2, handoff, responses + [responses[-1]])

        bad = copy.deepcopy(responses)
        render_index = next(i for i, row in enumerate(bad) if row["action"] == "safe_execute_delivery")
        bad[render_index]["result"]["codec"] = "H264"
        with self.assertRaises(BlueprintError):
            complete_delivery_live_workspace(self.context, self.b2, handoff, bad)

        bad = copy.deepcopy(responses)
        qc_index = next(i for i, row in enumerate(bad) if row["action"] == "deliverable_qc")
        transfer = next(row for row in bad[qc_index]["result"]["fields"] if row["field"] == "video.colorTransfer")
        transfer["actual"] = "bt709"
        transfer["pass"] = False
        bad[qc_index]["result"]["pass"] = False
        bad[qc_index]["result"]["failed"] = ["video.colorTransfer"]
        with self.assertRaises(BlueprintError):
            complete_delivery_live_workspace(self.context, self.b2, handoff, bad)

    def test_existing_output_duplicate_variant_and_forged_verified_are_rejected(self):
        existing = self.output / "master-pq.mov"
        existing.write_bytes(b"existing")
        with self.assertRaises(BlueprintError):
            self._handoff()
        existing.unlink()

        variants = [
            {"variant_id": "same", "filename": "a.mov", "language": "original"},
            {"variant_id": "same", "filename": "b.mov", "language": "original"},
        ]
        with self.assertRaises(BlueprintError):
            self._decision_log(variants=variants)

        handoff = self._handoff()
        responses = self._responses(handoff)
        responses[-1]["result"] = {"pass": True, "failed": [], "gate": "review", "fieldCount": 1, "fields": [{"field": "filename", "expected": "x", "actual": "x", "pass": True}], "file": responses[-1]["result"]["file"]}
        with self.assertRaises(BlueprintError):
            complete_delivery_live_workspace(self.context, self.b2, handoff, responses)

    def test_only_versioning_may_be_stripped(self):
        handoff = self._handoff()
        responses = self._responses(handoff)
        responses[0]["result"]["unexpected"] = True
        with self.assertRaises(BlueprintError):
            complete_delivery_live_workspace(self.context, self.b2, handoff, responses)

    def test_swift_execution_log_is_identity_bound_and_keeps_tool_ids(self):
        handoff = self._handoff()
        entries = self._responses(handoff)
        for index, row in enumerate(entries, 1):
            row["tool_use_id"] = f"delivery:{index}"
        log = {
            "schema_version": 1,
            "kind": handoff["kind"],
            "run_id": handoff["run_id"],
            "handoff_sha256": handoff["delivery_live_handoff_sha256"],
            "entries": entries,
        }
        workspace = complete_delivery_live_workspace(self.context, self.b2, handoff, log)
        self.assertEqual(workspace["tool_use_ids"], [f"delivery:{index}" for index in range(1, len(entries) + 1)])

        forged = copy.deepcopy(log)
        forged["run_id"] = "run-other"
        with self.assertRaises(BlueprintError):
            complete_delivery_live_workspace(self.context, self.b2, handoff, forged)


if __name__ == "__main__":
    unittest.main()
