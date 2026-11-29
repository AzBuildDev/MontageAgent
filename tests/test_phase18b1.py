from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.audio_caption_execution import (
    _profile_supports_captions,
    build_audio_caption_execution_receipt,
    build_audio_approval_bundle,
    build_audio_caption_execution_request,
    build_audio_evidence_manifest,
    build_audio_finishing_plan,
    build_audio_measurement_artifact,
    build_caption_plan,
    validate_audio_caption_execution_receipt,
    validate_audio_approval_bundle,
    validate_audio_caption_execution_request,
    validate_audio_evidence_manifest,
    validate_caption_plan,
    write_caption_sidecar,
)
from scripts.editing_blueprint import BlueprintError, canonical_sha256, route, validate_blueprint
from scripts.resolve_execution import build_executed_execution_receipt
from tests.test_phase18a import Phase18ATests


class Phase18B1Tests(unittest.TestCase):
    def setUp(self):
        self.a = Phase18ATests("test_complete_phase17_to_phase18_roundtrip")
        self.a.setUp()
        bound, request, actual, _, pending = self.a._pending()
        executed = build_executed_execution_receipt(
            pending, [self.a._repair(item) for item in actual], request, bound,
            self.a._handoff(), self.a.runtime, self.a.phase17,
        )
        self.ctx = {"executed_receipt": executed, "request": request, "bound": bound,
                    "inventory": self.a.runtime, "handoff": self.a._handoff(),
                    "phase17": self.a.phase17}
        self.manifest = self._audio_evidence(self.ctx)
        self.plan = build_caption_plan(
            self.ctx, self.manifest, profile="talking_head",
            deliverable_profile_sha256="e" * 64, format="srt",
            style={"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"},
            safe_area={"left": .1, "right": .1, "top": .1, "bottom": .1},
            line_break_policy={"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42},
        )

    def _audio_evidence(self, ctx):
        sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
        review = {"artifact_version": "phase18b1.audio_review.v1", "kind": "local_transcript_review", "raw_text": "Hello world Second cue", "raw_cues": [{"text": "Hello world", "start": 0, "end": 100}, {"text": "Second cue", "start": 120, "end": 220}], "raw_sha256": canonical_sha256({"text": "Hello world Second cue", "cues": [{"text": "Hello world", "start": 0, "end": 100}, {"text": "Second cue", "start": 120, "end": 220}]})}
        return build_audio_evidence_manifest(
            ctx, timeline_fps={"numerator": 30000, "denominator": 1001},
            timeline_start_frame=0, timeline_end_frame=300,
            origin="local_transcript_review", evidence_sha256=review["raw_sha256"],
            cues=[
                {"cue_id": "c1", "start_frame": 0, "end_frame": 100,
                 "text": "Hello world", "cue_text_sha256": sha("Hello world"),
                 "evidence_sha256": canonical_sha256(review["raw_cues"][0])},
                {"cue_id": "c2", "start_frame": 120, "end_frame": 220,
                 "text": "Second cue", "cue_text_sha256": sha("Second cue"),
                 "evidence_sha256": canonical_sha256(review["raw_cues"][1])},
            ], language="en", language_evidence_sha256="d" * 64, review_evidence=review,
        )

    def _layered_context(self, layers, profile="story_montage"):
        blueprint = copy.deepcopy(self.a.blueprint)
        blueprint["blueprint_id"] = f"phase16-{profile}-layers"
        blueprint["production_profile"] = profile
        blueprint["delivery_promise"] = route("create", profile)["default_delivery_promise"]
        blueprint["support_layers"] = copy.deepcopy(layers)
        a = Phase18ATests("test_complete_phase17_to_phase18_roundtrip")
        a.setUp()
        self.addCleanup(a.tearDown)
        phase17 = a._phase17_for_blueprint(blueprint)
        a.phase17 = phase17
        _, runtime = a._runtime_for_phase17(phase17)
        a.runtime = runtime
        a.duplicate = runtime["duplicate_timeline"]
        a.original = runtime["original_timeline"]
        bound, request, actual, _, pending = a._pending()
        executed = build_executed_execution_receipt(
            pending, [a._repair(item) for item in actual], request, bound,
            a._handoff(), a.runtime, a.phase17,
        )
        return {"executed_receipt": executed, "request": request, "bound": bound,
                "inventory": a.runtime, "handoff": a._handoff(), "phase17": a.phase17}

    def _caption_plan_kwargs(self):
        return {"deliverable_profile_sha256": "e" * 64, "format": "srt",
                "style": self.plan["style"], "safe_area": self.plan["safe_area"],
                "line_break_policy": self.plan["line_break_policy"]}

    def _legal_blueprint(self, layers, profile="clip_factory"):
        blueprint = copy.deepcopy(self.a.blueprint)
        blueprint["blueprint_id"] = f"phase16-{profile}-layers"
        blueprint["production_profile"] = profile
        blueprint["delivery_promise"] = route("create", profile)["default_delivery_promise"]
        blueprint["support_layers"] = copy.deepcopy(layers)
        return validate_blueprint(blueprint)

    def _approval(self, subject_kind, subject_sha256, *, approved=True, revision=1):
        stage = route(self.ctx["phase17"]["blueprint"]["mode"], self.ctx["phase17"]["blueprint"]["production_profile"])["approval_gates"][-1]
        payload = {"blueprint_sha256": self.manifest["phase18a_binding"]["blueprint_sha256"], "subject_kind": subject_kind, "subject_sha256": subject_sha256, "stage": stage, "approved": approved}
        row = {"id": "phase18b1-approval", "revision": revision, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": payload, "prev_hash": "0" * 64}
        row["entry_hash"] = canonical_sha256(row)
        return build_audio_approval_bundle(self.ctx, subject_kind=subject_kind, subject_sha256=subject_sha256, decision_log=[row])

    def tearDown(self):
        self.a.tearDown()

    def _cap(self, timeline_item_id="audio-item", media_pool_item_id="audio-media", track_index=1):
        raw = {"capabilities": {"supported": {"item_state": ["timeline item audio property readback"]}}, "track": {}, "item": {"summary": {"timeline_item_id": timeline_item_id, "media_pool_item_id": media_pool_item_id, "track_type": "audio", "track_index": track_index}}, "voice_isolation": None, "audio_mapping": {}, "transcription": {}, "fairlight_presets": None, "project_methods": [], "mix_recommendations": {}}
        raw_json = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return [{"action": "timeline.audio_mix_capability_report", "response_sha256": canonical_sha256(raw), "timeline_item_id": timeline_item_id, "media_pool_item_id": media_pool_item_id, "raw_report_json": raw_json}]

    def _generate_request(self, mode="generate"):
        approval = self._approval("caption_plan", self.plan["caption_plan_sha256"]) if mode == "generate" else None
        return build_audio_caption_execution_request(
            self.ctx, self.manifest, caption_plan=self.plan, mode=mode,
            approval_bundle=approval, generate_subtitles=True,
        )

    def _generate_approval(self):
        return self._approval("caption_plan", self.plan["caption_plan_sha256"])

    def _generate_responses(self, request=None, *, wrong_current=False, success=True, verified=True, delta=True, ignored=None, transcript=True):
        request = request or self._generate_request()
        duplicate = self.manifest["phase18a_binding"]["duplicate_timeline"]
        current_id = "original-id" if wrong_current else duplicate["id"]
        responses = []
        for step in request["steps"]:
            action = step["action"]
            if action == "set_current": responses.append({"success": True})
            elif action == "get_current": responses.append({"name": duplicate["name"], "id": current_id, "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif action == "subtitle_generation_probe": responses.append({"success": success, "verified": verified, "subtitle_tracks_before": 0, "subtitle_tracks_after": 1 if delta else 0, "settings": {}, "ignored_settings": [] if ignored is None else ignored})
            elif action == "get_track_count": responses.append({"count": 1 if delta else 0})
            elif action == "get_transcript": responses.append({"text": "Hello world Second cue", "cue_count": 2, "has_subtitles": True, "cues": [{"text": "Hello world", "start": 0, "end": 100}, {"text": "Second cue", "start": 120, "end": 220}]} if transcript else {"text": "", "cue_count": 0, "has_subtitles": False, "cues": []})
        return responses

    def _audio_request_responses(self, dry_run=False):
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        finishing = build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=self._cap())
        approval = self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"]) if not dry_run else None
        request = build_audio_caption_execution_request(self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval, mode="dry_run" if dry_run else "apply")
        d = self.manifest["phase18a_binding"]["duplicate_timeline"]; responses=[]
        for step in request["steps"]:
            a=step["action"]
            if a == "set_current": responses.append({"success": True})
            elif a == "get_current": responses.append({"name": d["name"], "id": d["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif a == "get_unique_id": responses.append({"id": "audio-item"})
            elif a == "get_media_pool_item": responses.append({"name": None, "id": "audio-media"})
            elif a == "safe_set_audio_properties": responses.append({"success": True, "would_set": {"Volume": -3}, "original": {"Volume": 0}} if dry_run else {"success": True, "results": {"Volume": {"requested": -3, "original": 0, "write": True, "readback": -3}}})
        return request, finishing, responses

    def test_executed_phase18a_to_reviewed_transcript_caption_roundtrip(self):
        self.assertEqual(self.manifest["phase18a_binding"]["phase18a_executed_receipt_sha256"], self.ctx["executed_receipt"]["resolve_execution_receipt_sha256"])
        validate_audio_evidence_manifest(self.manifest, self.ctx)
        self.assertEqual(build_caption_plan(self.ctx, self.manifest, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area=self.plan["safe_area"], line_break_policy=self.plan["line_break_policy"]), self.plan)

    def test_image_only_audio_spoof_rejected(self):
        with self.assertRaises(BlueprintError):
            build_audio_evidence_manifest(self.ctx, timeline_fps={"numerator": 24, "denominator": 1}, timeline_start_frame=0, timeline_end_frame=100, origin="audio_not_reviewed", evidence_sha256="a" * 64, cues=[])

    def test_audio_origin_cannot_be_inferred_from_phase17(self):
        forged = copy.deepcopy(self.manifest); forged["audio_origin"] = "image_only"; forged["audio_evidence_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "audio_evidence_manifest_sha256"})
        with self.assertRaises(Exception): validate_audio_evidence_manifest(forged, self.ctx)

    def test_resigned_audio_review_metadata_is_rejected(self):
        forged = copy.deepcopy(self.manifest); forged["review"]["heard_audio"] = True
        forged["audio_evidence_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "audio_evidence_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_evidence_manifest(forged, self.ctx)

    def test_cue_text_hash_tamper_rejected(self):
        bad = copy.deepcopy(self.manifest); bad["cues"][0]["text"] = "Changed"
        bad["audio_evidence_manifest_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "audio_evidence_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_evidence_manifest(bad, self.ctx)

    def test_cue_range_overlap_rejected(self):
        with self.assertRaises(BlueprintError):
            build_audio_evidence_manifest(self.ctx, timeline_fps={"numerator": 30000, "denominator": 1001}, timeline_start_frame=0, timeline_end_frame=300, origin="local_transcript_review", evidence_sha256="a" * 64, cues=[{"cue_id": "x", "start_frame": 0, "end_frame": 100, "text": "x", "cue_text_sha256": hashlib.sha256(b"x").hexdigest(), "evidence_sha256": "b" * 64}, {"cue_id": "y", "start_frame": 99, "end_frame": 110, "text": "y", "cue_text_sha256": hashlib.sha256(b"y").hexdigest(), "evidence_sha256": "c" * 64}])

    def test_cue_out_of_bounds_rejected(self):
        bad = copy.deepcopy(self.manifest); bad["cues"][1]["end_frame"] = 301; bad["audio_evidence_manifest_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "audio_evidence_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_evidence_manifest(bad, self.ctx)

    def test_cue_order_tamper_rejected(self):
        bad = copy.deepcopy(self.manifest); bad["cues"][1]["order"] = 1; bad["audio_evidence_manifest_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "audio_evidence_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_evidence_manifest(bad, self.ctx)

    def test_mixed_fps_30000_1001_preserved(self):
        self.assertEqual(self.manifest["timeline"]["fps"], {"numerator": 30000, "denominator": 1001})
        with self.assertRaises(BlueprintError):
            build_audio_evidence_manifest(self.ctx, timeline_fps={"numerator": 0, "denominator": 1}, timeline_start_frame=0, timeline_end_frame=10, origin="local_transcript_review", evidence_sha256="a" * 64, cues=[])

    def test_talking_head_requires_transcript(self):
        empty_raw = {"text": "", "cues": []}; empty_review = {"artifact_version": "phase18b1.audio_review.v1", "kind": "local_transcript_review", "raw_text": "", "raw_cues": [], "raw_sha256": canonical_sha256(empty_raw)}
        empty = build_audio_evidence_manifest(self.ctx, timeline_fps={"numerator": 24, "denominator": 1}, timeline_start_frame=0, timeline_end_frame=100, origin="local_transcript_review", evidence_sha256=empty_review["raw_sha256"], cues=[], review_evidence=empty_review)
        with self.assertRaises(BlueprintError): build_caption_plan(self.ctx, empty, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area=self.plan["safe_area"], line_break_policy=self.plan["line_break_policy"])

    def test_story_without_caption_support_rejected(self):
        with self.assertRaises(BlueprintError): build_caption_plan(self.ctx, self.manifest, profile="story_montage", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area=self.plan["safe_area"], line_break_policy=self.plan["line_break_policy"])

    def test_story_montage_captions_require_explicit_caption_layer(self):
        for kinds in (["captions"], ["subtitles"], ["captions", "subtitles"]):
            with self.subTest(kinds=kinds):
                layers = [{"id": f"layer-{index}", "kind": kind, "purpose": "Phase18B1 caption regression"} for index, kind in enumerate(kinds, 1)]
                ctx = self._layered_context(layers)
                plan = build_caption_plan(ctx, self._audio_evidence(ctx), profile="story_montage", **self._caption_plan_kwargs())
                self.assertEqual(plan["profile"], "story_montage")
                validate_caption_plan(plan, ctx, self._audio_evidence(ctx))

    def test_story_montage_non_caption_layers_fail_closed(self):
        for layers in ([], [{"id": "layer-1", "kind": "graphics", "purpose": "gfx"}], [{"id": "layer-1", "kind": "music", "purpose": "score"}]):
            with self.subTest(layers=layers):
                ctx = self._layered_context(layers)
                with self.assertRaises(BlueprintError):
                    build_caption_plan(ctx, self._audio_evidence(ctx), profile="story_montage", **self._caption_plan_kwargs())

    def test_clip_factory_fails_closed(self):
        with self.assertRaises(BlueprintError): build_caption_plan(self.ctx, self.manifest, profile="clip_factory", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area=self.plan["safe_area"], line_break_policy=self.plan["line_break_policy"])

    def test_clip_factory_caption_policy_requires_explicit_layer(self):
        for kinds in (["captions"], ["subtitles"]):
            with self.subTest(kinds=kinds):
                layers = [{"id": "layer-1", "kind": kind, "purpose": "Phase18B1 clip caption regression"} for kind in kinds]
                self.assertTrue(_profile_supports_captions("clip_factory", {"blueprint": self._legal_blueprint(layers)}))

    def test_clip_factory_caption_policy_fails_closed_without_layer(self):
        for layers in ([], [{"id": "layer-1", "kind": "graphics", "purpose": "gfx"}]):
            with self.subTest(layers=layers):
                self.assertFalse(_profile_supports_captions("clip_factory", {"blueprint": self._legal_blueprint(layers)}))

    def test_caption_layer_policy_rejects_malformed_layers(self):
        caption_layer = {"id": "layer-1", "kind": "captions", "purpose": "captions"}
        for profile in ("story_montage", "clip_factory"):
            self.assertTrue(_profile_supports_captions(profile, {"blueprint": {"support_layers": [copy.deepcopy(caption_layer)]}}))
            self.assertTrue(_profile_supports_captions(profile, {"blueprint": {"support_layers": [{"id": "layer-1", "kind": "subtitles", "purpose": "subs"}]}}))
            self.assertFalse(_profile_supports_captions(profile, {"blueprint": {"support_layers": []}}))
            self.assertFalse(_profile_supports_captions(profile, {"blueprint": {"support_layers": None}}))
            self.assertFalse(_profile_supports_captions(profile, {"blueprint": {}}))
            for bad in (
                ["captions"],
                [{"id": "layer-1", "kind": "graphics", "purpose": "gfx"}],
                [{"id": "layer-1", "kind": "stats_card", "purpose": "stats"}],
                [{"kind": "captions", "purpose": "missing id"}],
                [{"id": "layer-1", "purpose": "missing kind"}],
                [{"id": "", "kind": "captions", "purpose": "empty id"}],
                [{"id": "layer-1", "kind": "captions", "purpose": ""}],
                [{"id": "layer-1", "kind": "captions"}],
                [{"id": "layer-1", "kind": "captions", "purpose": "extra", "extra": "x"}],
            ):
                with self.subTest(profile=profile, bad=bad):
                    self.assertFalse(_profile_supports_captions(profile, {"blueprint": {"support_layers": copy.deepcopy(bad)}}))
        self.assertTrue(_profile_supports_captions("talking_head", {"blueprint": {"support_layers": []}}))
        self.assertFalse(_profile_supports_captions("podcast_repurpose", {"blueprint": {"support_layers": [copy.deepcopy(caption_layer)]}}))

    def test_caption_text_requires_explicit_edit_proof(self):
        with self.assertRaises(BlueprintError): build_caption_plan(self.ctx, self.manifest, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area=self.plan["safe_area"], line_break_policy=self.plan["line_break_policy"], text_decisions=[{"cue_id": "c1", "mode": "approved_edit", "proof_sha256": "f" * 64}])
        with self.assertRaises(BlueprintError): build_caption_plan(self.ctx, self.manifest, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area=self.plan["safe_area"], line_break_policy=self.plan["line_break_policy"], text_decisions=[{"cue_id": "c1", "mode": "approved_edit", "proof_sha256": "f" * 64}, {"cue_id": "c2", "mode": "approved_edit", "proof_sha256": "f" * 64}])

    def test_safe_area_and_line_break_are_closed(self):
        with self.assertRaises(BlueprintError): build_caption_plan(self.ctx, self.manifest, profile="talking_head", deliverable_profile_sha256="e" * 64, format="srt", style=self.plan["style"], safe_area={"left": .1}, line_break_policy=self.plan["line_break_policy"])

    def test_generation_request_uses_real_actions_only(self):
        request = self._generate_request(); validate_audio_caption_execution_request(request, self.ctx, self.manifest, self.plan, approval_bundle=self._generate_approval())
        self.assertNotIn(("timeline_item", "post_append_picture_repair_and_qc"), {(s["tool"], s["action"]) for s in request["steps"]})

    def test_generation_request_explicitly_selects_duplicate(self):
        request = self._generate_request()
        self.assertEqual(request["steps"][0]["params"], {"index": self.manifest["phase18a_binding"]["duplicate_timeline"]["index"]})

    def test_generation_uses_real_vendor_default_caption_settings(self):
        project_root = Path(__file__).resolve().parents[1]
        probe = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, 'vendor/davinci-resolve-mcp/src'); import server; print(server._normalize_auto_caption_settings({'language':'en','line_break':'preserve'}, None)); print(server._normalize_auto_caption_settings({}, None))"],
            cwd=project_root, check=True, capture_output=True, text=True,
        )
        self.assertIn("({}, ['language', 'line_break'])", probe.stdout)
        self.assertIn("({}, [])", probe.stdout)
        request = self._generate_request()
        subtitle_step = next(step for step in request["steps"] if step["action"] == "subtitle_generation_probe")
        self.assertEqual(subtitle_step["params"]["settings"], {})

    def test_fake_mcp_action_rejected(self):
        request = self._generate_request(); request["steps"][0]["action"] = "fake_action"; request["audio_caption_execution_request_sha256"] = canonical_sha256({k: v for k, v in request.items() if k != "audio_caption_execution_request_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_request(request, self.ctx, self.manifest, self.plan)

    def test_wrong_current_timeline_rejected(self):
        request = self._generate_request(); responses = self._generate_responses(request, wrong_current=True)
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_generation_failure_rejected(self):
        request = self._generate_request(); responses = self._generate_responses(request, success=False)
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_generation_unverified_rejected(self):
        request = self._generate_request(); responses = self._generate_responses(request, verified=False)
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_generation_wrong_track_delta_rejected(self):
        request = self._generate_request(); responses = self._generate_responses(request, delta=False)
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_generation_ignored_setting_requires_approval(self):
        request = self._generate_request(); responses = self._generate_responses(request, ignored=["bogus"])
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_generation_success_is_pending_without_transcript_review(self):
        request = self._generate_request(); receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review")
        self.assertEqual(receipt["status"], "generated_pending_review")

    def test_failed_receipt_requires_real_vendor_error(self):
        request = self._generate_request(); responses = self._generate_responses(request)
        error = {"error": {"message": "CreateSubtitlesFromAudio unavailable", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        responses = responses[:2] + [error]
        receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="failed", failure_reason="vendor failure")
        self.assertEqual(receipt["status"], "failed")

    def test_failed_receipt_all_success_rejected(self):
        request = self._generate_request(); responses = self._generate_responses(request)
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="failed", failure_reason="forged")

    def test_failed_receipt_rejects_repeated_terminal_error(self):
        request = self._generate_request(); error = {"error": {"message": "unavailable", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request)[:2] + [error, error], status="failed", failure_reason="vendor failure")

    def test_failed_receipt_rejects_error_then_unexecuted_success(self):
        request = self._generate_request(); error = {"error": {"message": "unavailable", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request)[:2] + [error, {"count": 1}], status="failed", failure_reason="vendor failure")

    def test_failed_receipt_rejects_empty_prefix_and_wrong_location(self):
        request = self._generate_request(); error = {"error": {"message": "unavailable", "code": "UNSUPPORTED", "category": "unsupported", "retryable": False}}
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=[], status="failed", failure_reason="vendor failure")
        receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request)[:2] + [error], status="failed", failure_reason="vendor failure")
        receipt["failed_step_sequence"] = 99; receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(receipt, request, self.ctx, self.manifest, self.plan, approval_bundle=self._generate_approval())

    def test_nonfailed_receipt_rejects_failure_reason(self):
        request = self._generate_request(); receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review")
        receipt["failure_reason"] = "forged"; receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(receipt, request, self.ctx, self.manifest, self.plan, approval_bundle=self._generate_approval())

    def test_direct_receipt_validator_rejects_resigned_failed_success_chain(self):
        request = self._generate_request()
        receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review")
        forged = copy.deepcopy(receipt)
        forged["status"] = "failed"
        forged["failure_reason"] = "forged"
        forged["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(forged, request, self.ctx, self.manifest, self.plan, approval_bundle=self._generate_approval())

    def test_sidecar_receipt_binds_caption_plan_and_manifest(self):
        root = Path(self.a.temp.name) / "bound"; root.mkdir()
        sidecar = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)
        request = self._generate_request(); receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review", sidecar_receipt=sidecar)
        self.assertTrue(receipt["sidecar_present"])

    def test_sidecar_receipt_audio_only_and_forged_binding_rejected(self):
        root = Path(self.a.temp.name) / "bound2"; root.mkdir()
        sidecar = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)
        request, finishing, responses = self._audio_request_responses()
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"]), responses=responses, status="applied_verified", sidecar_receipt=sidecar)
        forged = copy.deepcopy(sidecar); forged["audio_evidence_manifest_sha256"] = "a" * 64; forged["sidecar_receipt_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "sidecar_receipt_sha256"})
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(self._generate_request(), self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(), status="generated_pending_review", sidecar_receipt=forged)

    def test_sidecar_receipt_missing_file_rejected(self):
        root = Path(self.a.temp.name) / "bound-missing"; root.mkdir()
        sidecar = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)
        sidecar["path"] = str(root / "deleted.srt")
        sidecar["sidecar_receipt_sha256"] = canonical_sha256({k: v for k, v in sidecar.items() if k != "sidecar_receipt_sha256"})
        request = self._generate_request()
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review", sidecar_receipt=sidecar)

    def test_apply_requires_real_approval_bundle(self):
        request, finishing, responses = self._audio_request_responses()
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, responses=responses, status="applied_verified")

    def test_apply_rejects_resigned_approval_for_wrong_subject(self):
        request, finishing, responses = self._audio_request_responses()
        forged = self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
        forged["subject_sha256"] = "a" * 64; forged["approval_bundle_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "approval_bundle_sha256"})
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=forged, responses=responses, status="applied_verified")

    def test_direct_receipt_validator_rejects_resigned_unbound_sidecar(self):
        root = Path(self.a.temp.name) / "bound3"; root.mkdir()
        sidecar = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)
        request = self._generate_request()
        receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review", sidecar_receipt=sidecar)
        forged = copy.deepcopy(receipt)
        forged["sidecar_receipt"]["audio_evidence_manifest_sha256"] = "a" * 64
        forged["sidecar_receipt"]["sidecar_receipt_sha256"] = canonical_sha256({k: v for k, v in forged["sidecar_receipt"].items() if k != "sidecar_receipt_sha256"})
        forged["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(forged, request, self.ctx, self.manifest, self.plan, approval_bundle=self._generate_approval())

    def test_applied_status_cannot_be_caller_minted(self):
        request = self._generate_request(); responses = self._generate_responses(request)
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, approval_bundle=self._generate_approval(), responses=responses, status="applied_verified", transcript_reviewed=False)

    def test_missing_transcript_shape_rejected(self):
        request = self._generate_request(); responses = self._generate_responses(request); responses[-1] = {"text": "x", "cue_count": 1, "has_subtitles": True, "cues": []}
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_transcript_content_must_match_reviewed_evidence(self):
        request = self._generate_request(); responses = self._generate_responses(request)
        responses[-1]["cues"][0]["text"] = "forged"
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=responses, status="generated_pending_review")

    def test_wrong_response_count_rejected(self):
        request = self._generate_request()
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=[], status="generated_pending_review")

    def test_receipt_outer_resign_does_not_change_request_binding(self):
        request = self._generate_request(); receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, caption_plan=self.plan, approval_bundle=self._generate_approval(), responses=self._generate_responses(request), status="generated_pending_review")
        receipt["audio_caption_execution_request_sha256"] = "0" * 64; receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(receipt, request, self.ctx, self.manifest)

    def test_audio_finishing_direct_properties_are_ready_for_approval(self):
        cap = self._cap()
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        plan = build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap, loudness_target=None)
        self.assertEqual(plan["status"], "ready_for_approval")

    def test_loudness_target_requires_content_addressed_measurement_artifact(self):
        cap = self._cap(); target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        loudness = {"value": -14.0, "unit": "LUFS"}; measurement = build_audio_measurement_artifact(self.ctx, self.manifest, raw_report={"timeline_item_id": self.manifest["phase18a_binding"]["duplicate_timeline"]["id"], "loudness": loudness, "peak": None})
        plan = build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap, measurement=measurement, loudness_target=loudness)
        self.assertEqual(plan["status"], "ready_for_approval")
        forged = copy.deepcopy(measurement); forged["raw_report_sha256"] = "a" * 64; forged["measurement_sha256"] = canonical_sha256(forged)
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap, measurement=forged, loudness_target=loudness)
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap, measurement={"status": "measured", "measured_sha256": "a" * 64}, loudness_target=loudness)

    def test_audio_finishing_target_requires_safe_locator(self):
        cap = self._cap()
        bad = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media", "extra": "attack"}
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[bad], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap)

    def test_audio_finishing_capability_must_bind_target(self):
        cap = self._cap("other", "other-media")
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap)

    def test_audio_finishing_capability_boolean_track_index_rejected(self):
        cap = self._cap()
        raw = json.loads(cap[0]["raw_report_json"]); raw["item"]["summary"]["track_index"] = True
        cap[0]["raw_report_json"] = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")); cap[0]["response_sha256"] = canonical_sha256(raw)
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap)

    def test_duplicate_operation_ids_rejected(self):
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        ops = [{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}, {"timeline_item_id": "audio-item", "properties": {"Pan": 0}}]
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=ops, capability_readback=self._cap())

    def test_audio_finishing_same_timeline_wrong_media_rejected(self):
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "different-media"}
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=self._cap())

    def test_normalized_capability_without_raw_evidence_rejected(self):
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        forged = [{"action": "timeline.audio_mix_capability_report", "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media", "report": {"item_audio_property_readback": True}, "response_sha256": "a" * 64}]
        with self.assertRaises(BlueprintError): build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=forged)

    def test_audio_review_arbitrary_sha_and_cue_sha_rejected(self):
        bad = copy.deepcopy(self.manifest); bad["review"]["evidence_sha256"] = "a" * 64; bad["cues"][0]["evidence_sha256"] = "b" * 64
        bad["audio_evidence_manifest_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "audio_evidence_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_evidence_manifest(bad, self.ctx)

    def _live_applied_receipt(self, request, responses):
        receipt = {"artifact_version": "phase18b1.v1", "phase18a_binding": self.manifest["phase18a_binding"], "audio_caption_execution_request_sha256": request["audio_caption_execution_request_sha256"], "audio_evidence_manifest_sha256": self.manifest["audio_evidence_manifest_sha256"], "evidence_origin": "davinci_resolve_pro_live", "status": "applied_verified", "responses": copy.deepcopy(responses), "transcript_reviewed": False, "sidecar_present": False, "sidecar_receipt": None, "failure_reason": None, "failed_step_sequence": None, "failed_action": None}
        receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "audio_caption_execution_receipt_sha256"})
        return receipt

    def test_audio_apply_positive_requires_item_mapping_and_persistent_readback(self):
        cap = self._cap()
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        finishing = build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap)
        approval = self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
        request = build_audio_caption_execution_request(self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval, mode="apply")
        responses = []
        for step in request["steps"]:
            if step["action"] == "set_current": responses.append({"success": True})
            elif step["action"] == "get_current": responses.append({"name": self.manifest["phase18a_binding"]["duplicate_timeline"]["name"], "id": self.manifest["phase18a_binding"]["duplicate_timeline"]["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif step["action"] == "get_unique_id": responses.append({"id": "audio-item"})
            elif step["action"] == "get_media_pool_item": responses.append({"name": None, "id": "audio-media"})
            elif step["action"] == "audio_mix_capability_report": responses.append({"success": True})
            elif step["action"] == "safe_set_audio_properties": responses.append({"success": True, "results": {"Volume": {"requested": -3, "original": 0, "write": True, "readback": -3}}})
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval, responses=responses, status="applied_verified")
        receipt = self._live_applied_receipt(request, responses)
        validated = validate_audio_caption_execution_receipt(receipt, request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval)
        self.assertEqual(validated["status"], "applied_verified")
        self.assertFalse(validated["sidecar_present"])
        tampered = self._live_applied_receipt(request, responses)
        for step, response in zip(request["steps"], tampered["responses"]):
            if step["action"] == "get_unique_id": response["id"] = "wrong"
        tampered["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(tampered, request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval)
        tampered = self._live_applied_receipt(request, responses)
        for step, response in zip(request["steps"], tampered["responses"]):
            if step["action"] == "safe_set_audio_properties": response["results"]["Volume"]["readback"] = -4
        tampered["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "audio_caption_execution_receipt_sha256"})
        with self.assertRaises(BlueprintError): validate_audio_caption_execution_receipt(tampered, request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval)

    def test_audio_apply_empty_results_rejected(self):
        request, finishing, responses = self._audio_request_responses(); responses[-1] = {"success": True, "results": {}}
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"]), responses=responses, status="applied_verified")

    def test_audio_apply_wrong_requested_value_rejected(self):
        request, finishing, responses = self._audio_request_responses(); responses[-1]["results"]["Volume"]["requested"] = -4
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"]), responses=responses, status="applied_verified")

    def test_audio_apply_missing_result_key_rejected(self):
        request, finishing, responses = self._audio_request_responses(); responses[-1]["results"] = {}
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"]), responses=responses, status="applied_verified")

    def test_audio_dry_run_real_shape_positive(self):
        request, finishing, responses = self._audio_request_responses(dry_run=True)
        receipt = build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, responses=responses, status="dry_run_verified")
        self.assertEqual(receipt["status"], "dry_run_verified")

    def test_audio_apply_wrong_unique_id_rejected(self):
        cap = self._cap()
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        finishing = build_audio_finishing_plan(self.ctx, self.manifest, profile="talking_head", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=cap)
        approval = self._approval("audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
        request = build_audio_caption_execution_request(self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval, mode="apply")
        responses = [{"success": True}, {"name": self.manifest["phase18a_binding"]["duplicate_timeline"]["name"], "id": self.manifest["phase18a_binding"]["duplicate_timeline"]["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"}, {"id": "wrong"}, {"name": None, "id": "audio-media"}, {"success": True}, {"success": True, "results": {"Volume": {"requested": -3, "original": 0, "write": True, "readback": -3}}}]
        with self.assertRaises(BlueprintError): build_audio_caption_execution_receipt(request, self.ctx, self.manifest, finishing_plan=finishing, approval_bundle=approval, responses=responses, status="applied_verified")

    def test_safe_set_audio_properties_restore_true_rejected(self):
        request = self._generate_request(); request["steps"][-1]["params"]["restore"] = True; request["audio_caption_execution_request_sha256"] = canonical_sha256({k: v for k, v in request.items() if k != "audio_caption_execution_request_sha256"})
        with self.assertRaises(Exception): validate_audio_caption_execution_request(request, self.ctx, self.manifest, self.plan)

    def test_sidecar_srt_positive(self):
        root = Path(self.a.temp.name) / "sidecars"; root.mkdir()
        out = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)
        self.assertEqual(out["cue_count"], 2); self.assertTrue(Path(out["path"]).read_text().startswith("1\n00:00:00,000"))

    def test_sidecar_vtt_escapes_text(self):
        plan = copy.deepcopy(self.plan); plan["format"] = "vtt"; plan["caption_plan_sha256"] = canonical_sha256({k: v for k, v in plan.items() if k != "caption_plan_sha256"})
        root = Path(self.a.temp.name) / "vtt"; root.mkdir(); out = write_caption_sidecar(plan, str(root), "captions.vtt", context=self.ctx, manifest=self.manifest)
        self.assertTrue(Path(out["path"]).read_text().startswith("WEBVTT"))

    def test_sidecar_traversal_rejected(self):
        root = Path(self.a.temp.name) / "sidecars"; root.mkdir()
        with self.assertRaises(BlueprintError): write_caption_sidecar(self.plan, str(root), "../escape.srt", context=self.ctx, manifest=self.manifest)

    def test_sidecar_symlink_rejected(self):
        root = Path(self.a.temp.name) / "sidecars"; root.mkdir(); outside = Path(self.a.temp.name) / "outside"; outside.write_text("x"); (root / "captions.srt").symlink_to(outside)
        with self.assertRaises(BlueprintError): write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)

    def test_sidecar_mismatching_overwrite_rejected(self):
        root = Path(self.a.temp.name) / "sidecars"; root.mkdir(); (root / "captions.srt").write_text("tampered")
        with self.assertRaises(BlueprintError): write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)

    def test_sidecar_deterministic_rebuild(self):
        root = Path(self.a.temp.name) / "sidecars"; root.mkdir(); first = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest); second = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest, expected_sha256=first["sha256"])
        self.assertEqual(first, second)

    def test_sidecar_is_not_resolve_insertion_evidence(self):
        root = Path(self.a.temp.name) / "sidecars"; root.mkdir(); out = write_caption_sidecar(self.plan, str(root), "captions.srt", context=self.ctx, manifest=self.manifest)
        self.assertEqual(out["resolve_insertion"], "not_supported_by_public_api")

    def test_external_cloud_tts_music_are_disabled(self):
        request = build_audio_caption_execution_request(self.ctx, self.manifest, caption_plan=self.plan, mode="dry_run")
        self.assertEqual(request["external_actions"], {"cloud": False, "tts": False, "music_generation": False})


if __name__ == "__main__":
    unittest.main()
