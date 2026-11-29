from __future__ import annotations

import copy
import hashlib
import json
import unittest
from pathlib import Path

from PIL import Image

from scripts.audio_caption_execution import build_audio_evidence_manifest, build_caption_plan
from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.macos_app_phase21e_delivery import (
    BUNDLE_KEYS,
    FORBIDDEN_WORKBENCH_KEYS,
    WORKBENCH_KIND,
    _assert_no_forbidden_keys,
    _is_render_start,
    _project_request,
    delivery_import_ready,
    validate_and_project_delivery,
)
from scripts.production_run import (
    attach_phase18a_artifacts,
    attach_phase18b1_artifacts,
    attach_phase18b2_artifacts,
    record_approval,
    validate_production_run_manifest,
)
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
)


class Phase21EDeliveryBridgeTests(unittest.TestCase):
    """Pure-layer tests for the Phase 21E delivery bundle validation and workbench."""

    def setUp(self):
        from tests.test_phase19 import Phase19RunTests

        self.helper = Phase19RunTests()
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)

    def _ready(self, run_id="run-delivery"):
        manifest, bundle = self.helper._phase18a_ready(run_id=run_id, execution_context="test_only")
        a, runtime, bound, request, executed = self.helper._phase18a_executed(manifest, bundle)
        self.addCleanup(a.tearDown)
        manifest = attach_phase18a_artifacts(
            manifest,
            {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed},
        )
        self.assertEqual(manifest["stages"]["phase18a"]["status"], "verified")
        context = {
            "executed_receipt": executed,
            "request": request,
            "bound": bound,
            "inventory": runtime,
            "handoff": a._handoff(),
            "phase17": a.phase17,
        }
        style = build_style_card(context, style_name="restrained winter", reference_words="cool quiet winter; preserve faces and snow")
        drx_path = Path(self.helper.temp.name) / "look.drx"
        drx_path.write_bytes(b"<drx />")
        drx = {"path": str(drx_path), "sha256": hashlib.sha256(drx_path.read_bytes()).hexdigest(), "size": drx_path.stat().st_size, "node_count": 3, "nodes": [
            {"index": 0, "name": "balance", "role": "technical_balance"},
            {"index": 1, "name": "look", "role": "creative_palette"},
            {"index": 2, "name": "protect", "role": "hdr_highlight"},
        ]}
        targets = [
            {"timeline_item_id": "clip-a", "media_pool_item_id": "media-a", "track_type": "video", "track_index": 1, "item_index": 0},
            {"timeline_item_id": "clip-b", "media_pool_item_id": "media-b", "track_type": "video", "track_index": 1, "item_index": 1},
        ]
        recovery = {"version_name": "B2 winter v1", "required": True}
        grade = build_hdr_grade_plan(context, style, targets=targets, drx=drx, recovery=recovery, technical_balance_steps=["exposure_balance", "white_balance_match"], creative_steps=["restrained_palette", "hdr_highlight_rolloff"], status="plan")
        grade_request = build_grade_execution_request(context, grade, style, mode="dry_run")
        grade_receipt = build_grade_execution_receipt(grade_request, context, grade, style, responses=self._grade_responses(grade_request, drx, recovery), status="dry_run_verified")
        qc = build_visual_qc_receipt(context, grade, style, grade_receipt, grade_request, frames=self._frames(grade_receipt["grade_execution_receipt_sha256"], executed, grade))
        manifest = attach_phase18b2_artifacts(manifest, {"style_card": style, "grade_plan": grade, "grade_request": grade_request, "grade_receipt": grade_receipt, "qc": qc})
        self.assertEqual(manifest["stages"]["style_hdr_qc"]["status"], "pending")
        artifacts = {"style": style, "grade": grade, "grade_request": grade_request, "grade_receipt": grade_receipt, "qc": qc}
        return manifest, context, artifacts

    def _grade_responses(self, request, drx, recovery):
        responses = []
        for step in request["steps"]:
            action = step["action"]
            locator = step["params"]["locator"]
            if action == "grade_boundary_report":
                responses.append({"capabilities": {"supported": {}}, "item": {"id": locator["timeline_item_id"]}, "color_groups": {}, "gallery": {}, "timeline_graph": {}})
            elif action == "grade_version_snapshot":
                responses.append({"current": None, "local": [recovery["version_name"]], "remote": [], "errors": []})
            elif action == "probe_node_graph":
                responses.append({"available": True, "source": "item", "nodes": [] if step["params"]["phase"] == "before" else copy.deepcopy(drx["nodes"])})
            else:
                responses.append({"success": True, "path": step["params"]["path"], "source": "item", "grade_mode": 0, "would_apply": True})
        return responses

    def _frames(self, execution_sha, executed, grade):
        rows = []
        root = Path(self.helper.temp.name)
        for index, target in enumerate(grade["targets"]):
            for phase, color in (("before", (80, 90, 100)), ("after", (140, 160, 190))):
                path = root / f"{target['timeline_item_id']}-{phase}.png"
                Image.new("RGB", (8, 8), tuple(min(255, channel + index * 7) for channel in color)).save(path, format="PNG")
                rows.append({
                    "frame_id": f"{target['timeline_item_id']}-{phase}",
                    "phase": phase,
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "size": path.stat().st_size,
                    "time_seconds": float(index + 1),
                    "timeline_item_id": target["timeline_item_id"],
                    "camera_group": "iphone-log",
                    "lighting_group": "snow-day",
                    "origin": "synthetic_test",
                    "duplicate_timeline_id": executed["duplicate_timeline_id"],
                    "resolve_render_receipt_sha256": None,
                    "grade_execution_receipt_sha256": execution_sha,
                    "description": f"{phase} {target['timeline_item_id']} snow highlight detail",
                })
        return rows

    def _audio_evidence(self, context):
        review = {
            "artifact_version": "phase18b1.audio_review.v1",
            "kind": "local_transcript_review",
            "raw_text": "Hello world Second cue",
            "raw_cues": [{"text": "Hello world", "start": 0, "end": 100}, {"text": "Second cue", "start": 120, "end": 220}],
            "raw_sha256": canonical_sha256({"text": "Hello world Second cue", "cues": [{"text": "Hello world", "start": 0, "end": 100}, {"text": "Second cue", "start": 120, "end": 220}]}),
        }
        sha = lambda text: hashlib.sha256(text.encode("utf-8")).hexdigest()
        return build_audio_evidence_manifest(
            context,
            timeline_fps={"numerator": 24, "denominator": 1},
            timeline_start_frame=0,
            timeline_end_frame=300,
            origin="local_transcript_review",
            evidence_sha256=review["raw_sha256"],
            cues=[
                {"cue_id": "c1", "start_frame": 0, "end_frame": 100, "text": "Hello world", "cue_text_sha256": sha("Hello world"), "evidence_sha256": canonical_sha256(review["raw_cues"][0])},
                {"cue_id": "c2", "start_frame": 120, "end_frame": 220, "text": "Second cue", "cue_text_sha256": sha("Second cue"), "evidence_sha256": canonical_sha256(review["raw_cues"][1])},
            ],
            language="en",
            language_evidence_sha256="d" * 64,
            review_evidence=review,
        )

    def _caption_plan(self, context, evidence):
        return build_caption_plan(
            context,
            evidence,
            profile="talking_head",
            deliverable_profile_sha256="e" * 64,
            format="srt",
            style={"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"},
            safe_area={"left": 0.1, "right": 0.1, "top": 0.1, "bottom": 0.1},
            line_break_policy={"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42},
        )

    def _profile(self, context, *, approval=None, audio=None, caption=None):
        out = Path(self.helper.temp.name) / "delivery"
        out.mkdir(exist_ok=True)
        return build_delivery_profile(
            context,
            profile_id="hero-pq-v1",
            output_root=str(out),
            container="mov",
            codec="ProRes422HQ",
            resolution={"width": 3840, "height": 2160},
            fps={"numerator": 24, "denominator": 1},
            color_space="Rec.2020 PQ",
            hdr_metadata={"transfer": "PQ", "mastering": "local"},
            approval_bundle=approval,
            audio_evidence_manifest=audio,
            caption_plan=caption,
            variants=[{"variant_id": "hero", "filename": "hero-pq-v1.mov", "language": "original"}],
        )

    def _approval(self, context, profile):
        subject = canonical_sha256({key: profile[key] for key in profile if key not in {"approval_bundle", "status", "delivery_profile_sha256"}})
        row = {"id": "delivery-approval", "revision": 1, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": {"stage": "delivery_profile", "subject_sha256": subject, "approved": True}, "prev_hash": "0" * 64}
        row["entry_hash"] = canonical_sha256(row)
        return build_delivery_profile_approval(context, subject, decision_log=[row])

    def _delivery_responses(self, request):
        settings = request["steps"][1]["params"]["settings"]
        responses = [{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}, {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}]
        if len(request["steps"]) == 3:
            step = request["steps"][2]
            responses.append({"success": True, "validation": {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}, "format": step["params"]["format"], "codec": step["params"]["codec"]})
        return responses

    def _bundle(self, context, artifacts, *, approval=None, audio=None, caption=None, status="dry_run", failure_reason=None):
        profile = self._profile(context, approval=approval, audio=audio, caption=caption)
        request = build_delivery_execution_request(context, profile, artifacts["grade"], artifacts["qc"], artifacts["style"], artifacts["grade_receipt"], artifacts["grade_request"], mode="dry_run")
        responses = self._delivery_responses(request)
        if status == "pending":
            responses = responses[:1]
        elif status == "failed":
            error = {"error": {"message": failure_reason or "vendor refused render validation", "code": "E_RENDER_REFUSED", "category": "permission", "retryable": False}}
            responses = responses[:1] + [error]
        receipt = build_delivery_execution_receipt(request, context, profile, artifacts["grade"], artifacts["qc"], artifacts["style"], artifacts["grade_receipt"], artifacts["grade_request"], responses=responses, status=status, failure_reason=failure_reason)
        return {"profile": profile, "grade_plan": artifacts["grade"], "style_card": artifacts["style"], "grade_execution": artifacts["grade_receipt"], "grade_request": artifacts["grade_request"], "qc": artifacts["qc"], "request": request, "receipt": receipt}

    def _assert_inputs_unchanged(self, manifest, bundle, manifest_before, bundle_before):
        self.assertEqual(manifest, manifest_before)
        self.assertEqual(bundle, bundle_before)

    def test_dry_run_positive_replays_in_memory_and_projects_workbench(self):
        manifest, context, artifacts = self._ready("run-delivery-dry")
        bundle = self._bundle(context, artifacts)
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        updated, workbench = validate_and_project_delivery(manifest, bundle)
        self.assertIsNot(updated, manifest)
        self.assertEqual(updated["stages"]["delivery"]["status"], "dry_run")
        self.assertEqual(updated["stages"]["delivery"]["evidence_context"], "dry_run")
        self.assertEqual(updated["next_action"], "attach_phase18b1_artifacts")
        self.assertEqual(updated["trust_chain"]["delivery_profile_sha256"], bundle["profile"]["delivery_profile_sha256"])
        self.assertEqual(updated["trust_chain"]["delivery_execution_request_sha256"], bundle["request"]["delivery_execution_request_sha256"])
        self.assertEqual(updated["trust_chain"]["delivery_execution_receipt_sha256"], bundle["receipt"]["delivery_execution_receipt_sha256"])
        validate_production_run_manifest(updated)
        self.assertEqual(workbench["kind"], WORKBENCH_KIND)
        self.assertEqual(workbench["bundle_sha256"], canonical_sha256(bundle))
        self.assertIs(workbench["import_ready"], False)
        self.assertEqual(workbench["resulting_stage_status"], "dry_run")
        self.assertEqual(workbench["resulting_manifest_sha256"], updated["production_run_manifest_sha256"])
        profile = workbench["profile"]
        self.assertEqual(profile["delivery_profile_sha256"], bundle["profile"]["delivery_profile_sha256"])
        self.assertEqual(profile["status"], "pending_approval")
        self.assertEqual(profile["output_root"], bundle["profile"]["output_root"])
        self.assertEqual(profile["container"], "mov")
        self.assertEqual(profile["codec"], "ProRes422HQ")
        self.assertEqual(profile["resolution"], {"width": 3840, "height": 2160})
        self.assertEqual(profile["fps"], {"numerator": 24, "denominator": 1})
        self.assertEqual(profile["color_space"], "Rec.2020 PQ")
        self.assertEqual(profile["hdr_metadata"], {"transfer": "PQ", "mastering": "local"})
        self.assertEqual(profile["variants"], [{"variant_id": "hero", "filename": "hero-pq-v1.mov", "language": "original"}])
        self.assertIsNone(workbench["approval"])
        self.assertEqual(workbench["dependencies"], {"audio_evidence_manifest": {"present": False, "artifact_sha256": None}, "caption_plan": {"present": False, "artifact_sha256": None}})
        request = workbench["request"]
        self.assertEqual(request["delivery_execution_request_sha256"], bundle["request"]["delivery_execution_request_sha256"])
        self.assertEqual(request["mode"], "dry_run")
        self.assertEqual(request["steps"], [{"sequence": 1, "tool": "render", "action": "export_render_boundary_report"}, {"sequence": 2, "tool": "render", "action": "validate_render_settings"}])
        self.assertIs(request["contains_render_start"], False)
        receipt = workbench["receipt"]
        self.assertEqual(receipt["delivery_execution_receipt_sha256"], bundle["receipt"]["delivery_execution_receipt_sha256"])
        self.assertEqual(receipt["status"], "dry_run")
        self.assertEqual(receipt["mode"], "dry_run")
        self.assertEqual(receipt["response_count"], 2)
        self.assertIsNone(receipt["failure_reason"])
        self.assertIsNone(receipt["failed_step_sequence"])
        self.assertIsNone(receipt["failed_action"])
        self.assertEqual(workbench["key_shas"], {
            "delivery_profile_sha256": bundle["profile"]["delivery_profile_sha256"],
            "delivery_execution_request_sha256": bundle["request"]["delivery_execution_request_sha256"],
            "delivery_execution_receipt_sha256": bundle["receipt"]["delivery_execution_receipt_sha256"],
            "hdr_grade_plan_sha256": bundle["grade_plan"]["hdr_grade_plan_sha256"],
            "style_card_sha256": bundle["style_card"]["style_card_sha256"],
            "grade_execution_request_sha256": bundle["grade_request"]["grade_execution_request_sha256"],
            "grade_execution_receipt_sha256": bundle["grade_execution"]["grade_execution_receipt_sha256"],
            "visual_qc_receipt_sha256": bundle["qc"]["visual_qc_receipt_sha256"],
        })
        self.assertFalse(delivery_import_ready(updated, bundle))
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_pending_positive_replays_in_memory_and_projects_workbench(self):
        manifest, context, artifacts = self._ready("run-delivery-pending")
        bundle = self._bundle(context, artifacts, status="pending")
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        updated, workbench = validate_and_project_delivery(manifest, bundle)
        self.assertEqual(updated["stages"]["delivery"]["status"], "pending")
        self.assertEqual(updated["stages"]["delivery"]["evidence_context"], "pending_review")
        self.assertEqual(updated["next_action"], "attach_phase18b1_artifacts")
        self.assertEqual(updated["stages"]["delivery"]["gaps"][0]["code"], "delivery-live-deferred")
        validate_production_run_manifest(updated)
        self.assertEqual(workbench["resulting_stage_status"], "pending")
        self.assertIs(workbench["import_ready"], False)
        self.assertEqual(workbench["request"]["steps"], [{"sequence": 1, "tool": "render", "action": "export_render_boundary_report"}, {"sequence": 2, "tool": "render", "action": "validate_render_settings"}])
        self.assertIs(workbench["request"]["contains_render_start"], False)
        receipt = workbench["receipt"]
        self.assertEqual(receipt["status"], "pending")
        self.assertEqual(receipt["mode"], "dry_run")
        self.assertEqual(receipt["response_count"], 1)
        self.assertIsNone(receipt["failure_reason"])
        self.assertIsNone(receipt["failed_step_sequence"])
        self.assertIsNone(receipt["failed_action"])
        self.assertFalse(delivery_import_ready(updated, bundle))
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_approved_profile_projects_approval_bundle_without_app_claims(self):
        manifest, context, artifacts = self._ready("run-delivery-approved")
        pending_profile = self._profile(context)
        approval = self._approval(context, pending_profile)
        bundle = self._bundle(context, artifacts, approval=approval)
        updated, workbench = validate_and_project_delivery(manifest, bundle)
        self.assertEqual(workbench["profile"]["status"], "approved")
        approval_projection = workbench["approval"]
        self.assertEqual(approval_projection, {
            "present": True,
            "approval_bundle_sha256": bundle["profile"]["approval_bundle"]["approval_bundle_sha256"],
            "subject_kind": "delivery_profile",
            "subject_sha256": bundle["profile"]["approval_bundle"]["subject_sha256"],
        })
        self.assertEqual([step["action"] for step in workbench["request"]["steps"]], ["export_render_boundary_report", "validate_render_settings", "prepare_render_job"])
        self.assertEqual(workbench["request"]["steps"][2], {"sequence": 3, "tool": "render", "action": "prepare_render_job"})
        self.assertIs(workbench["request"]["contains_render_start"], False)
        self.assertEqual(workbench["receipt"]["response_count"], 3)
        dumped = json.dumps(workbench)
        for claim in ("decision_log", "human_approval", "actor", "render start", "started render"):
            self.assertNotIn(claim, dumped)
        self.assertFalse(delivery_import_ready(updated, bundle))
        self.assertEqual(updated["stages"]["delivery"]["status"], "dry_run")

    def test_audio_and_caption_dependencies_are_compactly_projected(self):
        manifest, context, artifacts = self._ready("run-delivery-deps")
        evidence = self._audio_evidence(context)
        caption = self._caption_plan(context, evidence)
        bundle = self._bundle(context, artifacts, audio=evidence, caption=caption)
        updated, workbench = validate_and_project_delivery(manifest, bundle)
        dependencies = workbench["dependencies"]
        self.assertEqual(dependencies["audio_evidence_manifest"], {"present": True, "artifact_sha256": bundle["profile"]["audio_evidence_manifest"]["artifact_sha256"]})
        self.assertEqual(dependencies["caption_plan"], {"present": True, "artifact_sha256": bundle["profile"]["caption_plan"]["artifact_sha256"]})
        self.assertNotIn("artifact_json", json.dumps(workbench))
        self.assertEqual(updated["stages"]["delivery"]["status"], "dry_run")

    def test_failed_import_ready_false_and_terminal_failure_fields(self):
        manifest, context, artifacts = self._ready("run-delivery-failed")
        bundle = self._bundle(context, artifacts, status="failed", failure_reason="vendor refused render validation")
        updated, workbench = validate_and_project_delivery(manifest, bundle)
        self.assertEqual(updated["stages"]["delivery"]["status"], "failed")
        self.assertEqual(updated["stages"]["delivery"]["evidence_context"], "pending_review")
        self.assertIs(workbench["import_ready"], False)
        self.assertFalse(delivery_import_ready(updated, bundle))
        receipt = workbench["receipt"]
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["response_count"], 2)
        self.assertEqual(receipt["failure_reason"], "vendor refused render validation")
        self.assertEqual(receipt["failed_step_sequence"], 2)
        self.assertEqual(receipt["failed_action"], "validate_render_settings")

    def test_exact_bundle_keys_required(self):
        manifest, context, artifacts = self._ready("run-delivery-keys")
        bundle = self._bundle(context, artifacts)
        self.assertEqual(set(bundle), BUNDLE_KEYS)
        for missing in bundle:
            partial = {key: value for key, value in bundle.items() if key != missing}
            with self.subTest(missing=missing):
                with self.assertRaises(BlueprintError):
                    validate_and_project_delivery(manifest, partial)
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, dict(bundle, forged={"forged": True}))
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, "not-a-bundle")

    def test_tamper_fails_closed_and_inputs_unchanged(self):
        manifest, context, artifacts = self._ready("run-delivery-tamper")
        bundle = self._bundle(context, artifacts)
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        tampered_profile = copy.deepcopy(bundle)
        tampered_profile["profile"]["container"] = "mp4"
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_profile)
        tampered_request = copy.deepcopy(bundle)
        tampered_request["request"]["steps"].append({"sequence": 3, "tool": "render", "action": "start_render", "params": {}})
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_request)
        tampered_receipt = copy.deepcopy(bundle)
        tampered_receipt["receipt"]["status"] = "verified"
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_receipt)
        tampered_grade = copy.deepcopy(bundle)
        tampered_grade["grade_execution"]["status"] = "executed_verified"
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_grade)
        tampered_qc = copy.deepcopy(bundle)
        tampered_qc["qc"]["status"] = "verified"
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_qc)
        tampered_style = copy.deepcopy(bundle)
        tampered_style["style_card"]["style_name"] = "other style"
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_style)
        tampered_plan = copy.deepcopy(bundle)
        tampered_plan["grade_plan"]["recovery"]["version_name"] = "other version"
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_plan)
        tampered_grade_request = copy.deepcopy(bundle)
        tampered_grade_request["grade_request"]["steps"][0]["sequence"] = 99
        with self.assertRaises(BlueprintError):
            validate_and_project_delivery(manifest, tampered_grade_request)
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_render_start_predicate_flags_only_render_start_actions(self):
        for action in ("start", "start_render", "render_start"):
            with self.subTest(action=action):
                self.assertTrue(_is_render_start({"tool": "render", "action": action}))
        for action in ("export_render_boundary_report", "validate_render_settings", "prepare_render_job"):
            with self.subTest(action=action):
                self.assertFalse(_is_render_start({"tool": "render", "action": action}))
        self.assertFalse(_is_render_start({"tool": "other", "action": "start"}))
        self.assertFalse(_is_render_start("not-a-step"))
        for action in ("start", "start_render", "render_start"):
            with self.subTest(projected=action):
                request = {"delivery_execution_request_sha256": "0" * 64, "mode": "dry_run", "steps": [{"sequence": 1, "tool": "render", "action": action, "params": {}}]}
                self.assertIs(_project_request(request)["contains_render_start"], True)
        request = {"delivery_execution_request_sha256": "0" * 64, "mode": "dry_run", "steps": [{"sequence": 1, "tool": "render", "action": "prepare_render_job", "params": {}}]}
        self.assertIs(_project_request(request)["contains_render_start"], False)

    def test_workbench_profile_mutations_do_not_alias_back_to_bundle(self):
        manifest, context, artifacts = self._ready("run-delivery-isolation")
        bundle = self._bundle(context, artifacts)
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        updated, workbench = validate_and_project_delivery(manifest, bundle)
        workbench["profile"]["resolution"]["width"] = 1
        workbench["profile"]["fps"]["numerator"] = 1
        workbench["profile"]["hdr_metadata"]["transfer"] = "SDR"
        workbench["profile"]["variants"][0]["filename"] = "mutated.mov"
        workbench["request"]["steps"][0]["action"] = "start"
        workbench["receipt"]["response_count"] = 99
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_workbench_recursively_forbids_raw_json_and_confirm_tokens(self):
        manifest, context, artifacts = self._ready("run-delivery-forbidden")
        pending_profile = self._profile(context)
        approval = self._approval(context, pending_profile)
        evidence = self._audio_evidence(context)
        caption = self._caption_plan(context, evidence)
        bundles = {
            "dry_run": self._bundle(context, artifacts),
            "pending": self._bundle(context, artifacts, status="pending"),
            "failed": self._bundle(context, artifacts, status="failed", failure_reason="vendor refused render validation"),
            "approved": self._bundle(context, artifacts, approval=approval),
            "dependencies": self._bundle(context, artifacts, audio=evidence, caption=caption),
        }
        for name, bundle in bundles.items():
            with self.subTest(bundle=name):
                updated, workbench = validate_and_project_delivery(manifest, bundle)
                _assert_no_forbidden_keys(workbench)
                dumped = json.dumps(workbench)
                for token in FORBIDDEN_WORKBENCH_KEYS:
                    self.assertNotIn(token, dumped)
        with self.assertRaises(BlueprintError):
            _assert_no_forbidden_keys({"nested": {"artifact_json": {"raw": True}}})
        with self.assertRaises(BlueprintError):
            _assert_no_forbidden_keys({"list": [{"response_json": 1}]})
        with self.assertRaises(BlueprintError):
            _assert_no_forbidden_keys({"confirm_token": "secret"})

    def test_workbench_never_claims_rendered_delivered_or_verified(self):
        manifest, context, artifacts = self._ready("run-delivery-claims")
        pending_profile = self._profile(context)
        approval = self._approval(context, pending_profile)
        bundles = {
            "dry_run": self._bundle(context, artifacts),
            "pending": self._bundle(context, artifacts, status="pending"),
            "failed": self._bundle(context, artifacts, status="failed", failure_reason="vendor refused render validation"),
            "approved": self._bundle(context, artifacts, approval=approval),
        }
        for name, bundle in bundles.items():
            with self.subTest(bundle=name):
                updated, workbench = validate_and_project_delivery(manifest, bundle)
                self.assertIn(workbench["resulting_stage_status"], {"dry_run", "pending", "failed"})
                self.assertIn(workbench["receipt"]["status"], {"dry_run", "pending", "failed"})
                self.assertIs(workbench["request"]["contains_render_start"], False)
                dumped = json.dumps(workbench)
                for claim in ("rendered", "delivered", "verified", "start_render"):
                    self.assertNotIn(claim, dumped)

    def _at_delivery_boundary(self, run_id="run-delivery-boundary"):
        """Full local pipeline through final_review with an empty delivery stage."""
        manifest, bundle = self.helper._phase18a_ready(run_id=run_id, execution_context="test_only")
        a, runtime, bound, request, executed = self.helper._phase18a_executed(manifest, bundle)
        self.addCleanup(a.tearDown)
        manifest = attach_phase18a_artifacts(
            manifest,
            {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed},
        )
        context = {
            "executed_receipt": executed,
            "request": request,
            "bound": bound,
            "inventory": runtime,
            "handoff": a._handoff(),
            "phase17": a.phase17,
        }
        evidence = self.helper._b1_evidence(context)
        finishing = self.helper._b1_finishing(context, evidence)
        approval = self.helper._b1_approval(context, evidence, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
        b1_request, b1_receipt, b1_approval = self.helper._b1_apply_bundle(context, evidence, finishing, approval)
        manifest = attach_phase18b1_artifacts(
            manifest,
            {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": b1_approval, "request": b1_request, "receipt": b1_receipt},
        )
        b2 = self.helper._b2_live_bundle(context)
        manifest = attach_phase18b2_artifacts(manifest, b2)
        self.assertEqual(manifest["next_action"], "await_approval:final_review")
        manifest = record_approval(manifest, "final_review", approved=True)
        self.assertEqual(manifest["next_action"], "attach_delivery_dry_run_artifacts")
        self.assertEqual(manifest["stages"]["delivery"]["status"], "pending")
        self.assertEqual(manifest["stages"]["delivery"]["artifacts"], [])
        return manifest, context, b2

    def test_delivery_workbench_reachable_after_final_review_and_repeat_attach_closed(self):
        # The empty delivery stage after final_review approval opens the exact
        # one-shot attach boundary, so validate_and_project_delivery replays a
        # dry_run/pending receipt into await_delivery_readback with an
        # import_ready workbench.  A failed receipt also lands deterministically
        # on readback (never back on attach, which the Phase 21E overwrite gate
        # would reject) and fails closed on import_ready.
        manifest, context, b2 = self._at_delivery_boundary("run-delivery-reachable")
        profile = self._profile(context)
        request = build_delivery_execution_request(context, profile, b2["grade_plan"], b2["qc"], b2["style_card"], b2["grade_receipt"], b2["grade_request"], mode="dry_run")
        responses = self._delivery_responses(request)
        cases = {
            "dry_run": (responses, None),
            "pending": (responses[:1], None),
            "failed": (responses[:1] + [{"error": {"message": "vendor refused render validation", "code": "E_RENDER_REFUSED", "category": "permission", "retryable": False}}], "vendor refused render validation"),
        }
        for status, (receipt_responses, failure_reason) in cases.items():
            with self.subTest(status=status):
                receipt = build_delivery_execution_receipt(request, context, profile, b2["grade_plan"], b2["qc"], b2["style_card"], b2["grade_receipt"], b2["grade_request"], responses=receipt_responses, status=status, failure_reason=failure_reason)
                bundle = {"profile": profile, "grade_plan": b2["grade_plan"], "style_card": b2["style_card"], "grade_execution": b2["grade_receipt"], "grade_request": b2["grade_request"], "qc": b2["qc"], "request": request, "receipt": receipt}
                updated, workbench = validate_and_project_delivery(manifest, bundle)
                self.assertEqual(updated["next_action"], "await_delivery_readback")
                self.assertEqual(updated["stages"]["delivery"]["status"], status)
                self.assertEqual(workbench["resulting_stage_status"], status)
                self.assertIs(workbench["import_ready"], status in {"dry_run", "pending"})
                self.assertIs(delivery_import_ready(updated, bundle), status in {"dry_run", "pending"})
                self.assertNotEqual(updated["next_action"], "attach_delivery_dry_run_artifacts")
                validate_production_run_manifest(updated)

    def test_import_ready_rule_dry_run_pending_true_and_all_else_false(self):
        self.assertFalse(delivery_import_ready({}, {}))
        self.assertFalse(delivery_import_ready(None, {"receipt": {"status": "dry_run"}}))
        self.assertFalse(delivery_import_ready({"next_action": "await_delivery_readback"}, None))
        ready = {"next_action": "await_delivery_readback"}
        self.assertTrue(delivery_import_ready(ready, {"receipt": {"status": "dry_run"}}))
        self.assertTrue(delivery_import_ready(ready, {"receipt": {"status": "pending"}}))
        self.assertFalse(delivery_import_ready(ready, {"receipt": {"status": "failed"}}))
        self.assertFalse(delivery_import_ready(ready, {"receipt": {"status": "verified"}}))
        self.assertFalse(delivery_import_ready(ready, {}))
        self.assertFalse(delivery_import_ready(ready, {"receipt": "garbage"}))
        self.assertFalse(delivery_import_ready({"next_action": "attach_delivery_dry_run_artifacts"}, {"receipt": {"status": "dry_run"}}))
        self.assertFalse(delivery_import_ready({"next_action": "await_live_grade_or_visual_qc"}, {"receipt": {"status": "dry_run"}}))


if __name__ == "__main__":
    unittest.main()
