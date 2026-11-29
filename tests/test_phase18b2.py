from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.style_hdr_qc_delivery import (
    build_delivery_execution_receipt,
    build_delivery_execution_request,
    build_delivery_profile,
    build_delivery_profile_approval,
    build_grade_execution_receipt,
    build_grade_execution_request,
    build_hdr_grade_plan,
    build_style_card,
    build_visual_qc_receipt,
    validate_delivery_execution_receipt,
    validate_delivery_execution_request,
    validate_delivery_profile,
    validate_grade_execution_receipt,
    validate_hdr_grade_plan,
    validate_style_card,
    validate_visual_qc_receipt,
)
from tests import test_phase18b1 as _phase18b1


class Phase18B2Tests(unittest.TestCase):
    def setUp(self):
        self.b1 = _phase18b1.Phase18B1Tests("test_executed_phase18a_to_reviewed_transcript_caption_roundtrip")
        self.b1.setUp()
        self.ctx = self.b1.ctx
        self.root = Path(tempfile.mkdtemp(prefix="phase18b2-"))
        self.out = self.root / "delivery"
        self.out.mkdir()
        self.drx_path = self.root / "look.drx"
        self.drx_path.write_bytes(b"<drx />")
        self.drx = {"path": str(self.drx_path), "sha256": self._sha_file(self.drx_path), "size": self.drx_path.stat().st_size, "node_count": 3, "nodes": [
            {"index": 0, "name": "balance", "role": "technical_balance"},
            {"index": 1, "name": "look", "role": "creative_palette"},
            {"index": 2, "name": "protect", "role": "hdr_highlight"},
        ]}
        self.style = build_style_card(self.ctx, style_name="restrained winter", reference_words="cool, quiet winter travel; preserve faces and snow detail")
        self.targets = [
            {"timeline_item_id": "clip-b", "media_pool_item_id": "media-b", "track_type": "video", "track_index": 1, "item_index": 1},
            {"timeline_item_id": "clip-a", "media_pool_item_id": "media-a", "track_type": "video", "track_index": 1, "item_index": 0},
        ]
        self.recovery = {"version_name": "B2 winter v1", "required": True}
        self.grade = build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=self.drx, recovery=self.recovery, technical_balance_steps=["exposure_balance", "white_balance_match"], creative_steps=["restrained_palette", "hdr_highlight_rolloff"], status="plan")
        self.grade_request = build_grade_execution_request(self.ctx, self.grade, self.style, mode="dry_run")
        self.grade_responses = self._grade_responses(self.grade_request)
        self.grade_receipt = build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=self.grade_responses, status="dry_run_verified")
        self.frames = self._frames(self.grade_receipt["grade_execution_receipt_sha256"])
        self.qc = build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=self.frames)
        self.profile = build_delivery_profile(self.ctx, profile_id="hero-pq-v1", output_root=str(self.out), container="mov", codec="ProRes422HQ", resolution={"width": 3840, "height": 2160}, fps={"numerator": 24, "denominator": 1}, color_space="Rec.2020 PQ", hdr_metadata={"transfer": "PQ", "mastering": "local"})

    def tearDown(self):
        self.b1.tearDown()

    @staticmethod
    def _sha_file(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _png(self, name: str, color: tuple[int, int, int]) -> dict:
        path = self.root / name
        Image.new("RGB", (8, 8), color).save(path, format="PNG")
        return {"path": str(path), "sha256": self._sha_file(path), "size": path.stat().st_size}

    def _validation(self):
        raw = {"validated": True, "drx_sha256": self.drx["sha256"], "pq_constraints": ["Rec.2020 PQ", "preserve highlight detail"], "node_roles": [node["role"] for node in self.drx["nodes"]], "node_count": 3}
        artifact = {"artifact_version": "phase18b2.drx_validation.v1", "tool": "davinci-resolve-advanced", "tool_version": "local-test", "drx_sha256": self.drx["sha256"], "raw_report_json": json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")), "raw_report_sha256": canonical_sha256(raw)}
        artifact["validation_artifact_sha256"] = canonical_sha256(artifact)
        return artifact

    def _apply_plan(self):
        return build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=self.drx, recovery=self.recovery, technical_balance_steps=["exposure_balance"], creative_steps=["restrained_palette"], drx_validation=self._validation(), status="pending")

    def _grade_responses(self, request: dict, *, wrong_item: str | None = None, malformed_snapshot: bool = False):
        responses = []
        for step in request["steps"]:
            action = step["action"]
            locator = step["params"]["locator"]
            if action == "grade_boundary_report":
                responses.append({"capabilities": {"supported": {}}, "item": {"id": wrong_item or locator["timeline_item_id"]}, "color_groups": {}, "gallery": {}, "timeline_graph": {}})
            elif action == "grade_version_snapshot":
                responses.append({"current": None, "local": ["ordinary text"] if malformed_snapshot else [self.recovery["version_name"]], "remote": [], "errors": []})
            elif action == "probe_node_graph":
                responses.append({"available": True, "source": "item", "nodes": [] if step["params"]["phase"] == "before" else copy.deepcopy(self.drx["nodes"])})
            else:
                if step["params"]["dry_run"]:
                    responses.append({"success": True, "path": step["params"]["path"], "source": "item", "grade_mode": 0, "would_apply": True})
                else:
                    responses.append({"success": True, "path": step["params"]["path"], "source": "item"})
        return responses

    def _frames(self, execution_sha: str, *, wrong_render: str | None = None, wrong_target: str | None = None, text_file: bool = False, origin: str = "synthetic_test", extra_before: bool = False):
        rows = []
        for index, target in enumerate(self.grade["targets"]):
            for phase, color in (("before", (80, 90, 100)), ("after", (140, 160, 190))):
                path = self.root / f"{target['timeline_item_id']}-{phase}.png"
                if text_file:
                    path.write_text("not an image", encoding="utf-8")
                else:
                    Image.new("RGB", (8, 8), tuple(min(255, channel + index * 7) for channel in color)).save(path, format="PNG")
                rows.append({"frame_id": f"{target['timeline_item_id']}-{phase}", "phase": phase, "path": str(path), "sha256": self._sha_file(path), "size": path.stat().st_size, "time_seconds": float(index + 1), "timeline_item_id": wrong_target or target["timeline_item_id"], "camera_group": "iphone-log", "lighting_group": "snow-day", "origin": origin, "duplicate_timeline_id": self.ctx["executed_receipt"]["duplicate_timeline_id"], "resolve_render_receipt_sha256": wrong_render if wrong_render is not None else ("a" * 64 if origin == "resolve_rendered_post_grade" else None), "grade_execution_receipt_sha256": execution_sha, "description": f"{phase} {target['timeline_item_id']} snow highlight detail"})
                if extra_before and phase == "before":
                    extra = dict(rows[-1]); extra["frame_id"] += "-extra"; extra_path = self.root / f"{target['timeline_item_id']}-before-extra.png"; Image.new("RGB", (8, 8), (7 + index, 8 + index, 9 + index)).save(extra_path, format="PNG"); extra.update({"path": str(extra_path), "sha256": self._sha_file(extra_path), "size": extra_path.stat().st_size, "description": f"extra before {target['timeline_item_id']} detail"}); rows.append(extra)
        return rows

    def _delivery_request(self):
        return build_delivery_execution_request(self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, mode="dry_run")

    def _approved_profile(self):
        payload = {key: self.profile[key] for key in self.profile if key not in {"approval_bundle", "status", "delivery_profile_sha256"}}
        subject = canonical_sha256(payload)
        row = {"id": "delivery-approval", "revision": 1, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": {"stage": "delivery_profile", "subject_sha256": subject, "approved": True}, "prev_hash": "0" * 64}
        row["entry_hash"] = canonical_sha256(row)
        approval = build_delivery_profile_approval(self.ctx, subject, decision_log=[row])
        return build_delivery_profile(self.ctx, profile_id="hero-pq-v1", output_root=str(self.out), container="mov", codec="ProRes422HQ", resolution={"width": 3840, "height": 2160}, fps={"numerator": 24, "denominator": 1}, color_space="Rec.2020 PQ", hdr_metadata={"transfer": "PQ", "mastering": "local"}, approval_bundle=approval)

    def _delivery_responses(self, request):
        settings = request["steps"][1]["params"]["settings"]
        responses = [{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}, {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}]
        if len(request["steps"]) == 3:
            step = request["steps"][2]; responses.append({"success": True, "validation": {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}, "format": step["params"]["format"], "codec": step["params"]["codec"]})
        return responses

    def test_style_name_only_is_restrained_and_reference_image_must_decode(self):
        validate_style_card(self.style, self.ctx)
        bad = self.root / "fake.jpg"; bad.write_text("not pixels", encoding="utf-8")
        with self.assertRaises(BlueprintError): build_style_card(self.ctx, style_name="winter", image_evidence={"path": str(bad), "sha256": self._sha_file(bad), "size": bad.stat().st_size})
        card = build_style_card(self.ctx, style_name="winter", image_evidence=self._png("reference.png", (1, 2, 3)))
        validate_style_card(card, self.ctx)

    def test_sdr_lut_creative_before_balance_and_dolby_before_grade_rejected(self):
        with self.assertRaises(BlueprintError): build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=self.drx, recovery=self.recovery, technical_balance_steps=["exposure_balance"], creative_steps=["Kodak 2383 LUT"], status="plan")
        with self.assertRaises(BlueprintError): build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=self.drx, recovery=self.recovery, technical_balance_steps=["creative_palette"], creative_steps=["density"], status="plan")
        with self.assertRaises(BlueprintError): build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=self.drx, recovery=self.recovery, technical_balance_steps=["exposure_balance"], creative_steps=["density"], dolby_after_grade=True, status="plan")

    def test_drx_bool_spoof_and_tamper_rejected(self):
        bad = copy.deepcopy(self.drx); bad["hdr_safe_validation"] = True
        with self.assertRaises(BlueprintError): build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=bad, recovery=self.recovery, technical_balance_steps=["exposure_balance"], creative_steps=["density"], status="plan")
        plan = self._apply_plan(); plan["drx_validation"]["raw_report_sha256"] = "a" * 64; plan["hdr_grade_plan_sha256"] = canonical_sha256({key: value for key, value in plan.items() if key != "hdr_grade_plan_sha256"})
        with self.assertRaises(BlueprintError): validate_hdr_grade_plan(plan, self.ctx, self.style)

    def test_grade_plan_cannot_mint_verified_qc(self):
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=self.frames, status="verified")

    def test_live_grade_verified_state_is_deferred_without_real_resolve_readback(self):
        apply_plan = self._apply_plan(); apply_request = build_grade_execution_request(self.ctx, apply_plan, self.style, mode="apply")
        with self.assertRaises(BlueprintError): build_grade_execution_receipt(apply_request, self.ctx, apply_plan, self.style, responses=self._grade_responses(apply_request), status="executed_verified", render_receipt_sha256="a" * 64)

    def test_grade_execution_requires_real_action_journal_and_snapshot(self):
        validate_grade_execution_receipt(self.grade_receipt, self.ctx, self.grade_request, self.grade, self.style)
        bad = copy.deepcopy(self.grade_responses); bad[1] = {"current": None, "local": ["ordinary text"], "remote": [], "errors": []}
        with self.assertRaises(BlueprintError): build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=bad, status="dry_run_verified")
        with self.assertRaises(BlueprintError): build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=[], status="failed", failure_reason="x")

    def test_grade_boundary_wrong_item_partial_execution_and_failure_prefix_rejected(self):
        bad = self._grade_responses(self.grade_request, wrong_item="other")
        with self.assertRaises(BlueprintError): build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=bad, status="dry_run_verified")
        error = {"error": {"message": "unsupported", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        prefix = self.grade_responses[:2] + [error]
        receipt = build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=prefix, status="failed", failure_reason="vendor failed")
        validate_grade_execution_receipt(receipt, self.ctx, self.grade_request, self.grade, self.style)
        for rows in ([error, error], prefix + [error], self.grade_responses):
            with self.assertRaises(BlueprintError): build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=rows, status="failed", failure_reason="bad")

    def test_visual_qc_requires_decodable_frames_exact_target_coverage_and_strict_review(self):
        qc = build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=self.frames)
        self.assertEqual(qc["status"], "pending_visual_review")
        validate_visual_qc_receipt(qc, self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request)
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=self._frames(self.grade_receipt["grade_execution_receipt_sha256"], text_file=True))
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=self._frames(self.grade_receipt["grade_execution_receipt_sha256"], wrong_target="not-a-target"))
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=self.frames[:-1])

    def test_visual_qc_outer_resign_duplicate_descriptions_and_wrong_render_are_rejected(self):
        duplicate = copy.deepcopy(self.frames); duplicate[1]["description"] = duplicate[0]["description"]
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=duplicate)
        forged = copy.deepcopy(self.qc); forged["frames"][0]["resolve_render_receipt_sha256"] = "b" * 64; forged["visual_qc_receipt_sha256"] = canonical_sha256({key: value for key, value in forged.items() if key != "visual_qc_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_visual_qc_receipt(forged, self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request)

    def test_delivery_failed_receipt_requires_nonempty_failure_reason(self):
        request = self._delivery_request(); responses = self._delivery_responses(request)
        error = {"error": {"message": "unsupported", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        with self.assertRaises(BlueprintError):
            build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=[responses[0], error], status="failed", failure_reason=None)
        with self.assertRaises(BlueprintError):
            build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=[responses[0], error], status="failed", failure_reason="  ")

    def test_delivery_profile_starts_pending_and_requires_nonrevoked_approval(self):
        self.assertEqual(self.profile["status"], "pending_approval")
        validate_delivery_profile(self.profile, self.ctx)
        payload = {key: self.profile[key] for key in self.profile if key not in {"approval_bundle", "status", "delivery_profile_sha256"}}
        subject = canonical_sha256(payload)
        row = {"id": "delivery-approval", "revision": 1, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": {"stage": "delivery_profile", "subject_sha256": subject, "approved": True}, "prev_hash": "0" * 64}
        row["entry_hash"] = canonical_sha256(row)
        approval = build_delivery_profile_approval(self.ctx, subject, decision_log=[row])
        approved = build_delivery_profile(self.ctx, profile_id="hero-pq-v1", output_root=str(self.out), container="mov", codec="ProRes422HQ", resolution={"width": 3840, "height": 2160}, fps={"numerator": 24, "denominator": 1}, color_space="Rec.2020 PQ", hdr_metadata={"transfer": "PQ", "mastering": "local"}, approval_bundle=approval)
        self.assertEqual(approved["status"], "approved")
        revoked = copy.deepcopy(approved); revoked["approval_bundle"]["decision_log"][0]["payload"]["approved"] = False; revoked["approval_bundle"]["decision_log"][0]["entry_hash"] = canonical_sha256({key: value for key, value in revoked["approval_bundle"]["decision_log"][0].items() if key != "entry_hash"}); revoked["approval_bundle"]["approval_bundle_sha256"] = canonical_sha256({key: value for key, value in revoked["approval_bundle"].items() if key != "approval_bundle_sha256"}); revoked["delivery_profile_sha256"] = canonical_sha256({key: value for key, value in revoked.items() if key != "delivery_profile_sha256"})
        with self.assertRaises(BlueprintError): validate_delivery_profile(revoked, self.ctx)

    def test_delivery_request_is_deterministic_and_receipt_failure_is_prefix_only(self):
        request = self._delivery_request(); self.assertEqual(request, self._delivery_request())
        validate_delivery_execution_request(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)
        responses = self._delivery_responses(request)
        receipt = build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=responses, status="dry_run")
        validate_delivery_execution_receipt(receipt, self.ctx, request, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)
        error = {"error": {"message": "unsupported", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        failed = build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=[responses[0], error], status="failed", failure_reason="vendor failed")
        validate_delivery_execution_receipt(failed, self.ctx, request, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)
        for rows in ([error, error], [responses[0], error, responses[0]], responses):
            with self.assertRaises(BlueprintError): build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=rows, status="failed", failure_reason="bad")

    def test_delivery_receipt_outer_resign_rechecks_every_dependency_action_response_and_status(self):
        request = self._delivery_request(); responses = self._delivery_responses(request); receipt = build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=responses, status="dry_run")
        attacks = []
        bad = copy.deepcopy(receipt); bad["delivery_profile_sha256"] = "b" * 64; attacks.append(bad)
        bad = copy.deepcopy(receipt); bad["responses"][0]["action"] = "prepare_render_job"; attacks.append(bad)
        bad = copy.deepcopy(receipt); bad["responses"][1]["response_json"] = "{}"; attacks.append(bad)
        bad = copy.deepcopy(receipt); bad["status"] = "pending"; attacks.append(bad)
        for forged in attacks:
            forged["delivery_execution_receipt_sha256"] = canonical_sha256({key: value for key, value in forged.items() if key != "delivery_execution_receipt_sha256"})
            with self.assertRaises(BlueprintError): validate_delivery_execution_receipt(forged, self.ctx, request, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)

    def test_delivery_prepare_requires_approval_and_approved_prepare_binds_bundle(self):
        pending = self._delivery_request(); self.assertEqual([step["action"] for step in pending["steps"]], ["export_render_boundary_report", "validate_render_settings"]); self.assertIsNone(pending["delivery_approval_bundle_sha256"])
        forged = copy.deepcopy(pending); forged["steps"].append({"sequence": 3, "tool": "render", "action": "prepare_render_job", "params": {"target_dir": str(self.out), "settings": pending["steps"][1]["params"]["settings"], "format": "mov", "codec": "ProRes422HQ", "dry_run": True}}); forged["delivery_execution_request_sha256"] = canonical_sha256({key: value for key, value in forged.items() if key != "delivery_execution_request_sha256"})
        with self.assertRaises(BlueprintError): validate_delivery_execution_request(forged, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)
        approved = self._approved_profile(); request = build_delivery_execution_request(self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, mode="dry_run"); self.assertEqual(request["steps"][-1]["action"], "prepare_render_job"); self.assertEqual(request["delivery_approval_bundle_sha256"], approved["approval_bundle"]["approval_bundle_sha256"])
        responses = self._delivery_responses(request); receipt = build_delivery_execution_receipt(request, self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=responses, status="dry_run"); validate_delivery_execution_receipt(receipt, self.ctx, request, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)
        revoked = copy.deepcopy(approved); revoked["approval_bundle"]["decision_log"][0]["payload"]["approved"] = False; revoked["approval_bundle"]["decision_log"][0]["entry_hash"] = canonical_sha256({key: value for key, value in revoked["approval_bundle"]["decision_log"][0].items() if key != "entry_hash"}); revoked["approval_bundle"]["approval_bundle_sha256"] = canonical_sha256({key: value for key, value in revoked["approval_bundle"].items() if key != "approval_bundle_sha256"}); revoked["delivery_profile_sha256"] = canonical_sha256({key: value for key, value in revoked.items() if key != "delivery_profile_sha256"})
        with self.assertRaises(BlueprintError): build_delivery_execution_request(self.ctx, revoked, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, mode="dry_run")

    def test_delivery_success_response_semantics_reject_invalid_settings_and_prepare_identity(self):
        request = self._delivery_request(); responses = self._delivery_responses(request)
        for bad in (copy.deepcopy(responses), copy.deepcopy(responses)):
            if bad is not None and len(bad) == 2:
                if bad[1]["valid"] is True: bad[1]["settings"]["CustomName"] = "other.mov"
                else: bad[1]["valid"] = False
            with self.assertRaises(BlueprintError): build_delivery_execution_receipt(request, self.ctx, self.profile, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=bad, status="dry_run")
        approved = self._approved_profile(); preq = build_delivery_execution_request(self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, mode="dry_run"); good = self._delivery_responses(preq); bad = copy.deepcopy(good); bad[2]["validation"]["settings"]["TargetDir"] = str(self.root / "other");
        with self.assertRaises(BlueprintError): build_delivery_execution_receipt(preq, self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=bad, status="dry_run")

    def test_approved_failed_prefix_rechecks_settings_before_terminal_error(self):
        approved = self._approved_profile(); request = build_delivery_execution_request(self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, mode="dry_run")
        responses = self._delivery_responses(request); error = {"error": {"message": "unsupported", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        forged = copy.deepcopy(responses); forged[1]["settings"]["CustomName"] = "evil.mov"
        with self.assertRaises(BlueprintError):
            build_delivery_execution_receipt(request, self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=[forged[0], forged[1], error], status="failed", failure_reason="vendor failed")
        receipt = build_delivery_execution_receipt(request, self.ctx, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request, responses=[responses[0], error], status="failed", failure_reason="vendor failed")
        validate_delivery_execution_receipt(receipt, self.ctx, request, approved, self.grade, self.qc, self.style, self.grade_receipt, self.grade_request)

    def test_qc_rejects_legal_wrong_render_hash_extra_pair_and_origin_spoof(self):
        bad = self._frames(self.grade_receipt["grade_execution_receipt_sha256"], wrong_render="b" * 64)
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=bad)
        bad = self._frames(self.grade_receipt["grade_execution_receipt_sha256"], extra_before=True)
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=bad)
        bad = self._frames(self.grade_receipt["grade_execution_receipt_sha256"], origin="resolve_rendered_post_grade")
        with self.assertRaises(BlueprintError): build_visual_qc_receipt(self.ctx, self.grade, self.style, self.grade_receipt, self.grade_request, frames=bad)

    def test_drx_roles_count_and_each_target_recovery_snapshot_are_exact(self):
        plan = self._apply_plan(); raw = json.loads(plan["drx_validation"]["raw_report_json"]); raw["node_roles"] = list(reversed(raw["node_roles"])); raw_json = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")); plan["drx_validation"]["raw_report_json"] = raw_json; plan["drx_validation"]["raw_report_sha256"] = canonical_sha256(raw); plan["drx_validation"]["validation_artifact_sha256"] = canonical_sha256({key: value for key, value in plan["drx_validation"].items() if key != "validation_artifact_sha256"})
        with self.assertRaises(BlueprintError): build_hdr_grade_plan(self.ctx, self.style, targets=self.targets, drx=self.drx, recovery=self.recovery, technical_balance_steps=["exposure_balance"], creative_steps=["restrained_palette"], drx_validation=plan["drx_validation"], status="pending")
        responses = self._grade_responses(self.grade_request); responses[6]["local"] = []
        with self.assertRaises(BlueprintError): build_grade_execution_receipt(self.grade_request, self.ctx, self.grade, self.style, responses=responses, status="dry_run_verified")


if __name__ == "__main__":
    unittest.main()
