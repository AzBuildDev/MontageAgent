from __future__ import annotations

import copy
import hashlib
import json
import unittest

from scripts.audio_caption_execution import (
    build_audio_approval_bundle,
    build_audio_caption_execution_receipt,
    build_audio_caption_execution_request,
    build_audio_evidence_manifest,
    build_audio_finishing_plan,
    build_audio_measurement_artifact,
    build_caption_plan,
    validate_audio_caption_execution_receipt,
    write_caption_sidecar,
)
from scripts.editing_blueprint import BlueprintError, canonical_sha256, route
from scripts.macos_app_phase21e_b1 import (
    FORBIDDEN_WORKBENCH_KEYS,
    WORKBENCH_KIND,
    _assert_no_forbidden_keys,
    phase18b1_import_ready,
    validate_and_project_phase18b1,
)
from scripts.production_run import attach_phase18a_artifacts
import tests.test_phase19 as _phase19


class Phase21EB1BridgeTests(unittest.TestCase):
    """Pure-layer tests for the Phase 21E-B1 bundle validation and workbench."""

    def setUp(self):
        self.helper = _phase19.Phase19RunTests()
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)

    def _ready(self, run_id="run-b1"):
        manifest, bundle = self.helper._phase18a_ready(run_id=run_id, execution_context="test_only")
        a, runtime, bound, request, executed = self.helper._phase18a_executed(manifest, bundle)
        self.addCleanup(a.tearDown)
        manifest = attach_phase18a_artifacts(
            manifest,
            {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed},
        )
        self.assertEqual(manifest["stages"]["phase18a"]["status"], "verified")
        self.assertEqual(manifest["next_action"], "attach_phase18b1_artifacts")
        context = {
            "executed_receipt": executed,
            "request": request,
            "bound": bound,
            "inventory": runtime,
            "handoff": a._handoff(),
            "phase17": a.phase17,
        }
        return manifest, context

    def _evidence(self, context):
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
            timeline_fps={"numerator": 30000, "denominator": 1001},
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

    def _capability(self, timeline_item_id="audio-item", media_pool_item_id="audio-media"):
        raw = {"capabilities": {"supported": {"item_state": ["timeline item audio property readback"]}}, "track": {}, "item": {"summary": {"timeline_item_id": timeline_item_id, "media_pool_item_id": media_pool_item_id, "track_type": "audio", "track_index": 1}}, "voice_isolation": None, "audio_mapping": {}, "transcription": {}, "fairlight_presets": None, "project_methods": [], "mix_recommendations": {}}
        raw_json = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return [{"action": "timeline.audio_mix_capability_report", "response_sha256": canonical_sha256(raw), "timeline_item_id": timeline_item_id, "media_pool_item_id": media_pool_item_id, "raw_report_json": raw_json}]

    def _approval_row(self, context, subject_kind, subject_sha256):
        blueprint = context["phase17"]["blueprint"]
        stage = route(blueprint["mode"], blueprint["production_profile"])["approval_gates"][-1]
        payload = {"blueprint_sha256": canonical_sha256(blueprint), "subject_kind": subject_kind, "subject_sha256": subject_sha256, "stage": stage, "approved": True}
        row = {"id": "phase18b1-approval", "revision": 1, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": payload, "prev_hash": "0" * 64}
        row["entry_hash"] = canonical_sha256(row)
        return row

    def _finishing(self, context, evidence, *, measurement=None, loudness_target=None, peak_target=None):
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        return build_audio_finishing_plan(
            context, evidence, profile="talking_head", targets=[target],
            operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}],
            capability_readback=self._capability(),
            measurement=measurement, loudness_target=loudness_target, peak_target=peak_target,
        )

    def _responses(self, request, evidence, *, dry_run=False):
        duplicate = evidence["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in request["steps"]:
            action = step["action"]
            if action == "set_current":
                responses.append({"success": True})
            elif action == "get_current":
                responses.append({"name": duplicate["name"], "id": duplicate["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif action == "get_unique_id":
                responses.append({"id": "audio-item"})
            elif action == "get_media_pool_item":
                responses.append({"name": None, "id": "audio-media"})
            elif action == "safe_set_audio_properties":
                responses.append({"success": True, "would_set": {"Volume": -3}, "original": {"Volume": 0}} if dry_run else {"success": True, "results": {"Volume": {"requested": -3, "original": 0, "write": True, "readback": -3}}})
        return responses

    def _live_applied_receipt(self, request, context, evidence, *, finishing_plan=None, approval_bundle=None, responses=None):
        """Hand-assemble a complete live-origin applied receipt (no live builder exists).

        The test only fabricates the *canonical self hash* of an otherwise fully
        bound journal: the mode/plan/approval bindings and every real per-step
        readback response must still satisfy ``validate_audio_caption_execution_receipt``.
        """
        receipt = {
            "artifact_version": "phase18b1.v1",
            "phase18a_binding": evidence["phase18a_binding"],
            "audio_caption_execution_request_sha256": request["audio_caption_execution_request_sha256"],
            "audio_evidence_manifest_sha256": evidence["audio_evidence_manifest_sha256"],
            "evidence_origin": "davinci_resolve_pro_live",
            "status": "applied_verified",
            "responses": copy.deepcopy(responses if responses is not None else self._responses(request, evidence)),
            "transcript_reviewed": False,
            "sidecar_present": False,
            "sidecar_receipt": None,
            "failure_reason": None,
            "failed_step_sequence": None,
            "failed_action": None,
        }
        receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "audio_caption_execution_receipt_sha256"})
        return validate_audio_caption_execution_receipt(receipt, request, context, evidence, finishing_plan=finishing_plan, approval_bundle=approval_bundle)

    def _bundle_apply(self, context, evidence, *, measurement=None, loudness_target=None, peak_target=None):
        finishing = self._finishing(context, evidence, measurement=measurement, loudness_target=loudness_target, peak_target=peak_target)
        approval = build_audio_approval_bundle(context, subject_kind="audio_finishing_plan", subject_sha256=finishing["audio_finishing_plan_sha256"], decision_log=[self._approval_row(context, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])])
        request = build_audio_caption_execution_request(context, evidence, finishing_plan=finishing, approval_bundle=approval, mode="apply")
        receipt = self._live_applied_receipt(request, context, evidence, finishing_plan=finishing, approval_bundle=approval, responses=self._responses(request, evidence))
        return {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": approval, "request": request, "receipt": receipt}

    def _bundle_dry(self, context, evidence):
        finishing = self._finishing(context, evidence)
        request = build_audio_caption_execution_request(context, evidence, finishing_plan=finishing, mode="dry_run")
        receipt = build_audio_caption_execution_receipt(request, context, evidence, finishing_plan=finishing, responses=self._responses(request, evidence, dry_run=True), status="dry_run_verified")
        return {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": None, "request": request, "receipt": receipt}

    def _bundle_caption_dry(self, context, evidence):
        caption = build_caption_plan(
            context, evidence, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt",
            style={"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"},
            safe_area={"left": 0.1, "right": 0.1, "top": 0.1, "bottom": 0.1},
            line_break_policy={"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42},
        )
        request = build_audio_caption_execution_request(context, evidence, caption_plan=caption, mode="dry_run")
        receipt = build_audio_caption_execution_receipt(request, context, evidence, caption_plan=caption, responses=[], status="dry_run_verified")
        return {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": None, "request": request, "receipt": receipt}

    def _bundle_generate(self, context, evidence, *, sidecar=True):
        caption = build_caption_plan(
            context, evidence, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt",
            style={"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"},
            safe_area={"left": 0.1, "right": 0.1, "top": 0.1, "bottom": 0.1},
            line_break_policy={"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42},
        )
        approval = build_audio_approval_bundle(context, subject_kind="caption_plan", subject_sha256=caption["caption_plan_sha256"], decision_log=[self._approval_row(context, "caption_plan", caption["caption_plan_sha256"])])
        request = build_audio_caption_execution_request(context, evidence, caption_plan=caption, approval_bundle=approval, mode="generate", generate_subtitles=True)
        duplicate = evidence["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in request["steps"]:
            action = step["action"]
            if action == "set_current":
                responses.append({"success": True})
            elif action == "get_current":
                responses.append({"name": duplicate["name"], "id": duplicate["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif action == "subtitle_generation_probe":
                responses.append({"success": True, "verified": True, "subtitle_tracks_before": 0, "subtitle_tracks_after": 1, "settings": {}, "ignored_settings": []})
            elif action == "get_track_count":
                responses.append({"count": 1})
            elif action == "get_transcript":
                responses.append({"text": "Hello world Second cue", "cue_count": 2, "has_subtitles": True, "cues": [{"text": "Hello world", "start": 0, "end": 100}, {"text": "Second cue", "start": 120, "end": 220}]})
        sidecar_receipt = None
        if sidecar:
            sidecar_receipt = write_caption_sidecar(caption, self.helper.temp.name, "b1-captions.srt", context=context, manifest=evidence)
        receipt = build_audio_caption_execution_receipt(request, context, evidence, caption_plan=caption, approval_bundle=approval, responses=responses, status="generated_pending_review", sidecar_receipt=sidecar_receipt)
        return {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": approval, "request": request, "receipt": receipt}

    def _bundle_failed(self, context, evidence):
        finishing = self._finishing(context, evidence)
        approval = build_audio_approval_bundle(context, subject_kind="audio_finishing_plan", subject_sha256=finishing["audio_finishing_plan_sha256"], decision_log=[self._approval_row(context, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])])
        request = build_audio_caption_execution_request(context, evidence, finishing_plan=finishing, approval_bundle=approval, mode="apply")
        error = {"error": {"message": "vendor refused the audio write", "code": "E_WRITE_REFUSED", "category": "permission", "retryable": False}}
        receipt = build_audio_caption_execution_receipt(request, context, evidence, finishing_plan=finishing, approval_bundle=approval, responses=[{"success": True}, error], status="failed", failure_reason="vendor refused the audio write")
        return {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": approval, "request": request, "receipt": receipt}

    def _assert_inputs_unchanged(self, manifest, bundle, manifest_before, bundle_before):
        self.assertEqual(manifest, manifest_before)
        self.assertEqual(bundle, bundle_before)

    def test_applied_preview_projects_full_workbench_and_leaves_inputs_unchanged(self):
        manifest, context = self._ready("run-b1-applied")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        updated, workbench = validate_and_project_phase18b1(manifest, bundle)
        self.assertIsNot(updated, manifest)
        self.assertEqual(updated["next_action"], "await_live_grade_or_visual_qc")
        self.assertEqual(workbench["kind"], WORKBENCH_KIND)
        self.assertEqual(workbench["bundle_sha256"], canonical_sha256(bundle))
        self.assertIs(workbench["import_ready"], True)
        self.assertEqual(workbench["resulting_stage_status"], "verified")
        self.assertEqual(workbench["receipt_status"], "applied_verified")
        self.assertEqual(workbench["execution_mode"], "apply")
        self.assertEqual(workbench["resulting_manifest_sha256"], updated["production_run_manifest_sha256"])
        evidence_projection = workbench["evidence"]
        self.assertEqual(evidence_projection["audio_evidence_manifest_sha256"], evidence["audio_evidence_manifest_sha256"])
        self.assertEqual(evidence_projection["origin"], "local_transcript_review")
        self.assertEqual(evidence_projection["review_status"], "reviewed")
        self.assertIs(evidence_projection["heard_audio"], False)
        self.assertEqual(evidence_projection["language"], "en")
        self.assertEqual(evidence_projection["timeline"], {"fps": {"numerator": 30000, "denominator": 1001}, "start_frame": 0, "end_frame": 300})
        self.assertEqual(evidence_projection["cue_count"], 2)
        self.assertIsNone(workbench["caption"])
        finishing = workbench["finishing"]
        self.assertEqual(finishing["audio_finishing_plan_sha256"], bundle["finishing_plan"]["audio_finishing_plan_sha256"])
        self.assertEqual(finishing["status"], "ready_for_approval")
        self.assertEqual(finishing["profile"], "talking_head")
        self.assertEqual(finishing["targets"], [{"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}])
        self.assertEqual(finishing["operations"], [{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}])
        self.assertIsNone(finishing["measurement"])
        self.assertIsNone(finishing["loudness_target"])
        self.assertIsNone(finishing["peak_target"])
        approval = workbench["approval"]
        self.assertEqual(approval["approval_bundle_sha256"], bundle["approval_bundle"]["approval_bundle_sha256"])
        self.assertEqual(approval["subject_kind"], "audio_finishing_plan")
        self.assertEqual(approval["subject_sha256"], bundle["finishing_plan"]["audio_finishing_plan_sha256"])
        request = workbench["request"]
        self.assertEqual(request["audio_caption_execution_request_sha256"], bundle["request"]["audio_caption_execution_request_sha256"])
        self.assertEqual(request["steps"], [{"sequence": step["sequence"], "tool": step["tool"], "action": step["action"], "readback_required": step["readback_required"]} for step in bundle["request"]["steps"]])
        self.assertEqual(request["custom_caption_delivery"], "sidecar_only")
        self.assertEqual(request["external_actions"], {"cloud": False, "tts": False, "music_generation": False})
        receipt = workbench["receipt"]
        self.assertEqual(receipt["audio_caption_execution_receipt_sha256"], bundle["receipt"]["audio_caption_execution_receipt_sha256"])
        self.assertIs(receipt["sidecar_present"], False)
        self.assertIsNone(receipt["sidecar"])
        self.assertIsNone(receipt["failure_reason"])
        self.assertIsNone(receipt["failed_step"])
        self.assertIsNone(receipt["failed_action"])
        self.assertTrue(phase18b1_import_ready(updated, bundle))
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_dry_caption_dry_and_failed_import_ready_false_and_stage_pending(self):
        for run_id, builder in (
            ("run-b1-dry", self._bundle_dry),
            ("run-b1-caption-dry", lambda ctx, evidence: self._bundle_caption_dry(ctx, evidence)),
            ("run-b1-failed", self._bundle_failed),
        ):
            with self.subTest(run_id=run_id):
                manifest, context = self._ready(run_id)
                evidence = self._evidence(context)
                bundle = builder(context, evidence)
                manifest_before = copy.deepcopy(manifest)
                bundle_before = copy.deepcopy(bundle)
                updated, workbench = validate_and_project_phase18b1(manifest, bundle)
                self.assertEqual(updated["stages"]["audio_captions"]["status"], "pending")
                self.assertEqual(updated["stages"]["audio_captions"]["evidence_context"], "pending_review")
                self.assertEqual(updated["next_action"], "attach_phase18b1_artifacts")
                self.assertIs(workbench["import_ready"], False)
                self.assertFalse(phase18b1_import_ready(updated, bundle))
                self.assertEqual(workbench["resulting_stage_status"], "pending")
                self.assertEqual(workbench["receipt_status"], bundle["receipt"]["status"])
                self.assertEqual(workbench["execution_mode"], bundle["request"]["mode"])
                self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_caption_dry_run_projects_caption_fields_through_adapter(self):
        manifest, context = self._ready("run-b1-caption")
        evidence = self._evidence(context)
        bundle = self._bundle_caption_dry(context, evidence)
        updated, workbench = validate_and_project_phase18b1(manifest, bundle)
        self.assertEqual(workbench["execution_mode"], "dry_run")
        self.assertEqual(workbench["receipt_status"], "dry_run_verified")
        self.assertIsNone(workbench["finishing"])
        self.assertIsNone(workbench["approval"])
        caption = workbench["caption"]
        self.assertEqual(caption["caption_plan_sha256"], bundle["caption_plan"]["caption_plan_sha256"])
        self.assertEqual(caption["format"], "srt")
        self.assertEqual(caption["profile"], "talking_head")
        self.assertEqual(caption["style"], {"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"})
        self.assertEqual(caption["safe_area"], {"left": 0.1, "right": 0.1, "top": 0.1, "bottom": 0.1})
        self.assertEqual(caption["line_break_policy"], {"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42})
        self.assertEqual([cue["cue_id"] for cue in caption["cues"]], ["c1", "c2"])
        for projected, source in zip(caption["cues"], bundle["caption_plan"]["cues"]):
            self.assertEqual(projected["order"], source["order"])
            self.assertEqual(projected["start"], source["start_frame"])
            self.assertEqual(projected["end"], source["end_frame"])
            self.assertEqual(projected["text"], source["text"])
            self.assertEqual(projected["text_sha"], source["cue_text_sha256"])
        self.assertIs(workbench["receipt"]["sidecar_present"], False)

    def test_generated_pending_review_bundle_projects_pending_workbench_and_leaves_inputs_unchanged(self):
        manifest, context = self._ready("run-b1-generated")
        evidence = self._evidence(context)
        bundle = self._bundle_generate(context, evidence, sidecar=True)
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        updated, workbench = validate_and_project_phase18b1(manifest, bundle)
        self.assertIsNot(updated, manifest)
        stage = updated["stages"]["audio_captions"]
        self.assertEqual(stage["status"], "pending")
        self.assertEqual(stage["evidence_context"], "pending_review")
        self.assertNotEqual(stage["status"], "verified")
        self.assertEqual(updated["next_action"], "attach_phase18b1_artifacts")
        self.assertEqual(updated["gaps"][0]["code"], "audio-caption-review-pending")
        self.assertEqual(workbench["kind"], WORKBENCH_KIND)
        self.assertEqual(workbench["bundle_sha256"], canonical_sha256(bundle))
        self.assertEqual(workbench["resulting_stage_status"], "pending")
        self.assertNotEqual(workbench["resulting_stage_status"], "verified")
        self.assertEqual(workbench["receipt_status"], "generated_pending_review")
        self.assertEqual(workbench["execution_mode"], "generate")
        self.assertIs(workbench["import_ready"], False)
        self.assertFalse(phase18b1_import_ready(updated, bundle))
        self.assertEqual(workbench["resulting_manifest_sha256"], updated["production_run_manifest_sha256"])
        self.assertIsNone(workbench["finishing"])
        evidence_projected = workbench["evidence"]
        self.assertEqual(evidence_projected["audio_evidence_manifest_sha256"], bundle["audio_evidence_manifest"]["audio_evidence_manifest_sha256"])
        self.assertEqual(evidence_projected["origin"], "local_transcript_review")
        self.assertEqual(evidence_projected["review_status"], "reviewed")
        self.assertIs(evidence_projected["heard_audio"], False)
        self.assertEqual(evidence_projected["language"], "en")
        self.assertEqual(evidence_projected["cue_count"], 2)
        caption = workbench["caption"]
        self.assertEqual(caption["caption_plan_sha256"], bundle["caption_plan"]["caption_plan_sha256"])
        self.assertEqual(caption["format"], "srt")
        self.assertEqual(caption["profile"], "talking_head")
        self.assertEqual(caption["style"], {"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"})
        self.assertEqual(caption["safe_area"], {"left": 0.1, "right": 0.1, "top": 0.1, "bottom": 0.1})
        self.assertEqual(caption["line_break_policy"], {"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42})
        self.assertEqual([cue["cue_id"] for cue in caption["cues"]], ["c1", "c2"])
        for projected, source in zip(caption["cues"], bundle["caption_plan"]["cues"]):
            self.assertEqual(projected["order"], source["order"])
            self.assertEqual(projected["start"], source["start_frame"])
            self.assertEqual(projected["end"], source["end_frame"])
            self.assertEqual(projected["text"], source["text"])
            self.assertEqual(projected["text_sha"], source["cue_text_sha256"])
        approval = workbench["approval"]
        self.assertEqual(approval["approval_bundle_sha256"], bundle["approval_bundle"]["approval_bundle_sha256"])
        self.assertEqual(approval["subject_kind"], "caption_plan")
        self.assertEqual(approval["subject_sha256"], bundle["caption_plan"]["caption_plan_sha256"])
        request = workbench["request"]
        self.assertEqual(request["audio_caption_execution_request_sha256"], bundle["request"]["audio_caption_execution_request_sha256"])
        self.assertEqual(request["steps"], [{"sequence": step["sequence"], "tool": step["tool"], "action": step["action"], "readback_required": step["readback_required"]} for step in bundle["request"]["steps"]])
        self.assertEqual(request["custom_caption_delivery"], bundle["request"]["custom_caption_delivery"])
        self.assertEqual(request["external_actions"], bundle["request"]["external_actions"])
        self.assertIs(workbench["receipt"]["sidecar_present"], True)
        source_sidecar = bundle["receipt"]["sidecar_receipt"]
        self.assertEqual(workbench["receipt"]["sidecar"], {
            "path": source_sidecar["path"],
            "format": source_sidecar["format"],
            "sha256": source_sidecar["sha256"],
            "size": source_sidecar["size"],
            "cue_count": source_sidecar["cue_count"],
            "resolve_insertion": "not_supported_by_public_api",
            "sidecar_receipt_sha256": source_sidecar["sidecar_receipt_sha256"],
        })
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_sidecar_receipt_projection_is_compact_and_grounded_in_validated_receipt(self):
        from scripts.macos_app_phase21e_b1 import _project_receipt
        manifest, context = self._ready("run-b1-sidecar")
        evidence = self._evidence(context)
        bundle = self._bundle_generate(context, evidence, sidecar=True)
        self.assertEqual(bundle["receipt"]["status"], "generated_pending_review")
        projected = _project_receipt(bundle["receipt"])
        self.assertIs(projected["sidecar_present"], True)
        sidecar = projected["sidecar"]
        source = bundle["receipt"]["sidecar_receipt"]
        self.assertEqual(sidecar, {
            "path": source["path"],
            "format": source["format"],
            "sha256": source["sha256"],
            "size": source["size"],
            "cue_count": source["cue_count"],
            "resolve_insertion": "not_supported_by_public_api",
            "sidecar_receipt_sha256": source["sidecar_receipt_sha256"],
        })
        self.assertNotIn('"sidecar_receipt":', json.dumps(sidecar))
        _assert_no_forbidden_keys(projected)

    def test_failed_workbench_projects_terminal_failure_fields(self):
        manifest, context = self._ready("run-b1-fail")
        evidence = self._evidence(context)
        bundle = self._bundle_failed(context, evidence)
        updated, workbench = validate_and_project_phase18b1(manifest, bundle)
        self.assertEqual(workbench["execution_mode"], "apply")
        self.assertEqual(workbench["receipt_status"], "failed")
        receipt = workbench["receipt"]
        self.assertEqual(receipt["failure_reason"], "vendor refused the audio write")
        self.assertEqual(receipt["failed_step"], 2)
        self.assertEqual(receipt["failed_action"], "get_current")
        self.assertEqual(updated["gaps"][0]["code"], "audio-caption-review-pending")

    def test_measurement_loudness_peak_are_compactly_projected(self):
        manifest, context = self._ready("run-b1-measurement")
        evidence = self._evidence(context)
        duplicate_id = evidence["phase18a_binding"]["duplicate_timeline"]["id"]
        measurement = build_audio_measurement_artifact(
            context, evidence,
            raw_report={"timeline_item_id": duplicate_id, "loudness": {"value": -23.0, "unit": "LKFS"}, "peak": {"value": -1.5, "unit": "dBTP"}},
        )
        bundle = self._bundle_apply(context, evidence, measurement=measurement, loudness_target=measurement["loudness"], peak_target=measurement["peak"])
        updated, workbench = validate_and_project_phase18b1(manifest, bundle)
        finishing = workbench["finishing"]
        self.assertEqual(finishing["measurement"], {"measurement_sha256": measurement["measurement_sha256"], "raw_report_sha256": measurement["raw_report_sha256"], "loudness": {"value": -23.0, "unit": "LKFS"}, "peak": {"value": -1.5, "unit": "dBTP"}})
        self.assertEqual(finishing["loudness_target"], {"value": -23.0, "unit": "LKFS"})
        self.assertEqual(finishing["peak_target"], {"value": -1.5, "unit": "dBTP"})
        self.assertNotIn("raw_report_json", json.dumps(finishing))

    def test_exact_bundle_keys_required(self):
        manifest, context = self._ready("run-b1-keys")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        for missing in bundle:
            partial = {key: value for key, value in bundle.items() if key != missing}
            with self.subTest(missing=missing):
                with self.assertRaises(BlueprintError):
                    validate_and_project_phase18b1(manifest, partial)
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, dict(bundle, forged={"forged": True}))
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, "not-a-bundle")

    def test_tamper_fails_closed_and_inputs_unchanged(self):
        manifest, context = self._ready("run-b1-tamper")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        manifest_before = copy.deepcopy(manifest)
        bundle_before = copy.deepcopy(bundle)
        generate_bundle = self._bundle_generate(context, evidence, sidecar=True)
        tampered_cue = copy.deepcopy(bundle)
        tampered_cue["audio_evidence_manifest"]["cues"][0]["text"] = "Tampered text"
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, tampered_cue)
        tampered_receipt = copy.deepcopy(bundle)
        tampered_receipt["receipt"]["status"] = "applied_verified"
        tampered_receipt["receipt"]["responses"][-1]["results"]["Volume"]["readback"] = -9
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, tampered_receipt)
        tampered_binding = copy.deepcopy(bundle)
        tampered_binding["request"]["steps"][0]["sequence"] = 99
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, tampered_binding)
        cross_subject_generate = copy.deepcopy(generate_bundle)
        finishing = self._finishing(context, evidence)
        cross_subject_generate["approval_bundle"] = build_audio_approval_bundle(
            context,
            subject_kind="audio_finishing_plan",
            subject_sha256=finishing["audio_finishing_plan_sha256"],
            decision_log=[self._approval_row(context, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])],
        )
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, cross_subject_generate)
        cross_subject_apply = copy.deepcopy(bundle)
        cross_subject_apply["approval_bundle"] = generate_bundle["approval_bundle"]
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, cross_subject_apply)
        tampered_caption_plan = copy.deepcopy(generate_bundle)
        tampered_caption_plan["caption_plan"]["cues"][0]["text"] = "Tampered caption"
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, tampered_caption_plan)
        tampered_generate_receipt = copy.deepcopy(generate_bundle)
        tampered_generate_receipt["receipt"]["status"] = "applied_verified"
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, tampered_generate_receipt)
        self._assert_inputs_unchanged(manifest, bundle, manifest_before, bundle_before)

    def test_local_builder_cannot_mint_applied_receipt(self):
        manifest, context = self._ready("run-b1-mint")
        evidence = self._evidence(context)
        finishing = self._finishing(context, evidence)
        approval = build_audio_approval_bundle(context, subject_kind="audio_finishing_plan", subject_sha256=finishing["audio_finishing_plan_sha256"], decision_log=[self._approval_row(context, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])])
        request = build_audio_caption_execution_request(context, evidence, finishing_plan=finishing, approval_bundle=approval, mode="apply")
        with self.assertRaises(BlueprintError):
            build_audio_caption_execution_receipt(request, context, evidence, finishing_plan=finishing, approval_bundle=approval, responses=self._responses(request, evidence), status="applied_verified")

    def test_forged_applied_receipt_with_local_origin_fails(self):
        manifest, context = self._ready("run-b1-forge-local")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        forged = copy.deepcopy(bundle)
        forged["receipt"]["evidence_origin"] = "local_contract_validation"
        forged["receipt"]["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged["receipt"].items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError):
            validate_audio_caption_execution_receipt(forged["receipt"], bundle["request"], context, evidence, finishing_plan=bundle["finishing_plan"], approval_bundle=bundle["approval_bundle"])
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, forged)

    def test_applied_receipt_missing_or_unknown_origin_fails_schema(self):
        manifest, context = self._ready("run-b1-origin-schema")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        for origin in (None, "synthetic_test", "davinci_resolve_pro_live_local"):
            with self.subTest(origin=origin):
                forged = copy.deepcopy(bundle)
                if origin is None:
                    del forged["receipt"]["evidence_origin"]
                else:
                    forged["receipt"]["evidence_origin"] = origin
                forged["receipt"]["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged["receipt"].items() if k != "audio_caption_execution_receipt_sha256"})
                with self.assertRaises(BlueprintError):
                    validate_audio_caption_execution_receipt(forged["receipt"], bundle["request"], context, evidence, finishing_plan=bundle["finishing_plan"], approval_bundle=bundle["approval_bundle"])

    def test_non_applied_receipt_cannot_claim_live_origin(self):
        manifest, context = self._ready("run-b1-live-claim")
        evidence = self._evidence(context)
        generate_bundle = self._bundle_generate(context, evidence, sidecar=True)
        forged = copy.deepcopy(generate_bundle)
        forged["receipt"]["evidence_origin"] = "davinci_resolve_pro_live"
        forged["receipt"]["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged["receipt"].items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError):
            validate_audio_caption_execution_receipt(forged["receipt"], forged["request"], context, evidence, caption_plan=forged["caption_plan"], approval_bundle=forged["approval_bundle"])
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, forged)

    def test_hand_assembled_live_applied_receipt_import_ready_and_origin_projected(self):
        manifest, context = self._ready("run-b1-live-ready")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        self.assertEqual(bundle["receipt"]["evidence_origin"], "davinci_resolve_pro_live")
        updated, workbench = validate_and_project_phase18b1(manifest, bundle)
        self.assertIs(workbench["import_ready"], True)
        self.assertTrue(phase18b1_import_ready(updated, bundle))
        self.assertEqual(workbench["receipt_status"], "applied_verified")
        self.assertEqual(workbench["receipt"]["evidence_origin"], "davinci_resolve_pro_live")

    def test_tampered_live_origin_claim_fails_after_rehash(self):
        manifest, context = self._ready("run-b1-tamper-origin")
        evidence = self._evidence(context)
        bundle = self._bundle_apply(context, evidence)
        forged = copy.deepcopy(bundle)
        forged["receipt"]["status"] = "generated_pending_review"
        forged["receipt"]["evidence_origin"] = "davinci_resolve_pro_live"
        forged["receipt"]["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged["receipt"].items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError):
            validate_audio_caption_execution_receipt(forged["receipt"], forged["request"], context, evidence, finishing_plan=forged["finishing_plan"], approval_bundle=forged["approval_bundle"])
        with self.assertRaises(BlueprintError):
            validate_and_project_phase18b1(manifest, forged)

    def test_workbench_recursively_forbids_raw_json_and_confirm_tokens(self):
        manifest, context = self._ready("run-b1-forbidden")
        evidence = self._evidence(context)
        bundles = {
            "applied": self._bundle_apply(context, evidence),
            "caption_dry": self._bundle_caption_dry(context, evidence),
            "failed": self._bundle_failed(context, evidence),
            "dry": self._bundle_dry(context, evidence),
        }
        for name, bundle in bundles.items():
            with self.subTest(bundle=name):
                updated, workbench = validate_and_project_phase18b1(manifest, bundle)
                _assert_no_forbidden_keys(workbench)
                dumped = json.dumps(workbench)
                for token in FORBIDDEN_WORKBENCH_KEYS:
                    self.assertNotIn(token, dumped)
        with self.assertRaises(BlueprintError):
            _assert_no_forbidden_keys({"nested": {"artifact_json": {"raw": True}}})
        with self.assertRaises(BlueprintError):
            _assert_no_forbidden_keys({"list": [{"response_json": 1}]})

    def test_import_ready_fails_closed_on_other_states_and_garbage(self):
        self.assertFalse(phase18b1_import_ready({}, {}))
        self.assertFalse(phase18b1_import_ready(None, {"receipt": {"status": "applied_verified", "evidence_origin": "davinci_resolve_pro_live"}}))
        self.assertFalse(phase18b1_import_ready({"stages": {"audio_captions": {"status": "verified"}}}, None))
        verified = {"stages": {"audio_captions": {"status": "verified"}}}
        self.assertFalse(phase18b1_import_ready(verified, {"receipt": {"status": "dry_run_verified", "evidence_origin": "local_contract_validation"}}))
        self.assertFalse(phase18b1_import_ready(verified, {"receipt": {"status": "generated_pending_review", "evidence_origin": "local_contract_validation"}}))
        self.assertFalse(phase18b1_import_ready(verified, {"receipt": {"status": "failed", "evidence_origin": "local_contract_validation"}}))
        self.assertFalse(phase18b1_import_ready(verified, {"receipt": {"status": "applied_verified"}}))
        self.assertFalse(phase18b1_import_ready(verified, {"receipt": {"status": "applied_verified", "evidence_origin": "local_contract_validation"}}))
        self.assertFalse(phase18b1_import_ready(verified, {"receipt": {"status": "applied_verified", "evidence_origin": "synthetic_test"}}))
        self.assertTrue(phase18b1_import_ready(verified, {"receipt": {"status": "applied_verified", "evidence_origin": "davinci_resolve_pro_live"}}))
        self.assertFalse(phase18b1_import_ready({"stages": {"audio_captions": {"status": "pending"}}}, {"receipt": {"status": "applied_verified", "evidence_origin": "davinci_resolve_pro_live"}}))


if __name__ == "__main__":
    unittest.main()
