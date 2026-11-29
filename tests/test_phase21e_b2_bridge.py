"""Phase 21E-B2 bridge tests: pure validation + typed projection of a B2 bundle.

The local B2 builders explicitly refuse to mint an ``executed_verified`` grade
receipt or a ``verified`` visual QC (``build_grade_execution_receipt`` raises
for ``executed_verified`` and the QC builder demotes to
``pending_visual_review``), so no locally-mintable "ready" bundle exists.  A
complete external live grade receipt (canonical response envelopes + self hash,
assembled by hand exactly like a live executor's artifact, with
``evidence_origin=davinci_resolve_pro_live``) plus a verified strict visual QC
is the only path to ``import_ready=True``.  Nothing here bypasses the
validator: every bundle tested end-to-end goes through
``attach_phase18b2_artifacts``, and the live receipt is first proven legal by
``validate_grade_execution_receipt``.
"""
from __future__ import annotations

import copy
import hashlib
import json
import unittest
from pathlib import Path

from PIL import Image

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.macos_app_phase21e_b2 import (
    B2_BUNDLE_KEYS,
    WORKBENCH_KIND,
    _strict_review_compact,
    phase18b2_import_ready,
    validate_and_project_phase18b2,
)
from scripts.production_run import attach_phase18a_artifacts, validate_production_run_manifest
from scripts.style_hdr_qc_delivery import (
    _strict_review_valid,
    build_grade_execution_receipt,
    build_grade_execution_request,
    build_hdr_grade_plan,
    build_style_card,
    build_visual_qc_receipt,
    validate_grade_execution_receipt,
)
class Phase21EB2BridgeTests(unittest.TestCase):
    def setUp(self):
        # Imported locally so unittest does not discover the Phase19 harness
        # class as a second suite when this module is loaded.
        from tests.test_phase19 import Phase19RunTests

        self.p19 = Phase19RunTests("test_prepare_phase18a_dry_run_test_only_synthetic_forward")
        self.p19.setUp()
        manifest, bundle = self.p19._phase18a_ready(run_id="run-p21e-b2")
        self.a, runtime, bound, request, executed = self.p19._phase18a_executed(manifest, bundle)
        self.manifest = attach_phase18a_artifacts(
            manifest,
            {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed},
        )
        self.assertEqual(self.manifest["stages"]["phase18a"]["status"], "verified")
        self.ctx = {
            "executed_receipt": executed,
            "request": request,
            "bound": bound,
            "inventory": runtime,
            "handoff": self.a._handoff(),
            "phase17": self.a.phase17,
        }
        self.style = build_style_card(
            self.ctx,
            style_name="restrained winter",
            reference_words="cool quiet winter; preserve faces and snow",
        )
        drx_path = Path(self.p19.temp.name) / "p21e.drx"
        drx_path.write_bytes(b"<drx />")
        self.drx = {
            "path": str(drx_path),
            "sha256": hashlib.sha256(drx_path.read_bytes()).hexdigest(),
            "size": drx_path.stat().st_size,
            "node_count": 3,
            "nodes": [
                {"index": 0, "name": "balance", "role": "technical_balance"},
                {"index": 1, "name": "look", "role": "creative_palette"},
                {"index": 2, "name": "protect", "role": "hdr_highlight"},
            ],
        }
        self.targets = [
            {"timeline_item_id": "clip-a", "media_pool_item_id": "media-a", "track_type": "video", "track_index": 1, "item_index": 0}
        ]
        self.grade = build_hdr_grade_plan(
            self.ctx,
            self.style,
            targets=self.targets,
            drx=self.drx,
            recovery={"version_name": "P21E v1", "required": True},
            technical_balance_steps=["exposure_balance"],
            creative_steps=["restrained_palette"],
            status="plan",
        )
        self.grade_request = build_grade_execution_request(self.ctx, self.grade, self.style, mode="dry_run")
        responses = []
        for step in self.grade_request["steps"]:
            action = step["action"]
            loc = step["params"]["locator"]
            if action == "grade_boundary_report":
                responses.append({"capabilities": {"supported": {}}, "item": {"id": loc["timeline_item_id"]}, "color_groups": {}, "gallery": {}, "timeline_graph": {}})
            elif action == "grade_version_snapshot":
                responses.append({"current": None, "local": ["P21E v1"], "remote": [], "errors": []})
            elif action == "probe_node_graph":
                responses.append({"available": True, "source": "item", "nodes": [] if step["params"]["phase"] == "before" else self.drx["nodes"]})
            else:
                responses.append({"success": True, "path": step["params"]["path"], "source": "item", "grade_mode": 0, "would_apply": True})
        self.grade_receipt = build_grade_execution_receipt(
            self.grade_request, self.ctx, self.grade, self.style, responses=responses, status="dry_run_verified"
        )
        frames = []
        for phase, color in (("before", (80, 90, 100)), ("after", (140, 160, 190))):
            frame_path = Path(self.p19.temp.name) / f"p21e-{phase}.png"
            Image.new("RGB", (8, 8), color).save(frame_path, format="PNG")
            frames.append(
                {
                    "frame_id": f"clip-a-{phase}",
                    "phase": phase,
                    "path": str(frame_path),
                    "sha256": hashlib.sha256(frame_path.read_bytes()).hexdigest(),
                    "size": frame_path.stat().st_size,
                    "time_seconds": 1.0,
                    "timeline_item_id": "clip-a",
                    "camera_group": "camera-a",
                    "lighting_group": "day",
                    "origin": "synthetic_test",
                    "duplicate_timeline_id": executed["duplicate_timeline_id"],
                    "resolve_render_receipt_sha256": None,
                    "grade_execution_receipt_sha256": self.grade_receipt["grade_execution_receipt_sha256"],
                    "description": f"{phase} frame shows snow detail",
                }
            )
        self.qc = build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=frames)
        self.bundle = {
            "style_card": self.style,
            "grade_plan": self.grade,
            "grade_request": self.grade_request,
            "grade_receipt": self.grade_receipt,
            "qc": self.qc,
        }

    def tearDown(self):
        try:
            self.a.tearDown()
        finally:
            self.p19.tearDown()

    def _validation_artifact(self):
        raw = {
            "validated": True,
            "drx_sha256": self.drx["sha256"],
            "pq_constraints": ["Rec.2020 PQ", "preserve highlight detail"],
            "node_roles": [node["role"] for node in self.drx["nodes"]],
            "node_count": 3,
        }
        validation = {
            "artifact_version": "phase18b2.drx_validation.v1",
            "tool": "davinci-resolve-advanced",
            "tool_version": "local-test",
            "drx_sha256": self.drx["sha256"],
            "raw_report_json": json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            "raw_report_sha256": canonical_sha256(raw),
        }
        validation["validation_artifact_sha256"] = canonical_sha256(validation)
        return validation

    def _apply_responses(self, request):
        """Real apply-mode readback journal for one grade target."""
        responses = []
        for step in request["steps"]:
            action = step["action"]
            locator = step["params"]["locator"]
            if action == "grade_boundary_report":
                responses.append({"capabilities": {"supported": {}}, "item": {"id": locator["timeline_item_id"]}, "color_groups": {}, "gallery": {}, "timeline_graph": {}})
            elif action == "grade_version_snapshot":
                responses.append({"current": None, "local": ["P21E v1"], "remote": [], "errors": []})
            elif action == "probe_node_graph":
                responses.append({"available": True, "source": "item", "nodes": [] if step["params"]["phase"] == "before" else copy.deepcopy(self.drx["nodes"])})
            else:
                responses.append({"success": True, "path": step["params"]["path"], "source": "item"})
        return responses

    def _live_grade_receipt(self, request, plan, responses, render_receipt_sha256="a" * 64):
        """Hand-assemble a complete external live executed receipt (no live builder exists)."""
        envelopes = [
            {"sequence": i, "action": request["steps"][i - 1]["action"], "response_json": json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
            for i, response in enumerate(responses, 1)
        ]
        receipt = {
            "artifact_version": "phase18b2.grade_execution_receipt.v1",
            "phase18a_binding": plan["phase18a_binding"],
            "grade_execution_request_sha256": request["grade_execution_request_sha256"],
            "hdr_grade_plan_sha256": plan["hdr_grade_plan_sha256"],
            "mode": request["mode"],
            "evidence_origin": "davinci_resolve_pro_live",
            "responses": envelopes,
            "render_receipt_sha256": render_receipt_sha256,
            "status": "executed_verified",
            "failure_reason": None,
            "failed_step_sequence": None,
            "failed_action": None,
        }
        receipt["grade_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "grade_execution_receipt_sha256"})
        return validate_grade_execution_receipt(receipt, self.ctx, request, plan, self.style)

    def _rendered_frames(self, execution_sha, render_sha):
        rows = []
        for phase, color in (("before", (80, 90, 100)), ("after", (140, 160, 190))):
            frame_path = Path(self.p19.temp.name) / f"p21e-live-{phase}.png"
            Image.new("RGB", (8, 8), color).save(frame_path, format="PNG")
            rows.append(
                {
                    "frame_id": f"clip-a-{phase}",
                    "phase": phase,
                    "path": str(frame_path),
                    "sha256": hashlib.sha256(frame_path.read_bytes()).hexdigest(),
                    "size": frame_path.stat().st_size,
                    "time_seconds": 1.0,
                    "timeline_item_id": "clip-a",
                    "camera_group": "camera-a",
                    "lighting_group": "day",
                    "origin": "resolve_rendered_post_grade",
                    "duplicate_timeline_id": self.ctx["executed_receipt"]["duplicate_timeline_id"],
                    "resolve_render_receipt_sha256": render_sha,
                    "grade_execution_receipt_sha256": execution_sha,
                    "description": f"{phase} rendered frame shows snow detail",
                }
            )
        return rows

    def _strict_review(self, frames):
        def canonical_json(value):
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        commit_receipt = {"status": "verified", "kind": "commit"}
        quality_receipt = {"status": "verified", "kind": "quality"}
        strict = {
            "artifact_version": "phase18b2.phase17_strict_review.v1",
            "origin": "resolve_rendered_post_grade",
            "reviewer": "human-reviewer-01",
            "commit_receipt_json": canonical_json(commit_receipt),
            "commit_receipt_sha256": canonical_sha256(commit_receipt),
            "quality_receipt_json": canonical_json(quality_receipt),
            "quality_receipt_sha256": canonical_sha256(quality_receipt),
            "observations": [{"frame_id": frame["frame_id"], "observation": f"{frame['frame_id']} shows unique snow texture"} for frame in frames],
            "random_spot_check": True,
        }
        strict["strict_review_sha256"] = canonical_sha256({key: value for key, value in strict.items() if key != "strict_review_sha256"})
        return strict

    def _live_bundle(self):
        plan = build_hdr_grade_plan(
            self.ctx,
            self.style,
            targets=self.targets,
            drx=self.drx,
            recovery={"version_name": "P21E v1", "required": True},
            technical_balance_steps=["exposure_balance"],
            creative_steps=["restrained_palette"],
            drx_validation=self._validation_artifact(),
            status="pending",
        )
        request = build_grade_execution_request(self.ctx, plan, self.style, mode="apply")
        render_sha = "a" * 64
        receipt = self._live_grade_receipt(request, plan, self._apply_responses(request), render_sha)
        frames = self._rendered_frames(receipt["grade_execution_receipt_sha256"], render_sha)
        qc = build_visual_qc_receipt(self.ctx, plan, self.style, receipt, request, frames=frames, strict_review=self._strict_review(frames), status="verified")
        self.assertEqual(qc["status"], "verified")
        return {"style_card": self.style, "grade_plan": plan, "grade_request": request, "grade_receipt": receipt, "qc": qc}

    def test_legal_test_only_pending_bundle_projects_without_mutation(self):
        before_manifest = copy.deepcopy(self.manifest)
        before_bundle = copy.deepcopy(self.bundle)
        updated, workbench = validate_and_project_phase18b2(self.manifest, self.bundle)
        self.assertEqual(self.manifest, before_manifest)
        self.assertEqual(self.bundle, before_bundle)
        validate_production_run_manifest(updated)
        self.assertIsNot(updated, self.manifest)
        self.assertEqual(updated["stages"]["style_hdr_qc"]["status"], "pending")
        self.assertEqual(updated["stages"]["style_hdr_qc"]["evidence_context"], "pending_review")
        # B1 audio captions are intentionally not attached in this harness, so
        # the deterministic route projection still points at B1.
        self.assertEqual(updated["next_action"], "attach_phase18b1_artifacts")
        self.assertEqual(
            updated["trust_chain"]["style_card_sha256"], self.style["style_card_sha256"]
        )
        self.assertEqual(
            updated["trust_chain"]["hdr_grade_plan_sha256"], self.grade["hdr_grade_plan_sha256"]
        )
        self.assertEqual(
            updated["trust_chain"]["grade_execution_request_sha256"],
            self.grade_request["grade_execution_request_sha256"],
        )
        self.assertEqual(
            updated["trust_chain"]["grade_execution_receipt_sha256"],
            self.grade_receipt["grade_execution_receipt_sha256"],
        )
        self.assertEqual(
            updated["trust_chain"]["visual_qc_receipt_sha256"], self.qc["visual_qc_receipt_sha256"]
        )
        self.assertEqual(workbench["kind"], WORKBENCH_KIND)
        self.assertEqual(workbench["bundle_sha256"], canonical_sha256(self.bundle))
        self.assertIs(workbench["import_ready"], False)
        self.assertEqual(workbench["resulting_stage_status"], "pending")

    def test_external_live_grade_receipt_with_strict_qc_reaches_import_ready(self):
        # A complete external live grade receipt (assembled by hand with
        # canonical envelopes + self hash, live origin) plus a verified strict
        # visual QC is the only way to reach import_ready; the local builders
        # cannot mint it.
        bundle = self._live_bundle()
        updated, workbench = validate_and_project_phase18b2(self.manifest, bundle)
        validate_production_run_manifest(updated)
        self.assertEqual(updated["stages"]["style_hdr_qc"]["status"], "verified")
        self.assertEqual(updated["stages"]["style_hdr_qc"]["evidence_context"], "test_only")
        self.assertIs(workbench["import_ready"], True)
        self.assertIs(phase18b2_import_ready(updated, bundle), True)
        self.assertEqual(workbench["resulting_stage_status"], "verified")
        self.assertEqual(workbench["grade_receipt"]["status"], "executed_verified")
        self.assertEqual(workbench["grade_receipt"]["evidence_origin"], "davinci_resolve_pro_live")
        self.assertEqual(workbench["qc"]["status"], "verified")
        self.assertIs(workbench["qc"]["strict_review"]["present"], True)
        self.assertEqual(
            updated["trust_chain"]["grade_execution_receipt_sha256"],
            bundle["grade_receipt"]["grade_execution_receipt_sha256"],
        )
        self.assertEqual(
            updated["trust_chain"]["visual_qc_receipt_sha256"],
            bundle["qc"]["visual_qc_receipt_sha256"],
        )
        # The B2 deadlock is broken: next_action moves off the B2 gate (B1 is
        # intentionally not attached in this harness, so it points at B1).
        self.assertEqual(updated["next_action"], "attach_phase18b1_artifacts")

    def test_live_receipt_requires_live_origin_and_complete_real_readback(self):
        bundle = self._live_bundle()
        receipt = bundle["grade_receipt"]

        def resigned(value):
            forged = copy.deepcopy(value)
            forged["grade_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "grade_execution_receipt_sha256"})
            return forged

        local_origin = resigned(receipt)
        local_origin["evidence_origin"] = "local_contract_validation"
        with self.assertRaises(BlueprintError):
            validate_grade_execution_receipt(local_origin, self.ctx, bundle["grade_request"], bundle["grade_plan"], self.style)

        missing_origin = resigned(receipt)
        del missing_origin["evidence_origin"]
        with self.assertRaises(BlueprintError):
            validate_grade_execution_receipt(missing_origin, self.ctx, bundle["grade_request"], bundle["grade_plan"], self.style)

        role_tamper = resigned(receipt)
        after = json.loads(role_tamper["responses"][4]["response_json"])
        after["nodes"][0]["role"] = "hdr_highlight"
        role_tamper["responses"][4]["response_json"] = json.dumps(after, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.assertRaises(BlueprintError):
            validate_grade_execution_receipt(role_tamper, self.ctx, bundle["grade_request"], bundle["grade_plan"], self.style)

        incomplete = resigned(receipt)
        incomplete["responses"] = incomplete["responses"][:-1]
        with self.assertRaises(BlueprintError):
            validate_grade_execution_receipt(incomplete, self.ctx, bundle["grade_request"], bundle["grade_plan"], self.style)

        no_render = resigned(receipt)
        no_render["render_receipt_sha256"] = None
        with self.assertRaises(BlueprintError):
            validate_grade_execution_receipt(no_render, self.ctx, bundle["grade_request"], bundle["grade_plan"], self.style)

        # A locally-built (non-executed) receipt cannot claim a live origin.
        local_live_claim = resigned(self.grade_receipt)
        local_live_claim["evidence_origin"] = "davinci_resolve_pro_live"
        with self.assertRaises(BlueprintError):
            validate_grade_execution_receipt(local_live_claim, self.ctx, self.grade_request, self.grade, self.style)

        # The forged bundle is rejected through the attachment boundary too,
        # and the inputs stay unmutated.
        bad_bundle = copy.deepcopy(bundle)
        bad_bundle["grade_receipt"] = no_render
        before = copy.deepcopy(self.manifest)
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b2(self.manifest, bad_bundle)
        self.assertEqual(self.manifest, before)

    def test_workbench_full_projection_matches_bundle_artifacts(self):
        _, workbench = validate_and_project_phase18b2(self.manifest, self.bundle)
        style = workbench["style"]
        self.assertEqual(style["artifact_version"], self.style["artifact_version"])
        self.assertEqual(style["style_name"], "restrained winter")
        self.assertEqual(style["reference_source"]["kind"], "words")
        self.assertEqual(style["reference_source"]["words"], self.style["reference_source"]["words"])
        self.assertIsNone(style["reference_source"]["image"])
        self.assertIs(style["reference_is_lut"], False)
        self.assertEqual(style["interpretation"]["mode"], "restrained")
        self.assertIs(style["interpretation"]["choices_recorded"], True)
        self.assertEqual(style["palette"], self.style["palette"])
        self.assertEqual(style["white_balance"], self.style["white_balance"])
        self.assertEqual(style["contrast_density"], self.style["contrast_density"])
        self.assertEqual(style["black_point"], self.style["black_point"])
        self.assertEqual(style["highlight_behavior"], self.style["highlight_behavior"])
        self.assertEqual(style["saturation"], self.style["saturation"])
        self.assertEqual(style["skin_handling"], self.style["skin_handling"])
        self.assertEqual(style["texture"], self.style["texture"])
        self.assertEqual(style["hdr_constraints"], self.style["hdr_constraints"])
        self.assertEqual(style["style_card_sha256"], self.style["style_card_sha256"])

        grade = workbench["grade"]
        self.assertEqual(grade["artifact_version"], self.grade["artifact_version"])
        self.assertEqual(grade["status"], "plan")
        self.assertEqual(grade["color_pipeline"], self.grade["color_pipeline"])
        self.assertEqual(grade["recovery"], self.grade["recovery"])
        self.assertEqual(grade["drx"]["path"], self.drx["path"])
        self.assertEqual(grade["drx"]["sha256"], self.drx["sha256"])
        self.assertEqual(grade["drx"]["size"], self.drx["size"])
        self.assertEqual(grade["drx"]["node_count"], 3)
        self.assertEqual(grade["drx"]["node_roles"], ["technical_balance", "creative_palette", "hdr_highlight"])
        self.assertIs(grade["drx_validation"]["present"], False)
        self.assertIsNone(grade["drx_validation"]["tool"])
        self.assertIsNone(grade["drx_validation"]["tool_version"])
        self.assertIsNone(grade["drx_validation"]["validation_artifact_sha256"])
        self.assertEqual(grade["targets"], self.grade["targets"])
        self.assertEqual(grade["technical_balance_steps"], ["exposure_balance"])
        self.assertEqual(grade["creative_steps"], ["restrained_palette"])
        self.assertEqual(grade["dolby_vision"], self.grade["dolby_vision"])
        self.assertIs(grade["dolby_vision"]["allowed"], False)
        self.assertEqual(grade["hdr_grade_plan_sha256"], self.grade["hdr_grade_plan_sha256"])

        request = workbench["request"]
        self.assertEqual(request["mode"], "dry_run")
        self.assertEqual(
            request["steps"],
            [{"sequence": step["sequence"], "tool": step["tool"], "action": step["action"]} for step in self.grade_request["steps"]],
        )
        self.assertEqual(
            request["grade_execution_request_sha256"], self.grade_request["grade_execution_request_sha256"]
        )

        receipt = workbench["grade_receipt"]
        self.assertEqual(receipt["status"], "dry_run_verified")
        self.assertEqual(receipt["mode"], "dry_run")
        self.assertEqual(receipt["evidence_origin"], "local_contract_validation")
        self.assertEqual(receipt["response_count"], len(self.grade_request["steps"]))
        self.assertEqual(receipt["response_count"], 5)
        self.assertIsNone(receipt["failure"]["failure_reason"])
        self.assertIsNone(receipt["failure"]["failed_step_sequence"])
        self.assertIsNone(receipt["failure"]["failed_action"])
        self.assertIsNone(receipt["render_receipt_sha256"])
        self.assertEqual(
            receipt["grade_execution_receipt_sha256"], self.grade_receipt["grade_execution_receipt_sha256"]
        )

        qc = workbench["qc"]
        self.assertEqual(qc["status"], "pending_visual_review")
        self.assertEqual(len(qc["frames"]), 2)
        projected_keys = {
            "frame_id", "phase", "path", "sha256", "size", "time_seconds",
            "timeline_item_id", "camera_group", "lighting_group", "origin", "description",
        }
        for index, frame in enumerate(qc["frames"]):
            self.assertEqual(set(frame), projected_keys)
            source = self.qc["frames"][index]
            for key in projected_keys:
                self.assertEqual(frame[key], source[key], key)
        self.assertEqual(qc["frames"][0]["origin"], "synthetic_test")
        self.assertEqual(qc["frames"][1]["origin"], "synthetic_test")
        strict_absent = qc["strict_review"]
        self.assertEqual(strict_absent["present"], False)
        self.assertEqual(strict_absent["observations"], [])
        for key in (
            "origin",
            "reviewer",
            "commit_receipt_sha256",
            "commit_receipt_status",
            "quality_receipt_sha256",
            "quality_receipt_status",
            "random_spot_check",
            "strict_review_sha256",
        ):
            self.assertIsNone(strict_absent[key], key)
        self.assertEqual(qc["visual_qc_receipt_sha256"], self.qc["visual_qc_receipt_sha256"])

        shas = workbench["shas"]
        self.assertEqual(shas["style_card_sha256"], self.style["style_card_sha256"])
        self.assertEqual(shas["hdr_grade_plan_sha256"], self.grade["hdr_grade_plan_sha256"])
        self.assertEqual(shas["grade_execution_request_sha256"], self.grade_request["grade_execution_request_sha256"])
        self.assertEqual(shas["grade_execution_receipt_sha256"], self.grade_receipt["grade_execution_receipt_sha256"])
        self.assertEqual(shas["visual_qc_receipt_sha256"], self.qc["visual_qc_receipt_sha256"])
        self.assertEqual(shas["bundle_sha256"], workbench["bundle_sha256"])

    def test_strict_review_compact_projects_validator_legal_value_without_raw_payloads(self):
        # The local builders cannot mint an executed/verified bundle, so the
        # strict-review branch is covered at the private pure-projection level:
        # the strict value is built from the fixture frames and first proven
        # validator-legal by _strict_review_valid, then projected.  Nothing
        # here bypasses the end-to-end import_ready gate.
        frames = self.qc["frames"]

        def canonical_json(value):
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        commit_receipt = {"status": "verified", "kind": "commit"}
        quality_receipt = {"status": "verified", "kind": "quality"}
        strict = {
            "artifact_version": "phase18b2.phase17_strict_review.v1",
            "origin": "resolve_rendered_post_grade",
            "reviewer": "human-reviewer-01",
            "commit_receipt_json": canonical_json(commit_receipt),
            "commit_receipt_sha256": canonical_sha256(commit_receipt),
            "quality_receipt_json": canonical_json(quality_receipt),
            "quality_receipt_sha256": canonical_sha256(quality_receipt),
            "observations": [
                {"frame_id": frame["frame_id"], "observation": f"{frame['frame_id']} shows unique snow texture"}
                for frame in frames
            ],
            "random_spot_check": True,
        }
        strict["strict_review_sha256"] = canonical_sha256(
            {key: value for key, value in strict.items() if key != "strict_review_sha256"}
        )
        _strict_review_valid(strict, frames)

        projected = _strict_review_compact(strict)
        self.assertEqual(
            set(projected),
            {
                "present",
                "origin",
                "reviewer",
                "commit_receipt_sha256",
                "commit_receipt_status",
                "quality_receipt_sha256",
                "quality_receipt_status",
                "observations",
                "random_spot_check",
                "strict_review_sha256",
            },
        )
        self.assertIs(projected["present"], True)
        self.assertEqual(projected["origin"], "resolve_rendered_post_grade")
        self.assertEqual(projected["reviewer"], "human-reviewer-01")
        self.assertEqual(projected["commit_receipt_sha256"], strict["commit_receipt_sha256"])
        self.assertEqual(projected["commit_receipt_status"], "verified")
        self.assertEqual(projected["quality_receipt_sha256"], strict["quality_receipt_sha256"])
        self.assertEqual(projected["quality_receipt_status"], "verified")
        self.assertEqual(projected["observations"], strict["observations"])
        self.assertEqual(
            [row["frame_id"] for row in projected["observations"]],
            [frame["frame_id"] for frame in frames],
        )
        self.assertIs(projected["random_spot_check"], True)
        self.assertEqual(projected["strict_review_sha256"], strict["strict_review_sha256"])
        self.assertNotIn("commit_receipt_json", projected)
        self.assertNotIn("quality_receipt_json", projected)
        self.assertNotIn("artifact_version", projected)

        absent = _strict_review_compact(None)
        self.assertIs(absent["present"], False)
        self.assertEqual(absent["observations"], [])
        for key in (
            "origin",
            "reviewer",
            "commit_receipt_sha256",
            "commit_receipt_status",
            "quality_receipt_sha256",
            "quality_receipt_status",
            "random_spot_check",
            "strict_review_sha256",
        ):
            self.assertIsNone(absent[key], key)

    def test_exact_bundle_keys_are_enforced(self):
        for missing in B2_BUNDLE_KEYS:
            bad = {key: value for key, value in self.bundle.items() if key != missing}
            with self.assertRaises(BlueprintError):
                validate_and_project_phase18b2(self.manifest, bad)
        extra = dict(self.bundle, extra_artifact={})
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b2(self.manifest, extra)
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b2(self.manifest, [])

    def test_tampered_bundle_and_manifest_are_rejected_without_mutation(self):
        cases = []
        forged_qc = copy.deepcopy(self.bundle)
        forged_qc["qc"]["status"] = "verified"
        cases.append(forged_qc)
        forged_receipt = copy.deepcopy(self.bundle)
        forged_receipt["grade_receipt"]["status"] = "executed_verified"
        cases.append(forged_receipt)
        forged_style = copy.deepcopy(self.bundle)
        forged_style["style_card"]["style_name"] = "renamed"
        cases.append(forged_style)
        for bad_bundle in cases:
            before = copy.deepcopy(self.manifest)
            with self.assertRaises(BlueprintError):
                validate_and_project_phase18b2(self.manifest, bad_bundle)
            self.assertEqual(self.manifest, before)
        bad_manifest = copy.deepcopy(self.manifest)
        bad_manifest["stages"]["phase18a"]["status"] = "pending"
        bad_manifest["stages"]["phase18a"]["evidence_context"] = "pending_review"
        bad_manifest["production_run_manifest_sha256"] = canonical_sha256(
            {key: value for key, value in bad_manifest.items() if key != "production_run_manifest_sha256"}
        )
        before = copy.deepcopy(self.bundle)
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b2(bad_manifest, self.bundle)
        self.assertEqual(self.bundle, before)

    def test_workbench_has_no_raw_payloads_and_no_fabricated_human_review(self):
        _, workbench = validate_and_project_phase18b2(self.manifest, self.bundle)
        stack = [workbench]
        keys = []
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                keys.extend(item)
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
        banned = {"artifact_json", "response_json", "confirm_token"}
        self.assertEqual(banned & set(keys), set())
        self.assertFalse(any("artifact_json" in key or "response_json" in key or "confirm_token" in key for key in keys))
        self.assertFalse(any("human" in key.lower() for key in keys))
        self.assertFalse(any("selfhash" in key.lower() or "self_hash" in key.lower() for key in keys))
        self.assertFalse(any(key in {"displayed", "viewed"} for key in keys))
        for frame in workbench["qc"]["frames"]:
            self.assertEqual(set(frame) & {"displayed", "viewed"}, set())

    def test_local_builders_forbid_verified_so_end_to_end_ready_is_not_mintable(self):
        # The local builder explicitly rejects executed_verified and verified QC,
        # so no validator-legal ready bundle can be constructed here.  We verify
        # the truthful pending outcome instead and never bypass the validator.
        raw = {
            "validated": True,
            "drx_sha256": self.drx["sha256"],
            "pq_constraints": ["Rec.2020 PQ", "preserve highlight detail"],
            "node_roles": [node["role"] for node in self.drx["nodes"]],
            "node_count": 3,
        }
        validation = {
            "artifact_version": "phase18b2.drx_validation.v1",
            "tool": "davinci-resolve-advanced",
            "tool_version": "local-test",
            "drx_sha256": self.drx["sha256"],
            "raw_report_json": json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            "raw_report_sha256": canonical_sha256(raw),
        }
        validation["validation_artifact_sha256"] = canonical_sha256(validation)
        apply_plan = build_hdr_grade_plan(
            self.ctx,
            self.style,
            targets=self.targets,
            drx=self.drx,
            recovery={"version_name": "P21E v1", "required": True},
            technical_balance_steps=["exposure_balance"],
            creative_steps=["restrained_palette"],
            drx_validation=validation,
            status="pending",
        )
        apply_request = build_grade_execution_request(self.ctx, apply_plan, self.style, mode="apply")
        with self.assertRaises(BlueprintError):
            build_grade_execution_receipt(
                apply_request,
                self.ctx,
                apply_plan,
                self.style,
                responses=[],
                status="executed_verified",
                render_receipt_sha256="a" * 64,
            )
        # Every locally-mintable status carries the local origin, so the
        # executor can tell it apart from a real live artifact.
        self.assertEqual(self.grade_receipt["evidence_origin"], "local_contract_validation")
        with self.assertRaises(BlueprintError):
            build_visual_qc_receipt(
                self.ctx,
                self.grade,
                self.style,
                self.grade_receipt,
                self.grade_request,
                frames=[
                    {
                        "frame_id": "clip-a-before",
                        "phase": "before",
                        "path": self.qc["frames"][0]["path"],
                        "sha256": self.qc["frames"][0]["sha256"],
                        "size": self.qc["frames"][0]["size"],
                        "time_seconds": 1.0,
                        "timeline_item_id": "clip-a",
                        "camera_group": "camera-a",
                        "lighting_group": "day",
                        "origin": "synthetic_test",
                        "duplicate_timeline_id": self.ctx["executed_receipt"]["duplicate_timeline_id"],
                        "resolve_render_receipt_sha256": None,
                        "grade_execution_receipt_sha256": self.grade_receipt["grade_execution_receipt_sha256"],
                        "description": "before frame shows snow detail",
                    }
                ],
                status="verified",
            )
        updated, workbench = validate_and_project_phase18b2(self.manifest, self.bundle)
        self.assertIs(workbench["import_ready"], False)
        self.assertIs(phase18b2_import_ready(updated, self.bundle), False)

    def test_import_ready_predicate_is_quadruple_conjunction(self):
        ready_manifest = {"stages": {"style_hdr_qc": {"status": "verified"}}}
        ready_bundle = {"grade_receipt": {"status": "executed_verified", "evidence_origin": "davinci_resolve_pro_live"}, "qc": {"status": "verified"}}
        self.assertIs(phase18b2_import_ready(ready_manifest, ready_bundle), True)
        self.assertIs(phase18b2_import_ready({"stages": {"style_hdr_qc": {"status": "pending"}}}, ready_bundle), False)
        self.assertIs(phase18b2_import_ready(ready_manifest, {"grade_receipt": {"status": "dry_run_verified", "evidence_origin": "local_contract_validation"}, "qc": {"status": "verified"}}), False)
        self.assertIs(phase18b2_import_ready(ready_manifest, {"grade_receipt": {"status": "executed_verified", "evidence_origin": "davinci_resolve_pro_live"}, "qc": {"status": "pending_visual_review"}}), False)
        self.assertIs(phase18b2_import_ready(ready_manifest, {"grade_receipt": {"status": "executed_verified", "evidence_origin": "local_contract_validation"}, "qc": {"status": "verified"}}), False)
        self.assertIs(phase18b2_import_ready(ready_manifest, {"grade_receipt": {"status": "executed_verified"}, "qc": {"status": "verified"}}), False)
        self.assertIs(phase18b2_import_ready(None, ready_bundle), False)
        self.assertIs(phase18b2_import_ready(ready_manifest, None), False)


if __name__ == "__main__":
    unittest.main()
