import copy
import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts.editing_blueprint import BlueprintError, canonical_sha256, route
from scripts.intent_compilers import discover_directions
from scripts.phase17_contracts import build_reference_frame_review, build_reference_mechanical_analysis, build_reference_quality_artifact
from scripts.candidate_review import build_candidate_frame_manifest, build_candidate_review_result, build_candidate_review_target
from scripts.phase17_contracts import build_quality_artifact
from scripts.production_run import attach_transcript_artifact
from scripts.production_run import attach_phase18a_artifacts, attach_phase18b1_artifacts, attach_phase18b2_artifacts, attach_phase18b2_delivery_artifacts, build_phase18a_live_handoff, import_phase18a_live_execution_result, prepare_phase18a_dry_run
from scripts.audio_caption_execution import build_audio_approval_bundle, build_audio_caption_execution_receipt, build_audio_caption_execution_request, build_audio_evidence_manifest, build_audio_finishing_plan, build_caption_plan, validate_audio_caption_execution_receipt
from scripts.resolve_execution import build_bound_resolve_edit_plan, build_dry_run_execution_receipt, build_executed_execution_receipt, build_resolve_execution_request
from scripts.style_hdr_qc_delivery import build_delivery_execution_receipt, build_delivery_execution_request, build_delivery_profile, build_grade_execution_receipt, build_grade_execution_request, build_hdr_grade_plan, build_style_card, build_visual_qc_receipt, validate_grade_execution_receipt
from tests.test_phase18a import Phase18ATests
from PIL import Image
from scripts.production_run import (
    attach_phase17_review,
    attach_stage_artifacts,
    create_production_run,
    candidate_review_plan,
    next_action,
    record_approval,
    resume_production_run,
    save_production_run,
    save_checkpoint,
    validate_production_run_manifest,
)
from scripts import production_run as production_run_module
from tests.test_phase16 import FIXTURE, NORMALIZED_BRIEF_FIXTURE, inventory_in_temp


class Phase19RunTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.db, self.inventory = inventory_in_temp()

    def tearDown(self):
        self.temp.cleanup()

    def _brief(self, profile, suffix="brief"):
        brief = copy.deepcopy(NORMALIZED_BRIEF_FIXTURE)
        brief["blueprint_id"] = f"p19-{profile}-{suffix}"
        brief["production_profile"] = profile
        brief["structure"] = copy.deepcopy(FIXTURE["structure"])
        brief["slots"] = copy.deepcopy(FIXTURE["slots"])
        return brief

    def _create(self, mode="create", profile="story_montage", run_id="run-p19", execution_context="test_only"):
        if mode == "create":
            entry = {"brief": self._brief(profile)}
        elif mode == "hybrid":
            entry = self._hybrid_entry(profile)
        elif mode == "remake":
            entry = self._strict_remake_entry()
        else:
            directions = discover_directions(self.inventory, profile=profile)
            self.assertTrue(directions)
            entry = {"direction": directions[0], "structure": copy.deepcopy(FIXTURE["structure"]), "slots": copy.deepcopy(FIXTURE["slots"])}
            # The discover compiler requires a direction requirement projected into a slot.
            entry["slots"][0]["semantic_requirements"] = [copy.deepcopy(directions[0]["requirements"][0])]
        return create_production_run(self.temp.name, run_id=run_id, mode=mode, production_profile=profile, entry_artifact=entry, inventory=self.inventory, execution_context=execution_context)

    def _strict_remake_entry(self, tag="reference"):
        root = Path(self.temp.name)
        source = root / f"{tag}.mov"; source.write_bytes(f"phase19-{tag}".encode())
        frame = root / f"{tag}.jpg"; frame.write_bytes(f"phase19-{tag}-frame".encode())
        mechanical = build_reference_mechanical_analysis(source, detected_shots=[{"id": "shot-1", "in_seconds": 0, "out_seconds": 1, "frames": [{"time_seconds": .5, "absolute_path": str(frame)}]}], ffprobe_receipt={"tool": "synthetic", "version": "phase19-test"})
        interpretation = {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "a person crosses a bright opening"}], "subject": "person", "action": "walks", "timing": "opening", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "stable", "editorial_use": "opening"}
        reviewed = [dict(interpretation, shot_id="shot-1")]
        quality_path = root / f"{tag}-quality.json"; quality_path.write_text(json.dumps({"status": "verified", "passed": True, "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"], "frame_count": 1, "shot_count": 1, "reviewed_shots_sha256": canonical_sha256(reviewed)}), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=reviewed, sidecar_path=str(quality_path))
        review = build_reference_frame_review(mechanical, interpretations=[interpretation], quality_artifact=quality, reviewer="phase19-test")
        return {"mechanical_analysis": mechanical, "frame_review": review, "structure": copy.deepcopy(FIXTURE["structure"]), "slots": copy.deepcopy(FIXTURE["slots"])}

    def _hybrid_entry(self, profile="story_montage", tag="reference", brief_suffix="hybrid"):
        brief = self._brief(profile, suffix=brief_suffix)
        brief["slots"][0]["semantic_requirements"] = [
            {"id": "r1", "field": "environment.context", "accepted_values": ["outdoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"},
            {"id": "r2", "field": "subject.category", "accepted_values": ["person"], "required": False, "match": "token", "eligibility_layer": "search_only"},
        ]
        remake = self._strict_remake_entry(tag)
        return {"brief": brief, "mechanical_analysis": remake["mechanical_analysis"], "frame_review": remake["frame_review"]}

    def _alternative_entry(self, mode):
        """A second fully valid entry for the same inventory/route that must
        recompile to a different blueprint than the original entry."""
        if mode == "create":
            return {"brief": self._brief("story_montage", suffix="swapped")}
        if mode == "discover":
            directions = discover_directions(self.inventory)
            self.assertGreaterEqual(len(directions), 2)
            slots = copy.deepcopy(FIXTURE["slots"])
            slots[0]["semantic_requirements"] = [copy.deepcopy(directions[1]["requirements"][0])]
            return {"direction": directions[1], "structure": copy.deepcopy(FIXTURE["structure"]), "slots": slots}
        if mode == "remake":
            return self._strict_remake_entry(tag="other")
        if mode == "hybrid":
            return self._hybrid_entry("story_montage", tag="other", brief_suffix="swapped")
        raise AssertionError(f"unknown mode {mode}")

    def _phase17_bundle(self, manifest):
        blueprint = json.loads(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"])
        candidates = json.loads(next(row for row in manifest["stages"]["candidate_set"]["artifacts"] if row["artifact_kind"] == "candidate_set")["artifact_json"])
        entry_row = json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])
        reference_kwargs = {"reference_mechanical_analysis": entry_row["mechanical_analysis"], "reference_frame_review": entry_row["frame_review"]} if manifest["mode"] in {"remake", "hybrid"} else {}
        target_artifact = build_candidate_review_target(blueprint, candidates, self.inventory, **reference_kwargs)
        target = target_artifact["targets"][0]
        frame1 = Path(self.temp.name) / f"{manifest['run_id']}-frame1.jpg"; frame1.write_bytes(b"phase19-frame-1")
        frame2 = Path(self.temp.name) / f"{manifest['run_id']}-frame2.jpg"; frame2.write_bytes(b"phase19-frame-2")
        frame_manifest = build_candidate_frame_manifest(target, frame_paths=[str(frame1), str(frame2)], frame_times=[target["source_start_seconds"], target["source_start_seconds"] + .25], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase19-duplicate", "timeline_item_id": "phase19-item", "picture_repair_marker_id": "phase19-repair", "picture_repair_receipt_sha256": "d" * 64})
        analysis = {"audio_status": "audio_not_reviewed", "slot_reasoning": "frames ground the selected source", "transition_notes": "cut after visible motion", "frames": [{"index": 1, "read": True, "observation": "person in a wide opening"}, {"index": 2, "read": True, "observation": "person continues walking"}], "shots": [{"shot_id": "shot-1", "frame_indices": [1, 2], "subject": "person", "action": "walking", "timing": "opening", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "stable", "editorial_use": "opening"}]}
        quality_path = Path(self.temp.name) / f"{manifest['run_id']}-quality.json"; quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": frame_manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(analysis), "frame_count": 2}), encoding="utf-8")
        quality = build_quality_artifact(frame_manifest, analysis, sidecar_path=str(quality_path))
        result = build_candidate_review_result(target, frame_manifest, analysis, quality_artifact=quality)
        return {"review_target": target_artifact, "review_results": [result], "manifests": {target["candidate_id"]: frame_manifest}}

    def test_multibatch_phase17_bundle_replays_all_targets_and_preserves_batch_receipts(self):
        brief = self._brief("story_montage", suffix="multibatch")
        base_slot = copy.deepcopy(brief["slots"][0])
        brief["slots"] = []
        for index in range(16):
            slot = copy.deepcopy(base_slot)
            slot["id"] = f"multi-slot-{index + 1}"
            slot["target_duration_seconds"] = 0.2
            brief["slots"].append(slot)
        manifest = create_production_run(self.temp.name, run_id="run-multibatch", mode="create", production_profile="story_montage", entry_artifact={"brief": brief}, inventory=self.inventory, execution_context="test_only")
        manifest = record_approval(manifest, "intake", approved=True)
        plan = candidate_review_plan(manifest)
        self.assertEqual([batch["batch_size"] for batch in plan["batches"]], [15, 15, 2])

        analysis = {"audio_status": "audio_not_reviewed", "slot_reasoning": "frames ground the selected source", "transition_notes": "cut after visible motion", "frames": [{"index": 1, "read": True, "observation": "person in a wide opening"}, {"index": 2, "read": True, "observation": "person continues walking"}], "shots": [{"shot_id": "shot-1", "frame_indices": [1, 2], "subject": "person", "action": "walking", "timing": "opening", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "stable", "editorial_use": "opening"}]}
        batches = []
        for target_artifact in plan["batches"]:
            results, manifests = [], {}
            for target in target_artifact["targets"]:
                if target["candidate_set_rank"] != 1:
                    continue
                token = target["candidate_id"][:10]
                frame1 = Path(self.temp.name) / f"{token}-1.jpg"; frame1.write_bytes(b"multi-frame-1")
                frame2 = Path(self.temp.name) / f"{token}-2.jpg"; frame2.write_bytes(b"multi-frame-2")
                frame_manifest = build_candidate_frame_manifest(target, frame_paths=[str(frame1), str(frame2)], frame_times=[target["source_start_seconds"], target["source_start_seconds"] + 0.1], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "phase17-multi-duplicate", "timeline_item_id": target["slot_id"], "picture_repair_marker_id": f"repair-{token}", "picture_repair_receipt_sha256": "d" * 64})
                quality_path = Path(self.temp.name) / f"{token}-quality.json"
                quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": frame_manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(analysis), "frame_count": 2}), encoding="utf-8")
                quality = build_quality_artifact(frame_manifest, analysis, sidecar_path=str(quality_path))
                result = build_candidate_review_result(target, frame_manifest, analysis, quality_artifact=quality)
                results.append(result); manifests[target["candidate_id"]] = frame_manifest
            batches.append({"review_target": target_artifact, "review_results": results, "manifests": manifests})

        review_bundle = {"schema_version": 1, "batches": batches}
        updated = attach_phase17_review(manifest, review_bundle)
        target_rows = [row for row in updated["stages"]["candidate_review"]["artifacts"] if row["artifact_kind"] == "candidate_review_target"]
        self.assertEqual(len(target_rows), 3)
        slot_map = json.loads(updated["stages"]["slot_map"]["artifacts"][0]["artifact_json"])
        accepted = [entry for entry in slot_map["entries"] if entry["status"] == "accepted"]
        self.assertEqual(len(accepted), 16)
        self.assertEqual({entry["frame_review_receipt"]["batch_id"] for entry in accepted}, {"batch-1", "batch-2", "batch-3"})
        from scripts.macos_app_bridge import _phase17_review_workbench
        workbench = _phase17_review_workbench(manifest, review_bundle, updated)
        self.assertEqual([batch["batch_size"] for batch in workbench["batches"]], [15, 15, 2])
        self.assertEqual(len(workbench["candidates"]), 32)
        self.assertTrue(workbench["import_ready"])
        validate_production_run_manifest(updated)

    def _phase18a_ready(self, run_id="run-p18a-prepare", mode="create", profile="story_montage", execution_context="test_only"):
        manifest = self._create(mode, profile, run_id, execution_context=execution_context)
        manifest = record_approval(manifest, "intake", approved=True)
        bundle = self._phase17_bundle(manifest)
        manifest = attach_phase17_review(manifest, bundle)
        if "candidate_review" in route(mode, profile)["approval_gates"]:
            manifest = record_approval(manifest, "candidate_review", approved=True)
        manifest = record_approval(manifest, "rough_cut", approved=True)
        self.assertEqual(manifest["next_action"], "attach_phase18a_execution_artifacts")
        return manifest, bundle

    def _phase18a_runtime(self, manifest, bundle):
        a = Phase18ATests("test_complete_phase17_to_phase18_roundtrip")
        a.setUp()
        try:
            phase17 = {
                "blueprint": json.loads(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"]),
                "candidate_set": json.loads(next(row for row in manifest["stages"]["candidate_set"]["artifacts"] if row["artifact_kind"] == "candidate_set")["artifact_json"]),
                "review_target": bundle["review_target"], "review_results": bundle["review_results"], "manifests": bundle["manifests"],
                "slot_map": json.loads(next(row for row in manifest["stages"]["slot_map"]["artifacts"] if row["artifact_kind"] == "slot_map")["artifact_json"]),
                "plan": json.loads(next(row for row in manifest["stages"]["edit_plan"]["artifacts"] if row["artifact_kind"] == "deterministic_edit_plan")["artifact_json"]),
                "inventory": self.inventory,
            }
            if manifest["mode"] in {"remake", "hybrid"}:
                entry = json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])
                phase17["reference_mechanical_analysis"] = entry["mechanical_analysis"]
                phase17["reference_frame_review"] = entry["frame_review"]
            a.phase17 = phase17
            _, runtime = a._runtime_for_phase17(phase17)
            a.runtime = runtime
            return a, runtime
        except BaseException:
            a.tearDown()
            raise

    def _phase18a_executed(self, manifest, bundle):
        a, runtime = self._phase18a_runtime(manifest, bundle)
        a.duplicate = runtime["duplicate_timeline"]
        a.original = runtime["original_timeline"]
        bound, request, actual, _, pending = a._pending()
        executed = build_executed_execution_receipt(pending, [a._repair(item) for item in actual], request, bound, a._handoff(), runtime, a.phase17)
        return a, runtime, bound, request, executed

    def _phase18b1_ready(self, run_id="run-b1-ready", profile="story_montage"):
        brief = self._brief(profile, suffix="b1")
        brief["support_layers"] = [{"id": "caption-layer", "kind": "captions", "purpose": "Phase19 B1 caption regression"}]
        manifest = create_production_run(self.temp.name, run_id=run_id, mode="create", production_profile=profile, entry_artifact={"brief": brief}, inventory=self.inventory, execution_context="test_only")
        manifest = record_approval(manifest, "intake", approved=True)
        if profile == "talking_head":
            review = {"artifact_version": "phase18b1.audio_review.v1", "kind": "local_transcript_review", "raw_text": "One line", "raw_cues": [{"text": "One line", "start": 0, "end": 100}], "raw_sha256": canonical_sha256({"text": "One line", "cues": [{"text": "One line", "start": 0, "end": 100}]})}
            transcript = {"artifact_version": "phase19.transcript.v1", "source_kind": "validated_transcript_review", "origin": "local_transcript_review", "source_artifact_json": json.dumps(review, sort_keys=True, separators=(",", ":")), "source_artifact_sha256": canonical_sha256(review), "raw_text": review["raw_text"], "raw_cues": review["raw_cues"], "raw_sha256": review["raw_sha256"], "transcript_sha256": "0" * 64}
            transcript["transcript_sha256"] = canonical_sha256({k: v for k, v in transcript.items() if k != "transcript_sha256"})
            manifest = attach_transcript_artifact(manifest, transcript)
            manifest = record_approval(manifest, "transcript", approved=True)
        bundle = self._phase17_bundle(manifest)
        manifest = attach_phase17_review(manifest, bundle)
        if "candidate_review" in route("create", profile)["approval_gates"]:
            manifest = record_approval(manifest, "candidate_review", approved=True)
        manifest = record_approval(manifest, "rough_cut", approved=True)
        a, runtime = self._phase18a_runtime(manifest, bundle)
        try:
            a.duplicate = runtime["duplicate_timeline"]
            a.original = runtime["original_timeline"]
            bound, request, actual, _, pending = a._pending()
            executed = build_executed_execution_receipt(pending, [a._repair(item) for item in actual], request, bound, a._handoff(), runtime, a.phase17)
            manifest = attach_phase18a_artifacts(manifest, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed})
            ctx = {"executed_receipt": executed, "request": request, "bound": bound, "inventory": runtime, "handoff": a._handoff(), "phase17": a.phase17}
            return manifest, ctx, a
        except BaseException:
            a.tearDown()
            raise

    def _b1_evidence(self, ctx):
        review = {"artifact_version": "phase18b1.audio_review.v1", "kind": "local_transcript_review", "raw_text": "One line", "raw_cues": [{"text": "One line", "start": 0, "end": 100}], "raw_sha256": canonical_sha256({"text": "One line", "cues": [{"text": "One line", "start": 0, "end": 100}]})}
        return build_audio_evidence_manifest(ctx, timeline_fps={"numerator": 24, "denominator": 1}, timeline_start_frame=0, timeline_end_frame=300, origin="local_transcript_review", evidence_sha256=review["raw_sha256"], cues=[{"cue_id": "c1", "order": 1, "start_frame": 0, "end_frame": 100, "text": "One line", "cue_text_sha256": hashlib.sha256(b"One line").hexdigest(), "evidence_sha256": canonical_sha256(review["raw_cues"][0])}], review_evidence=review)

    def _b1_caption_plan(self, ctx, evidence):
        return build_caption_plan(ctx, evidence, profile=ctx["phase17"]["blueprint"]["production_profile"], deliverable_profile_sha256="e" * 64, format="srt", style={"name": "default", "font_family": "Arial", "font_size": 48, "color": "white"}, safe_area={"left": .1, "right": .1, "top": .1, "bottom": .1}, line_break_policy={"mode": "preserve", "max_lines": 2, "max_chars_per_line": 42})

    def _b1_approval(self, ctx, evidence, subject_kind, subject_sha256):
        stage = route(ctx["phase17"]["blueprint"]["mode"], ctx["phase17"]["blueprint"]["production_profile"])["approval_gates"][-1]
        payload = {"blueprint_sha256": evidence["phase18a_binding"]["blueprint_sha256"], "subject_kind": subject_kind, "subject_sha256": subject_sha256, "stage": stage, "approved": True}
        row = {"id": f"p19-{subject_kind}", "revision": 1, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": payload, "prev_hash": "0" * 64}
        row["entry_hash"] = canonical_sha256(row)
        return build_audio_approval_bundle(ctx, subject_kind=subject_kind, subject_sha256=subject_sha256, decision_log=[row])

    def _b1_generate_bundle(self, ctx, evidence, caption, approval=None):
        approval = approval if approval is not None else self._b1_approval(ctx, evidence, "caption_plan", caption["caption_plan_sha256"])
        request = build_audio_caption_execution_request(ctx, evidence, caption_plan=caption, approval_bundle=approval, mode="generate", generate_subtitles=True)
        duplicate = evidence["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in request["steps"]:
            action = step["action"]
            if action == "set_current": responses.append({"success": True})
            elif action == "get_current": responses.append({"name": duplicate["name"], "id": duplicate["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif action == "subtitle_generation_probe": responses.append({"success": True, "verified": True, "subtitle_tracks_before": 0, "subtitle_tracks_after": 1, "settings": {}, "ignored_settings": []})
            elif action == "get_track_count": responses.append({"count": 1})
            elif action == "get_transcript": responses.append({"text": "One line", "cue_count": 1, "has_subtitles": True, "cues": [{"text": "One line", "start": 0, "end": 100}]})
        receipt = build_audio_caption_execution_receipt(request, ctx, evidence, caption_plan=caption, approval_bundle=approval, responses=responses, status="generated_pending_review")
        return request, receipt, approval

    def _b1_finishing(self, ctx, evidence):
        target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
        raw = {"capabilities": {"supported": {"item_state": ["timeline item audio property readback"]}}, "track": {}, "item": {"summary": {"timeline_item_id": "audio-item", "media_pool_item_id": "audio-media", "track_type": "audio", "track_index": 1}}, "voice_isolation": None, "audio_mapping": {}, "transcription": {}, "fairlight_presets": None, "project_methods": [], "mix_recommendations": {}}
        capability = [{"action": "timeline.audio_mix_capability_report", "response_sha256": canonical_sha256(raw), "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media", "raw_report_json": json.dumps(raw, sort_keys=True, separators=(",", ":"))}]
        return build_audio_finishing_plan(ctx, evidence, profile=ctx["phase17"]["blueprint"]["production_profile"], targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=capability)

    def _b1_live_applied_receipt(self, request, ctx, evidence, finishing, approval, responses):
        """Hand-assemble the full live-origin applied journal (no live builder exists)."""
        receipt = {
            "artifact_version": "phase18b1.v1",
            "phase18a_binding": evidence["phase18a_binding"],
            "audio_caption_execution_request_sha256": request["audio_caption_execution_request_sha256"],
            "audio_evidence_manifest_sha256": evidence["audio_evidence_manifest_sha256"],
            "evidence_origin": "davinci_resolve_pro_live",
            "status": "applied_verified",
            "responses": copy.deepcopy(responses),
            "transcript_reviewed": False,
            "sidecar_present": False,
            "sidecar_receipt": None,
            "failure_reason": None,
            "failed_step_sequence": None,
            "failed_action": None,
        }
        receipt["audio_caption_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "audio_caption_execution_receipt_sha256"})
        return validate_audio_caption_execution_receipt(receipt, request, ctx, evidence, finishing_plan=finishing, approval_bundle=approval)

    def _b1_apply_bundle(self, ctx, evidence, finishing, approval=None):
        approval = approval if approval is not None else self._b1_approval(ctx, evidence, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
        request = build_audio_caption_execution_request(ctx, evidence, finishing_plan=finishing, approval_bundle=approval, mode="apply")
        duplicate = evidence["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in request["steps"]:
            action = step["action"]
            if action == "set_current": responses.append({"success": True})
            elif action == "get_current": responses.append({"name": duplicate["name"], "id": duplicate["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif action == "get_unique_id": responses.append({"id": "audio-item"})
            elif action == "get_media_pool_item": responses.append({"name": None, "id": "audio-media"})
            elif action == "safe_set_audio_properties": responses.append({"success": True, "results": {"Volume": {"requested": -3, "original": 0, "write": True, "readback": -3}}})
        receipt = self._b1_live_applied_receipt(request, ctx, evidence, finishing, approval, responses)
        return request, receipt, approval

    def _b1_dry_run_bundle(self, ctx, evidence, finishing):
        request = build_audio_caption_execution_request(ctx, evidence, finishing_plan=finishing, mode="dry_run")
        duplicate = evidence["phase18a_binding"]["duplicate_timeline"]
        responses = []
        for step in request["steps"]:
            action = step["action"]
            if action == "set_current": responses.append({"success": True})
            elif action == "get_current": responses.append({"name": duplicate["name"], "id": duplicate["id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
            elif action == "get_unique_id": responses.append({"id": "audio-item"})
            elif action == "get_media_pool_item": responses.append({"name": None, "id": "audio-media"})
            elif action == "safe_set_audio_properties": responses.append({"success": True, "would_set": {"Volume": -3}, "original": {"Volume": 0}})
        receipt = build_audio_caption_execution_receipt(request, ctx, evidence, finishing_plan=finishing, responses=responses, status="dry_run_verified")
        return request, receipt

    def _b2_live_grade_receipt(self, request, plan, ctx, responses, render_receipt_sha256="a" * 64):
        """Hand-assemble a complete external live-origin executed journal (no live builder exists)."""
        receipt = {
            "artifact_version": "phase18b2.grade_execution_receipt.v1",
            "phase18a_binding": plan["phase18a_binding"],
            "grade_execution_request_sha256": request["grade_execution_request_sha256"],
            "hdr_grade_plan_sha256": plan["hdr_grade_plan_sha256"],
            "mode": request["mode"],
            "evidence_origin": "davinci_resolve_pro_live",
            "responses": [
                {"sequence": i, "action": request["steps"][i - 1]["action"], "response_json": json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
                for i, response in enumerate(responses, 1)
            ],
            "render_receipt_sha256": render_receipt_sha256,
            "status": "executed_verified",
            "failure_reason": None,
            "failed_step_sequence": None,
            "failed_action": None,
        }
        receipt["grade_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in receipt.items() if k != "grade_execution_receipt_sha256"})
        return validate_grade_execution_receipt(receipt, ctx, request, plan, self._b2_style(ctx))

    def _b2_style(self, ctx):
        return build_style_card(ctx, style_name="restrained winter", reference_words="cool, quiet winter travel; preserve faces and snow detail")

    def _b2_live_bundle(self, ctx):
        """Full external live-origin B2 bundle: hand-assembled live grade receipt + verified strict visual QC."""
        root = Path(self.temp.name)
        drx_path = root / "p19-live.drx"
        drx_path.write_bytes(b"<drx />")
        drx = {"path": str(drx_path), "sha256": hashlib.sha256(drx_path.read_bytes()).hexdigest(), "size": drx_path.stat().st_size, "node_count": 3, "nodes": [
            {"index": 0, "name": "balance", "role": "technical_balance"},
            {"index": 1, "name": "look", "role": "creative_palette"},
            {"index": 2, "name": "protect", "role": "hdr_highlight"},
        ]}
        style = self._b2_style(ctx)
        targets = [{"timeline_item_id": "clip-a", "media_pool_item_id": "media-a", "track_type": "video", "track_index": 1, "item_index": 0}]
        recovery = {"version_name": "P19 live v1", "required": True}
        raw = {"validated": True, "drx_sha256": drx["sha256"], "pq_constraints": ["Rec.2020 PQ", "preserve highlight detail"], "node_roles": [node["role"] for node in drx["nodes"]], "node_count": 3}
        validation = {"artifact_version": "phase18b2.drx_validation.v1", "tool": "davinci-resolve-advanced", "tool_version": "local-test", "drx_sha256": drx["sha256"], "raw_report_json": json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")), "raw_report_sha256": canonical_sha256(raw)}
        validation["validation_artifact_sha256"] = canonical_sha256(validation)
        plan = build_hdr_grade_plan(ctx, style, targets=targets, drx=drx, recovery=recovery, technical_balance_steps=["exposure_balance"], creative_steps=["restrained_palette"], drx_validation=validation, status="pending")
        request = build_grade_execution_request(ctx, plan, style, mode="apply")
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
                responses.append({"success": True, "path": step["params"]["path"], "source": "item"})
        render_sha = "a" * 64
        receipt = self._b2_live_grade_receipt(request, plan, ctx, responses, render_receipt_sha256=render_sha)
        frames = []
        for phase, color in (("before", (80, 90, 100)), ("after", (140, 160, 190))):
            frame_path = root / f"p19-live-{phase}.png"
            Image.new("RGB", (8, 8), color).save(frame_path, format="PNG")
            frames.append({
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
                "duplicate_timeline_id": ctx["executed_receipt"]["duplicate_timeline_id"],
                "resolve_render_receipt_sha256": render_sha,
                "grade_execution_receipt_sha256": receipt["grade_execution_receipt_sha256"],
                "description": f"{phase} rendered frame shows snow detail",
            })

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
        qc = build_visual_qc_receipt(ctx, plan, style, receipt, request, frames=frames, strict_review=strict, status="verified")
        assert qc["status"] == "verified"
        return {"style_card": style, "grade_plan": plan, "grade_request": request, "grade_receipt": receipt, "qc": qc}

    def test_prepare_phase18a_dry_run_test_only_synthetic_forward(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p18a-forward")
        a, runtime = self._phase18a_runtime(manifest, bundle)
        try:
            original = copy.deepcopy(manifest)
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            self.assertEqual(manifest, original)
            validate_production_run_manifest(prepared)
            self.assertEqual(prepared["stages"]["phase18a"]["status"], "pending")
            self.assertEqual(prepared["stages"]["phase18a"]["evidence_context"], "pending_review")
            self.assertEqual(prepared["next_action"], "attach_phase18a_execution_artifacts")
            request = next(json.loads(row["artifact_json"]) for row in prepared["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_request")
            receipt = next(json.loads(row["artifact_json"]) for row in prepared["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_receipt")
            self.assertNotEqual(request["original_timeline_id"], request["duplicate_timeline_id"])
            self.assertEqual(request["duplicate_timeline_id"], runtime["duplicate_timeline"]["timeline_id"])
            self.assertTrue(request["steps"])
            self.assertTrue(all(step.get("target_timeline_id") == request["duplicate_timeline_id"] for step in request["steps"]))
            self.assertFalse(any(step["action"] == "duplicate" for step in request["steps"]))
            self.assertIs(request["approval_policy"]["confirm_token_persisted"], False)
            self.assertNotIn("confirm_token", request)
            self.assertEqual(receipt["status"], "dry_run_verified")
            self.assertEqual(prepared["stages"]["phase18a"]["status"], "pending")
        finally:
            a.tearDown()

    def test_prepare_phase18a_dry_run_early_rejection(self):
        manifest = self._create(run_id="run-p18a-early")
        before = copy.deepcopy(manifest)
        with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(manifest, {"use_context": "synthetic_test"})
        self.assertEqual(manifest, before)
        approved = record_approval(manifest, "intake", approved=True)
        before = copy.deepcopy(approved)
        with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(approved, {"use_context": "synthetic_test"})
        self.assertEqual(approved, before)
        boundary, bundle = self._phase18a_ready(run_id="run-p18a-early-boundary")
        before = copy.deepcopy(boundary)
        with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(boundary, None)
        self.assertEqual(boundary, before)

    def test_prepare_phase18a_dry_run_rejects_repeated_prepare(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p18a-repeat")
        a, runtime = self._phase18a_runtime(manifest, bundle)
        try:
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            validate_production_run_manifest(prepared)
            after_first = copy.deepcopy(prepared)
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(prepared, runtime)
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(prepared, {"use_context": "synthetic_test"})
            self.assertEqual(prepared, after_first)
        finally:
            a.tearDown()

    def test_prepare_phase18a_dry_run_context_mismatch_rejected(self):
        production, prod_bundle = self._phase18a_ready(run_id="run-p18a-ctx-production", execution_context="production")
        a, runtime = self._phase18a_runtime(production, prod_bundle)
        try:
            before = copy.deepcopy(production)
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(production, runtime)
            self.assertEqual(production, before)
        finally:
            a.tearDown()
        test_only, test_bundle = self._phase18a_ready(run_id="run-p18a-ctx-test-only")
        b, test_runtime = self._phase18a_runtime(test_only, test_bundle)
        try:
            production_claimed = copy.deepcopy(test_runtime)
            production_claimed["use_context"] = "production"
            before = copy.deepcopy(test_only)
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(test_only, production_claimed)
            self.assertEqual(test_only, before)
        finally:
            b.tearDown()

    def test_prepare_phase18a_dry_run_tamper_rejected_and_input_unchanged(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p18a-tamper")
        a, runtime = self._phase18a_runtime(manifest, bundle)
        try:
            before = copy.deepcopy(manifest)
            bad_media = copy.deepcopy(runtime)
            bad_media["media_pool_rows"][0]["source_sha256"] = "e" * 64
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(manifest, bad_media)
            self.assertEqual(manifest, before)
            bad_mapping = copy.deepcopy(runtime)
            bad_mapping["mappings"][0]["identity_receipt_sha256"] = "f" * 64
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(manifest, bad_mapping)
            self.assertEqual(manifest, before)
            bad_handoff = copy.deepcopy(manifest)
            row = next(row for row in bad_handoff["stages"]["phase17_handoff"]["artifacts"] if row["artifact_kind"] == "phase17_execution_handoff")
            handoff = json.loads(row["artifact_json"])
            handoff["placements"][0]["slot_id"] = "tampered-slot"
            row["artifact_json"] = json.dumps(handoff, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            row["artifact_sha256"] = canonical_sha256(handoff)
            bad_handoff["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in bad_handoff.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError): prepare_phase18a_dry_run(bad_handoff, runtime)
            self.assertEqual(manifest, before)
        finally:
            a.tearDown()

    def test_phase21c_live_handoff_is_deterministic_closed_and_token_free(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p21c-handoff")
        a, runtime = self._phase18a_runtime(manifest, bundle)
        try:
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            validate_production_run_manifest(prepared)
            before = copy.deepcopy(prepared)
            first = build_phase18a_live_handoff(prepared)
            second = build_phase18a_live_handoff(prepared)
            self.assertEqual(prepared, before)
            self.assertEqual(first, second)
            self.assertEqual(set(first), {"schema_version", "kind", "run_id", "manifest_sha256", "execution_context", "use_context", "resolve_media_inventory_sha256", "bound_resolve_edit_plan_sha256", "resolve_execution_request_sha256", "resolve_execution_receipt_sha256", "original_timeline_id", "original_timeline_name", "duplicate_timeline_id", "duplicate_timeline_name", "request_steps", "approval_policy", "requires_explicit_human_confirmation", "ephemeral_confirm_token_required", "confirm_token_persisted", "live_executor"})
            request = next(json.loads(row["artifact_json"]) for row in prepared["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_request")
            receipt = next(json.loads(row["artifact_json"]) for row in prepared["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_receipt")
            media = next(json.loads(row["artifact_json"]) for row in prepared["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_media_inventory")
            self.assertEqual(first["run_id"], prepared["run_id"])
            self.assertEqual(first["manifest_sha256"], prepared["production_run_manifest_sha256"])
            self.assertEqual(first["execution_context"], prepared["execution_context"])
            self.assertEqual(first["use_context"], media["use_context"])
            self.assertEqual(first["use_context"], "synthetic_test")
            self.assertEqual(first["resolve_media_inventory_sha256"], media["resolve_media_inventory_sha256"])
            self.assertEqual(first["bound_resolve_edit_plan_sha256"], request["bound_resolve_edit_plan_sha256"])
            self.assertEqual(first["resolve_execution_request_sha256"], request["resolve_execution_request_sha256"])
            self.assertEqual(first["resolve_execution_receipt_sha256"], receipt["resolve_execution_receipt_sha256"])
            self.assertEqual(first["original_timeline_id"], request["original_timeline_id"])
            self.assertEqual(first["duplicate_timeline_id"], request["duplicate_timeline_id"])
            self.assertEqual(first["original_timeline_name"], media["original_timeline"]["timeline_name"])
            self.assertEqual(first["duplicate_timeline_name"], media["duplicate_timeline"]["timeline_name"])
            self.assertEqual(first["request_steps"], request["steps"])
            self.assertEqual(first["approval_policy"], request["approval_policy"])
            self.assertIs(first["requires_explicit_human_confirmation"], True)
            self.assertIs(first["ephemeral_confirm_token_required"], True)
            self.assertIs(first["confirm_token_persisted"], False)
            self.assertEqual(first["live_executor"], "davinci-resolve-pro")
            self.assertEqual(sorted(key for key in first if "confirm_token" in key), ["confirm_token_persisted", "ephemeral_confirm_token_required"])
            stack = [first]
            token_values = []
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    for key, value in item.items():
                        if key == "confirm_token":
                            token_values.append(value)
                        stack.append(value)
                elif isinstance(item, list):
                    stack.extend(item)
            self.assertEqual(token_values, [])
        finally:
            a.tearDown()

    def test_phase21c_live_handoff_rejects_early_and_already_live(self):
        early = self._create(run_id="run-p21c-handoff-early")
        with self.assertRaises(BlueprintError): build_phase18a_live_handoff(early)
        manifest, bundle = self._phase18a_ready(run_id="run-p21c-handoff-live")
        a, runtime, bound, request, executed = self._phase18a_executed(manifest, bundle)
        try:
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            imported = import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed})
            self.assertEqual(imported["stages"]["phase18a"]["status"], "verified")
            with self.assertRaises(BlueprintError): build_phase18a_live_handoff(imported)
        finally:
            a.tearDown()

    def test_phase21c_import_live_execution_result_upgrades_only_the_receipt(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p21c-import")
        a, runtime, bound, request, executed = self._phase18a_executed(manifest, bundle)
        try:
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            before = copy.deepcopy(prepared)
            closed = {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed}
            bundle_before = copy.deepcopy(closed)
            imported = import_phase18a_live_execution_result(prepared, closed)
            self.assertEqual(prepared, before)
            self.assertEqual(closed, bundle_before)
            validate_production_run_manifest(imported)
            self.assertEqual(imported["stages"]["phase18a"]["status"], "verified")
            self.assertEqual(imported["stages"]["phase18a"]["evidence_context"], "test_only")
            self.assertEqual(imported["next_action"], "attach_phase18b1_artifacts")
            kinds = {}
            for row in imported["stages"]["phase18a"]["artifacts"]:
                kinds[row["artifact_kind"]] = json.loads(row["artifact_json"])
            self.assertEqual(kinds["resolve_media_inventory"], runtime)
            self.assertEqual(kinds["bound_resolve_edit_plan"], bound)
            self.assertEqual(kinds["resolve_execution_request"], request)
            self.assertEqual(kinds["resolve_execution_receipt"], executed)
            self.assertEqual(imported["trust_chain"]["resolve_media_inventory_sha256"], runtime["resolve_media_inventory_sha256"])
            self.assertEqual(imported["trust_chain"]["bound_resolve_edit_plan_sha256"], bound["bound_resolve_edit_plan_sha256"])
            self.assertEqual(imported["trust_chain"]["resolve_execution_request_sha256"], request["resolve_execution_request_sha256"])
            self.assertEqual(imported["trust_chain"]["resolve_execution_receipt_sha256"], executed["resolve_execution_receipt_sha256"])
        finally:
            a.tearDown()

    def test_phase21c_import_live_rejects_early_repeat_foundation_and_tamper(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p21c-import-reject")
        a, runtime, bound, request, executed = self._phase18a_executed(manifest, bundle)
        try:
            closed = {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed}
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(manifest, closed)
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            before = copy.deepcopy(prepared)
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "receipt": executed})
            bad_media = copy.deepcopy(runtime); bad_media["media_pool_rows"][0]["source_sha256"] = "e" * 64
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": bad_media, "bound_edit_plan": bound, "request": request, "receipt": executed})
            bad_bound = copy.deepcopy(bound); bad_bound["bound_resolve_edit_plan_sha256"] = "d" * 64
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bad_bound, "request": request, "receipt": executed})
            bad_request = copy.deepcopy(request); bad_request["steps"][0]["params"] = {"index": 99}
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bound, "request": bad_request, "receipt": executed})
            bad_receipt = copy.deepcopy(executed); bad_receipt["evidence_origin"] = "synthetic_test"; bad_receipt["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad_receipt.items() if k != "resolve_execution_receipt_sha256"})
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": bad_receipt})
            self.assertEqual(prepared, before)
            imported = import_phase18a_live_execution_result(prepared, closed)
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(imported, closed)
        finally:
            a.tearDown()

    def test_phase21c_import_live_rejects_non_completion_receipts_and_synthetic_masquerade(self):
        manifest, bundle = self._phase18a_ready(run_id="run-p21c-import-receipts")
        a, runtime, bound, request, executed = self._phase18a_executed(manifest, bundle)
        try:
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            attached_receipt = next(json.loads(row["artifact_json"]) for row in prepared["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_receipt")
            self.assertEqual(attached_receipt["status"], "dry_run_verified")
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": attached_receipt})
            _, _, _, _, pending = a._pending()
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": pending})
            failed = copy.deepcopy(pending); failed["status"] = "failed"; failed["failure_reason"] = "readback failed"; failed["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in failed.items() if k != "resolve_execution_receipt_sha256"})
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(prepared, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": failed})
        finally:
            a.tearDown()
        production, prod_bundle = self._phase18a_ready(run_id="run-p21c-masquerade", execution_context="production")
        a2, runtime2 = self._phase18a_runtime(production, prod_bundle)
        try:
            a2.duplicate = runtime2["duplicate_timeline"]; a2.original = runtime2["original_timeline"]
            bound2, request2, actual2, _, pending2 = a2._pending()
            executed2 = build_executed_execution_receipt(pending2, [a2._repair(item) for item in actual2], request2, bound2, a2._handoff(), runtime2, a2.phase17)
            dry2 = build_dry_run_execution_receipt(request2, bound2, a2._handoff(), runtime2, a2.phase17)
            attached = attach_phase18a_artifacts(production, {"media_inventory": runtime2, "bound_edit_plan": bound2, "request": request2, "receipt": dry2})
            self.assertEqual(runtime2["use_context"], "synthetic_test")
            with self.assertRaises(BlueprintError): import_phase18a_live_execution_result(attached, {"media_inventory": runtime2, "bound_edit_plan": bound2, "request": request2, "receipt": executed2})
        finally:
            a2.tearDown()

    def test_phase21c_context_parity_rejects_production_synthetic_and_test_only_production(self):
        production, prod_bundle = self._phase18a_ready(run_id="run-p21c-parity-handoff", execution_context="production")
        a, runtime = self._phase18a_runtime(production, prod_bundle)
        try:
            a.duplicate = runtime["duplicate_timeline"]; a.original = runtime["original_timeline"]
            bound, request, _, _, _ = a._pending()
            dry = build_dry_run_execution_receipt(request, bound, a._handoff(), runtime, a.phase17)
            self.assertEqual(runtime["use_context"], "synthetic_test")
            attached = attach_phase18a_artifacts(production, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": dry})
            with self.assertRaises(BlueprintError): build_phase18a_live_handoff(attached)
        finally:
            a.tearDown()
        test_only = self._create(run_id="run-p21c-parity-helper-test-only")
        production_manifest = self._create(run_id="run-p21c-parity-helper-production", execution_context="production")
        production_run_module._validate_phase18a_context_parity(test_only, {"use_context": "synthetic_test"})
        production_run_module._validate_phase18a_context_parity(production_manifest, {"use_context": "production"})
        with self.assertRaises(BlueprintError): production_run_module._validate_phase18a_context_parity(test_only, {"use_context": "production"})
        with self.assertRaises(BlueprintError): production_run_module._validate_phase18a_context_parity(production_manifest, {"use_context": "synthetic_test"})
        with self.assertRaises(BlueprintError): production_run_module._validate_phase18a_context_parity({"execution_context": "invalid"}, {"use_context": "production"})

    def test_all_twelve_mode_profile_routes_compile_to_strict_pending_boundary(self):
        for mode in ("create", "discover"):
            for profile in ("story_montage", "talking_head", "clip_factory"):
                manifest = self._create(mode, profile, f"run-{mode}-{profile}")
                validate_production_run_manifest(manifest)
                self.assertEqual(manifest["current_stage"], "transcript" if profile == "talking_head" else "candidate_review")
                self.assertEqual(manifest["next_action"], "await_approval:intake")
                self.assertEqual(manifest["execution_context"], "test_only")
        for mode, entry in (("remake", self._strict_remake_entry), ("hybrid", self._hybrid_entry)):
            for profile in ("story_montage", "talking_head", "clip_factory"):
                manifest = create_production_run(self.temp.name, run_id=f"run-{mode}-{profile}", mode=mode, production_profile=profile, entry_artifact=entry(profile), inventory=self.inventory, execution_context="test_only")
                validate_production_run_manifest(manifest)
                self.assertEqual(manifest["mode"], mode)
                self.assertEqual(manifest["next_action"], "await_approval:intake")

    def test_route_specific_gate_sequence_and_profile_specialization(self):
        for mode in ("create", "discover", "remake", "hybrid"):
            for profile in ("story_montage", "talking_head", "clip_factory"):
                with self.subTest(mode=mode, profile=profile):
                    manifest = self._create(mode, profile, f"run-gates-{mode}-{profile}")
                    manifest = record_approval(manifest, "intake", approved=True)
                    if profile == "talking_head":
                        review = {"artifact_version": "phase18b1.audio_review.v1", "kind": "local_transcript_review", "raw_text": "Anchor line", "raw_cues": [{"text": "Anchor line", "start": 0, "end": 10}], "raw_sha256": canonical_sha256({"text": "Anchor line", "cues": [{"text": "Anchor line", "start": 0, "end": 10}]})}
                        transcript = {"artifact_version": "phase19.transcript.v1", "source_kind": "validated_transcript_review", "origin": "local_transcript_review", "source_artifact_json": json.dumps(review, sort_keys=True, separators=(",", ":")), "source_artifact_sha256": canonical_sha256(review), "raw_text": review["raw_text"], "raw_cues": review["raw_cues"], "raw_sha256": review["raw_sha256"], "transcript_sha256": "0" * 64}
                        transcript["transcript_sha256"] = canonical_sha256({k: v for k, v in transcript.items() if k != "transcript_sha256"})
                        manifest = attach_transcript_artifact(manifest, transcript)
                        self.assertEqual(manifest["next_action"], "await_approval:transcript")
                        manifest = record_approval(manifest, "transcript", approved=True)
                    bundle = self._phase17_bundle(manifest)
                    manifest = attach_phase17_review(manifest, bundle)
                    plan = json.loads(next(row for row in manifest["stages"]["edit_plan"]["artifacts"] if row["artifact_kind"] == "deterministic_edit_plan")["artifact_json"])
                    expected_kind = {"story_montage": "story", "talking_head": "talking_head", "clip_factory": "factory_item"}[profile]
                    self.assertTrue(all(track["kind"] == expected_kind for track in plan["tracks"]))
                    if profile in {"story_montage", "clip_factory"}: manifest = record_approval(manifest, "candidate_review", approved=True)
                    self.assertEqual(manifest["next_action"], "await_approval:rough_cut")
                    manifest = record_approval(manifest, "rough_cut", approved=True)
                    validate_production_run_manifest(manifest)
                    self.assertEqual(manifest["next_action"], "attach_phase18a_execution_artifacts")

    def test_talking_head_rejects_candidate_review_approval_gate(self):
        manifest = self._create("create", "talking_head", "run-no-candidate-gate")
        with self.assertRaises(BlueprintError): record_approval(manifest, "candidate_review", approved=True)

    def test_run_bound_atomic_save_rejects_unrelated_wrong_run_symlink_and_hardlink(self):
        manifest = self._create(run_id="run-save")
        manifest_path = Path(self.temp.name) / "run-save" / "manifest.json"
        self.assertEqual(save_production_run(manifest_path, manifest)["run_id"], "run-save")
        unrelated = Path(self.temp.name) / "run-save" / "unrelated.txt"; unrelated.write_text("keep", encoding="utf-8")
        with self.assertRaises(BlueprintError): save_production_run(unrelated, manifest)
        other = self._create(run_id="run-other")
        with self.assertRaises(BlueprintError): save_production_run(Path(self.temp.name) / "run-other" / "manifest.json", manifest)
        symlink = Path(self.temp.name) / "run-save" / "symlink.json"; symlink.symlink_to(manifest_path)
        with self.assertRaises(BlueprintError): save_production_run(symlink, manifest)
        linked_root = Path(self.temp.name) / "linked-root"; linked_root.symlink_to(self.temp.name, target_is_directory=True)
        with self.assertRaises(BlueprintError): save_production_run(linked_root / "run-save" / "manifest.json", manifest)
        hard_parent = Path(self.temp.name) / "hard-parent" / "run-save"; hard_parent.mkdir(parents=True)
        hardlink = hard_parent / "manifest.json"; os.link(manifest_path, hardlink)
        with self.assertRaises(BlueprintError): save_production_run(hardlink, manifest)

    def test_cross_run_approval_checkpoint_and_current_state_swap_fail_closed(self):
        first = self._create(run_id="run-a"); first = record_approval(first, "intake", approved=True); first = save_checkpoint(first)
        second = self._create(run_id="run-b")
        second["approval_history"] = copy.deepcopy(first["approval_history"]); second["checkpoint_history"] = copy.deepcopy(first["checkpoint_history"])
        second["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in second.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(second)
        swapped = copy.deepcopy(first); swapped["current_stage"] = "delivery"; swapped["next_action"] = "await_delivery_readback"; swapped["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in swapped.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(swapped)

    def test_verified_stage_without_complete_artifacts_and_delivery_relabel_fail_closed(self):
        manifest = self._create(run_id="run-empty-stage")
        forged = copy.deepcopy(manifest); forged["stages"]["audio_captions"] = {"status": "verified", "artifacts": [], "gaps": [], "evidence_context": "test_only"}; forged["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(forged)

    def test_phase17_phase18a_b1_b2_and_delivery_adapters_reach_truthful_pending_boundary(self):
        manifest = self._create("create", "story_montage", "run-full-adapters")
        manifest = record_approval(manifest, "intake", approved=True)
        bundle = self._phase17_bundle(manifest); manifest = attach_phase17_review(manifest, bundle)
        for stage_name in ("slot_map", "edit_plan", "phase17_handoff"):
            forged_phase17 = copy.deepcopy(manifest); forged_phase17["stages"][stage_name]["status"] = "verified"; forged_phase17["stages"][stage_name]["evidence_context"] = "test_only"; forged_phase17["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged_phase17.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError, msg=f"Phase17 outer status bypass: {stage_name}"): validate_production_run_manifest(forged_phase17)
        manifest = record_approval(manifest, "candidate_review", approved=True); manifest = record_approval(manifest, "rough_cut", approved=True)
        a = Phase18ATests("test_complete_phase17_to_phase18_roundtrip"); a.setUp()
        try:
            phase17 = {"blueprint": json.loads(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"]), "candidate_set": json.loads(next(row for row in manifest["stages"]["candidate_set"]["artifacts"] if row["artifact_kind"] == "candidate_set")["artifact_json"]), "review_target": bundle["review_target"], "review_results": bundle["review_results"], "manifests": bundle["manifests"], "slot_map": json.loads(next(row for row in manifest["stages"]["slot_map"]["artifacts"] if row["artifact_kind"] == "slot_map")["artifact_json"]), "plan": json.loads(next(row for row in manifest["stages"]["edit_plan"]["artifacts"] if row["artifact_kind"] == "deterministic_edit_plan")["artifact_json"]), "inventory": self.inventory}
            a.phase17 = phase17; handoff, runtime = a._runtime_for_phase17(phase17); a.runtime = runtime; a.duplicate = runtime["duplicate_timeline"]; a.original = runtime["original_timeline"]
            bound, request, actual, _, pending = a._pending(); executed = build_executed_execution_receipt(pending, [a._repair(item) for item in actual], request, bound, handoff, runtime, phase17)
            pending_manifest = attach_phase18a_artifacts(manifest, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": pending})
            pending_manifest = save_checkpoint(pending_manifest)
            pending_path = Path(self.temp.name) / "run-full-adapters" / "manifest.json"
            save_production_run(pending_path, pending_manifest)
            forged_a = copy.deepcopy(pending_manifest); forged_a["stages"]["phase18a"]["status"] = "verified"; forged_a["stages"]["phase18a"]["evidence_context"] = "test_only"; forged_a["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged_a.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError): validate_production_run_manifest(forged_a)
            manifest = attach_phase18a_artifacts(pending_manifest, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed})
            save_production_run(pending_path, manifest)
            manifest = __import__("scripts.production_run", fromlist=["resume_production_run"]).resume_production_run(pending_path)
            ctx = {"executed_receipt": executed, "request": request, "bound": bound, "inventory": runtime, "handoff": handoff, "phase17": phase17}
            review = {"artifact_version": "phase18b1.audio_review.v1", "kind": "local_transcript_review", "raw_text": "One line", "raw_cues": [{"text": "One line", "start": 0, "end": 100}], "raw_sha256": canonical_sha256({"text": "One line", "cues": [{"text": "One line", "start": 0, "end": 100}]})}
            evidence = build_audio_evidence_manifest(ctx, timeline_fps={"numerator": 24, "denominator": 1}, timeline_start_frame=0, timeline_end_frame=300, origin="local_transcript_review", evidence_sha256=review["raw_sha256"], cues=[{"cue_id": "c1", "order": 1, "start_frame": 0, "end_frame": 100, "text": "One line", "cue_text_sha256": hashlib.sha256(b"One line").hexdigest(), "evidence_sha256": canonical_sha256(review["raw_cues"][0])}], review_evidence=review)
            target = {"track_type": "audio", "track_index": 1, "item_index": 0, "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media"}
            raw = {"capabilities": {"supported": {"item_state": ["timeline item audio property readback"]}}, "track": {}, "item": {"summary": {"timeline_item_id": "audio-item", "media_pool_item_id": "audio-media", "track_type": "audio", "track_index": 1}}, "voice_isolation": None, "audio_mapping": {}, "transcription": {}, "fairlight_presets": None, "project_methods": [], "mix_recommendations": {}}
            capability = [{"action": "timeline.audio_mix_capability_report", "response_sha256": canonical_sha256(raw), "timeline_item_id": "audio-item", "media_pool_item_id": "audio-media", "raw_report_json": json.dumps(raw, sort_keys=True, separators=(",", ":"))}]
            finishing = build_audio_finishing_plan(ctx, evidence, profile="story_montage", targets=[target], operations=[{"timeline_item_id": "audio-item", "properties": {"Volume": -3}}], capability_readback=capability)
            approval_payload = {"blueprint_sha256": evidence["phase18a_binding"]["blueprint_sha256"], "subject_kind": "audio_finishing_plan", "subject_sha256": finishing["audio_finishing_plan_sha256"], "stage": "rough_cut", "approved": True}
            approval_row = {"id": "p19-audio", "revision": 1, "actor": "human", "created_at": "2026-08-01T00:00:00Z", "decision": "human_approval", "payload": approval_payload, "prev_hash": "0" * 64}; approval_row["entry_hash"] = canonical_sha256(approval_row)
            approval = build_audio_approval_bundle(ctx, subject_kind="audio_finishing_plan", subject_sha256=finishing["audio_finishing_plan_sha256"], decision_log=[approval_row])
            b1_request = build_audio_caption_execution_request(ctx, evidence, finishing_plan=finishing, approval_bundle=approval, mode="apply")
            responses = []
            for step in b1_request["steps"]:
                action = step["action"]
                if action == "set_current": responses.append({"success": True})
                elif action == "get_current": responses.append({"name": runtime["duplicate_timeline"]["timeline_name"], "id": runtime["duplicate_timeline"]["timeline_id"], "start_frame": 0, "end_frame": 300, "start_timecode": "00:00:00:00"})
                elif action == "get_unique_id": responses.append({"id": "audio-item"})
                elif action == "get_media_pool_item": responses.append({"name": None, "id": "audio-media"})
                elif action == "safe_set_audio_properties": responses.append({"success": True, "results": {"Volume": {"requested": -3, "original": 0, "write": True, "readback": -3}}})
            b1_receipt = self._b1_live_applied_receipt(b1_request, ctx, evidence, finishing, approval, responses)
            manifest = attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": approval, "request": b1_request, "receipt": b1_receipt})
            forged_b1 = copy.deepcopy(manifest); forged_b1["stages"]["audio_captions"]["status"] = "pending"; forged_b1["stages"]["audio_captions"]["evidence_context"] = "pending_review"; forged_b1["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged_b1.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError): validate_production_run_manifest(forged_b1)
            style = build_style_card(ctx, style_name="restrained winter", reference_words="cool quiet winter; preserve faces and snow")
            drx_path = Path(self.temp.name) / "p19.drx"; drx_path.write_bytes(b"<drx />"); drx = {"path": str(drx_path), "sha256": __import__("hashlib").sha256(drx_path.read_bytes()).hexdigest(), "size": drx_path.stat().st_size, "node_count": 3, "nodes": [{"index": 0, "name": "balance", "role": "technical_balance"}, {"index": 1, "name": "look", "role": "creative_palette"}, {"index": 2, "name": "protect", "role": "hdr_highlight"}]}
            targets = [{"timeline_item_id": "clip-a", "media_pool_item_id": "media-a", "track_type": "video", "track_index": 1, "item_index": 0}]
            grade = build_hdr_grade_plan(ctx, style, targets=targets, drx=drx, recovery={"version_name": "P19 v1", "required": True}, technical_balance_steps=["exposure_balance"], creative_steps=["restrained_palette"], status="plan")
            grade_request = build_grade_execution_request(ctx, grade, style, mode="dry_run"); grade_responses = []
            for step in grade_request["steps"]:
                action = step["action"]; loc = step["params"]["locator"]
                if action == "grade_boundary_report": grade_responses.append({"capabilities": {"supported": {}}, "item": {"id": loc["timeline_item_id"]}, "color_groups": {}, "gallery": {}, "timeline_graph": {}})
                elif action == "grade_version_snapshot": grade_responses.append({"current": None, "local": ["P19 v1"], "remote": [], "errors": []})
                elif action == "probe_node_graph": grade_responses.append({"available": True, "source": "item", "nodes": [] if step["params"]["phase"] == "before" else drx["nodes"]})
                else: grade_responses.append({"success": True, "path": step["params"]["path"], "source": "item", "grade_mode": 0, "would_apply": True})
            grade_receipt = build_grade_execution_receipt(grade_request, ctx, grade, style, responses=grade_responses, status="dry_run_verified")
            frame_rows = []
            for phase, color in (("before", (80, 90, 100)), ("after", (140, 160, 190))):
                frame_path = Path(self.temp.name) / f"p19-{phase}.png"; Image.new("RGB", (8, 8), color).save(frame_path, format="PNG")
                frame_rows.append({"frame_id": f"clip-a-{phase}", "phase": phase, "path": str(frame_path), "sha256": __import__("hashlib").sha256(frame_path.read_bytes()).hexdigest(), "size": frame_path.stat().st_size, "time_seconds": 1.0, "timeline_item_id": "clip-a", "camera_group": "camera-a", "lighting_group": "day", "origin": "synthetic_test", "duplicate_timeline_id": executed["duplicate_timeline_id"], "resolve_render_receipt_sha256": None, "grade_execution_receipt_sha256": grade_receipt["grade_execution_receipt_sha256"], "description": f"{phase} frame shows snow detail"})
            qc = build_visual_qc_receipt(ctx, grade, style, grade_receipt, grade_request, frames=frame_rows)
            manifest = attach_phase18b2_artifacts(manifest, {"style_card": style, "grade_plan": grade, "grade_request": grade_request, "grade_receipt": grade_receipt, "qc": qc})
            forged_b2 = copy.deepcopy(manifest); forged_b2["stages"]["style_hdr_qc"]["status"] = "verified"; forged_b2["stages"]["style_hdr_qc"]["evidence_context"] = "test_only"; forged_b2["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged_b2.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError): validate_production_run_manifest(forged_b2)
            out = Path(self.temp.name) / "delivery"; out.mkdir(); profile_artifact = build_delivery_profile(ctx, profile_id="p19", output_root=str(out), container="mov", codec="ProRes422HQ", resolution={"width": 1920, "height": 1080}, fps={"numerator": 24, "denominator": 1}, color_space="Rec.2020 PQ", hdr_metadata={"transfer": "PQ", "mastering": "local"})
            delivery_request = build_delivery_execution_request(ctx, profile_artifact, grade, qc, style, grade_receipt, grade_request, mode="dry_run"); settings = delivery_request["steps"][1]["params"]["settings"]; delivery_responses = [{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}, {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}]
            delivery_receipt = build_delivery_execution_receipt(delivery_request, ctx, profile_artifact, grade, qc, style, grade_receipt, grade_request, responses=delivery_responses, status="dry_run")
            manifest = attach_phase18b2_delivery_artifacts(manifest, {"profile": profile_artifact, "grade_plan": grade, "style_card": style, "grade_execution": grade_receipt, "grade_request": grade_request, "qc": qc, "request": delivery_request, "receipt": delivery_receipt})
            forged_delivery = copy.deepcopy(manifest); forged_delivery["stages"]["delivery"]["status"] = "verified"; forged_delivery["stages"]["delivery"]["evidence_context"] = "test_only"; forged_delivery["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged_delivery.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError): validate_production_run_manifest(forged_delivery)
            validate_production_run_manifest(manifest)
            self.assertEqual(manifest["stages"]["phase18a"]["evidence_context"], "test_only")
            self.assertEqual(manifest["stages"]["audio_captions"]["status"], "verified")
            self.assertEqual(manifest["stages"]["style_hdr_qc"]["status"], "pending")
            self.assertEqual(manifest["stages"]["delivery"]["status"], "dry_run")
            self.assertEqual(manifest["next_action"], "await_live_grade_or_visual_qc")
            for stage_name, kind, field, value in (("audio_captions", "audio_caption_execution_receipt", "audio_evidence_manifest_sha256", "a" * 64), ("style_hdr_qc", "grade_execution_receipt", "hdr_grade_plan_sha256", "b" * 64), ("delivery", "delivery_execution_receipt", "status", "pending")):
                forged = copy.deepcopy(manifest)
                row = next(row for row in forged["stages"][stage_name]["artifacts"] if row["artifact_kind"] == kind)
                artifact = json.loads(row["artifact_json"]); artifact[field] = value
                if field != "status": artifact[f"{kind}_sha256"] = canonical_sha256({k: v for k, v in artifact.items() if k != f"{kind}_sha256"})
                row["artifact_json"] = json.dumps(artifact, sort_keys=True, separators=(",", ":")); row["artifact_sha256"] = canonical_sha256(artifact)
                forged["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "production_run_manifest_sha256"})
                with self.assertRaises(BlueprintError, msg=f"tamper accepted: {stage_name}.{kind}.{field}"):
                    validate_production_run_manifest(forged)
        finally:
            a.tearDown()
        forged = copy.deepcopy(manifest); forged["stages"]["delivery"] = {"status": "verified", "artifacts": [{"run_id": forged["run_id"], "state": "attached", "artifact_kind": "forged", "artifact_json": "{}", "artifact_sha256": canonical_sha256({}), "source": "system", "reason": None}], "gaps": [], "evidence_context": "test_only"}; forged["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(forged)

    def test_phase19_b2_live_import_reaches_delivery_next_action(self):
        # A complete external live grade receipt + verified strict visual QC
        # makes style_hdr_qc verified, so the B2 deadlock is broken and the
        # route advances past the grade gate into delivery next_actions.
        manifest, bundle = self._phase18a_ready(run_id="run-b2-live-delivery")
        a, runtime, bound, request, executed = self._phase18a_executed(manifest, bundle)
        try:
            manifest = attach_phase18a_artifacts(manifest, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed})
            ctx = {"executed_receipt": executed, "request": request, "bound": bound, "inventory": runtime, "handoff": a._handoff(), "phase17": a.phase17}
            evidence = self._b1_evidence(ctx)
            finishing = self._b1_finishing(ctx, evidence)
            approval = self._b1_approval(ctx, evidence, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
            b1_request, b1_receipt, b1_approval = self._b1_apply_bundle(ctx, evidence, finishing, approval)
            manifest = attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": b1_approval, "request": b1_request, "receipt": b1_receipt})
            self.assertEqual(manifest["stages"]["audio_captions"]["status"], "verified")
            self.assertEqual(manifest["next_action"], "await_live_grade_or_visual_qc")

            b2 = self._b2_live_bundle(ctx)
            manifest = attach_phase18b2_artifacts(manifest, b2)
            self.assertEqual(manifest["stages"]["style_hdr_qc"]["status"], "verified")
            self.assertEqual(manifest["stages"]["style_hdr_qc"]["evidence_context"], "test_only")
            self.assertNotEqual(manifest["next_action"], "await_live_grade_or_visual_qc")
            self.assertEqual(manifest["next_action"], "await_approval:final_review")
            validate_production_run_manifest(manifest)

            manifest = record_approval(manifest, "final_review", approved=True)
            self.assertEqual(manifest["next_action"], "attach_delivery_dry_run_artifacts")
            self.assertEqual(manifest["stages"]["delivery"]["status"], "pending")
            self.assertEqual(manifest["stages"]["delivery"]["artifacts"], [])
            validate_production_run_manifest(manifest)

            out = Path(self.temp.name) / "delivery-live"
            out.mkdir()
            profile = build_delivery_profile(ctx, profile_id="p19-live", output_root=str(out), container="mov", codec="ProRes422HQ", resolution={"width": 1920, "height": 1080}, fps={"numerator": 24, "denominator": 1}, color_space="Rec.2020 PQ", hdr_metadata={"transfer": "PQ", "mastering": "local"})
            delivery_request = build_delivery_execution_request(ctx, profile, b2["grade_plan"], b2["qc"], b2["style_card"], b2["grade_receipt"], b2["grade_request"], mode="dry_run")
            settings = delivery_request["steps"][1]["params"]["settings"]
            delivery_responses = [{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}, {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}]
            delivery_receipt = build_delivery_execution_receipt(delivery_request, ctx, profile, b2["grade_plan"], b2["qc"], b2["style_card"], b2["grade_receipt"], b2["grade_request"], responses=delivery_responses, status="dry_run")
            manifest = attach_phase18b2_delivery_artifacts(manifest, {"profile": profile, "grade_plan": b2["grade_plan"], "style_card": b2["style_card"], "grade_execution": b2["grade_receipt"], "grade_request": b2["grade_request"], "qc": b2["qc"], "request": delivery_request, "receipt": delivery_receipt})
            self.assertEqual(manifest["stages"]["delivery"]["status"], "dry_run")
            self.assertEqual(manifest["next_action"], "await_delivery_readback")
            validate_production_run_manifest(manifest)
        finally:
            a.tearDown()

    def test_delivery_stage_state_machine_empty_and_occupied_regression(self):
        # Empty delivery stage after final_review approval must open the exact
        # one-shot attach boundary; every occupied receipt state (dry_run /
        # pending / failed) must project a deterministic readback next_action
        # and never re-open attach, because the Phase 21E gate forbids
        # overwriting attached artifacts.
        manifest, bundle = self._phase18a_ready(run_id="run-delivery-state-machine")
        a, runtime, bound, request, executed = self._phase18a_executed(manifest, bundle)
        try:
            manifest = attach_phase18a_artifacts(manifest, {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed})
            ctx = {"executed_receipt": executed, "request": request, "bound": bound, "inventory": runtime, "handoff": a._handoff(), "phase17": a.phase17}
            evidence = self._b1_evidence(ctx)
            finishing = self._b1_finishing(ctx, evidence)
            approval = self._b1_approval(ctx, evidence, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
            b1_request, b1_receipt, b1_approval = self._b1_apply_bundle(ctx, evidence, finishing, approval)
            manifest = attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": b1_approval, "request": b1_request, "receipt": b1_receipt})
            b2 = self._b2_live_bundle(ctx)
            manifest = attach_phase18b2_artifacts(manifest, b2)
            manifest = record_approval(manifest, "final_review", approved=True)
            self.assertEqual(manifest["stages"]["delivery"]["status"], "pending")
            self.assertEqual(manifest["stages"]["delivery"]["artifacts"], [])
            self.assertEqual(manifest["next_action"], "attach_delivery_dry_run_artifacts")
            validate_production_run_manifest(manifest)

            out = Path(self.temp.name) / "delivery-state-machine"
            out.mkdir()
            profile = build_delivery_profile(ctx, profile_id="p19-state-machine", output_root=str(out), container="mov", codec="ProRes422HQ", resolution={"width": 1920, "height": 1080}, fps={"numerator": 24, "denominator": 1}, color_space="Rec.2020 PQ", hdr_metadata={"transfer": "PQ", "mastering": "local"})
            delivery_request = build_delivery_execution_request(ctx, profile, b2["grade_plan"], b2["qc"], b2["style_card"], b2["grade_receipt"], b2["grade_request"], mode="dry_run")
            settings = delivery_request["steps"][1]["params"]["settings"]
            cases = {
                "dry_run": ([{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}, {"valid": True, "unknown_keys": [], "errors": [], "settings": settings}], None),
                "pending": ([{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}], None),
                "failed": ([{"capabilities": {}, "settings": {}, "matrix": {}, "quick_export": {}}, {"error": {"message": "vendor refused render validation", "code": "E_RENDER_REFUSED", "category": "permission", "retryable": False}}], "vendor refused render validation"),
            }
            for receipt_status, (responses, failure_reason) in cases.items():
                with self.subTest(receipt_status=receipt_status):
                    receipt = build_delivery_execution_receipt(delivery_request, ctx, profile, b2["grade_plan"], b2["qc"], b2["style_card"], b2["grade_receipt"], b2["grade_request"], responses=responses, status=receipt_status, failure_reason=failure_reason)
                    attached = attach_phase18b2_delivery_artifacts(manifest, {"profile": profile, "grade_plan": b2["grade_plan"], "style_card": b2["style_card"], "grade_execution": b2["grade_receipt"], "grade_request": b2["grade_request"], "qc": b2["qc"], "request": delivery_request, "receipt": receipt})
                    self.assertEqual(attached["stages"]["delivery"]["status"], receipt_status)
                    self.assertTrue(attached["stages"]["delivery"]["artifacts"])
                    self.assertEqual(attached["next_action"], "await_delivery_readback")
                    self.assertNotEqual(attached["next_action"], "attach_delivery_dry_run_artifacts")
                    validate_production_run_manifest(attached)
        finally:
            a.tearDown()

    def test_remake_requires_strict_reference_bundle_not_mechanical_only(self):
        with self.assertRaises(BlueprintError):
            create_production_run(
                self.temp.name,
                run_id="run-remake-missing",
                mode="remake",
                production_profile="story_montage",
                entry_artifact={"mechanical_analysis": {}},
                inventory=self.inventory,
                execution_context="test_only",
            )

    def test_hybrid_create_resume_roundtrip_keeps_strict_binding(self):
        manifest = self._create("hybrid", "story_montage", "run-hybrid-roundtrip")
        validate_production_run_manifest(manifest)
        self.assertEqual(manifest["mode"], "hybrid")
        entry = json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])
        self.assertEqual(set(entry), {"brief", "mechanical_analysis", "frame_review"})
        manifest = record_approval(manifest, "intake", approved=True)
        bundle = self._phase17_bundle(manifest)
        manifest = attach_phase17_review(manifest, bundle)
        target = json.loads(next(row for row in manifest["stages"]["candidate_review"]["artifacts"] if row["artifact_kind"] == "candidate_review_target")["artifact_json"])
        self.assertEqual(target["strict_reference_binding"]["reference_frame_review_sha256"], entry["frame_review"]["reference_frame_review_sha256"])
        self.assertEqual(target["strict_reference_binding"]["mechanical_analysis_sha256"], entry["mechanical_analysis"]["reference_mechanical_analysis_sha256"])
        manifest = record_approval(manifest, "candidate_review", approved=True)
        manifest = record_approval(manifest, "rough_cut", approved=True)
        validate_production_run_manifest(manifest)
        self.assertEqual(manifest["next_action"], "attach_phase18a_execution_artifacts")
        path = Path(self.temp.name) / manifest["run_id"] / "manifest.json"
        save_production_run(path, manifest)
        resumed = resume_production_run(path)
        validate_production_run_manifest(resumed)
        self.assertEqual(resumed["mode"], "hybrid")
        self.assertEqual(resumed["trust_chain"]["slot_map_sha256"], manifest["trust_chain"]["slot_map_sha256"])

    def test_hybrid_manifest_tamper_and_dropped_strict_receipt_rejected(self):
        manifest = self._create("hybrid", "story_montage", "run-hybrid-tamper")
        manifest = record_approval(manifest, "intake", approved=True)
        manifest = attach_phase17_review(manifest, self._phase17_bundle(manifest))
        mode_tamper = copy.deepcopy(manifest)
        mode_tamper["mode"] = "create"
        mode_tamper["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in mode_tamper.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(mode_tamper)
        receipt_tamper = copy.deepcopy(manifest)
        blueprint_row = next(row for row in receipt_tamper["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")
        blueprint = json.loads(blueprint_row["artifact_json"])
        blueprint["reference_extension"]["strict_review_receipt_sha256"] = "a" * 64
        blueprint_row["artifact_json"] = json.dumps(blueprint, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        blueprint_row["artifact_sha256"] = canonical_sha256(blueprint)
        receipt_tamper["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in receipt_tamper.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(receipt_tamper)

    def test_hybrid_entry_shape_and_mechanical_only_rejected(self):
        with self.assertRaises(BlueprintError):
            create_production_run(self.temp.name, run_id="run-hybrid-missing-review", mode="hybrid", production_profile="story_montage", entry_artifact={"brief": self._brief("story_montage"), "mechanical_analysis": self._strict_remake_entry()["mechanical_analysis"]}, inventory=self.inventory, execution_context="test_only")
        with self.assertRaises(BlueprintError):
            create_production_run(self.temp.name, run_id="run-hybrid-extra-key", mode="hybrid", production_profile="story_montage", entry_artifact={**self._hybrid_entry(), "structure": copy.deepcopy(FIXTURE["structure"])}, inventory=self.inventory, execution_context="test_only")

    def test_hybrid_forged_review_and_profile_mismatch_rejected(self):
        forged = self._hybrid_entry()
        forged["frame_review"] = self._strict_remake_entry(tag="other")["frame_review"]
        with self.assertRaises(BlueprintError):
            create_production_run(self.temp.name, run_id="run-hybrid-forged", mode="hybrid", production_profile="story_montage", entry_artifact=forged, inventory=self.inventory, execution_context="test_only")
        wrong_profile = self._hybrid_entry()
        wrong_profile["brief"] = self._brief("talking_head", suffix="wrong-profile")
        with self.assertRaises(BlueprintError):
            create_production_run(self.temp.name, run_id="run-hybrid-profile", mode="hybrid", production_profile="story_montage", entry_artifact=wrong_profile, inventory=self.inventory, execution_context="test_only")

    def test_hybrid_wrong_inventory_rejected(self):
        bad_inventory = copy.deepcopy(self.inventory)
        bad_inventory["clips"][0]["relative_path"] = "tampered.mp4"
        with self.assertRaises(Exception):
            create_production_run(self.temp.name, run_id="run-hybrid-inventory", mode="hybrid", production_profile="story_montage", entry_artifact=self._hybrid_entry(), inventory=bad_inventory, execution_context="test_only")

    def _swap_entry_artifact(self, manifest, new_entry):
        tampered = copy.deepcopy(manifest)
        row = tampered["stages"]["entry"]["artifacts"][0]
        row["artifact_json"] = json.dumps(new_entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        row["artifact_sha256"] = canonical_sha256(new_entry)
        tampered["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "production_run_manifest_sha256"})
        return tampered

    def test_hybrid_entry_swap_before_phase17_rejected_in_memory_and_on_resume(self):
        manifest = self._create("hybrid", "story_montage", "run-hybrid-swap")
        validate_production_run_manifest(manifest)
        replacement = self._hybrid_entry("story_montage", tag="other", brief_suffix="swapped")
        swapped = self._swap_entry_artifact(manifest, replacement)
        with self.assertRaises(BlueprintError): validate_production_run_manifest(swapped)
        manifest_path = Path(self.temp.name) / manifest["run_id"] / "manifest.json"
        manifest_path.write_text(json.dumps(swapped, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")
        with self.assertRaises(BlueprintError): resume_production_run(manifest_path)
        unmodified = self._create("hybrid", "story_montage", "run-hybrid-swap-control")
        with self.assertRaises(BlueprintError): save_production_run(Path(self.temp.name) / unmodified["run_id"] / "manifest.json", swapped)

    def test_hybrid_entry_brief_only_swap_rejected(self):
        manifest = self._create("hybrid", "story_montage", "run-hybrid-brief-swap")
        replacement = self._hybrid_entry("story_montage", tag="reference", brief_suffix="swapped")
        self.assertEqual(replacement["mechanical_analysis"], json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])["mechanical_analysis"])
        swapped = self._swap_entry_artifact(manifest, replacement)
        with self.assertRaises(BlueprintError): validate_production_run_manifest(swapped)
        fresh = create_production_run(self.temp.name, run_id="run-hybrid-brief-swap-fresh", mode="hybrid", production_profile="story_montage", entry_artifact=replacement, inventory=self.inventory, execution_context="test_only")
        validate_production_run_manifest(fresh)
        self.assertNotEqual(fresh["trust_chain"]["blueprint_sha256"], manifest["trust_chain"]["blueprint_sha256"])

    def test_create_and_remake_entry_swap_rejected(self):
        for mode in ("create", "discover", "remake", "hybrid"):
            run_id = f"run-swap-{mode}"
            manifest = self._create(mode, "story_montage", run_id)
            replacement = self._alternative_entry(mode)
            swapped = self._swap_entry_artifact(manifest, replacement)
            with self.assertRaises(BlueprintError):
                validate_production_run_manifest(swapped)
            fresh = create_production_run(self.temp.name, run_id=f"{run_id}-fresh", mode=mode, production_profile="story_montage", entry_artifact=replacement, inventory=self.inventory, execution_context="test_only")
            validate_production_run_manifest(fresh)
            self.assertNotEqual(fresh["trust_chain"]["blueprint_sha256"], manifest["trust_chain"]["blueprint_sha256"])
            validate_production_run_manifest(manifest)

    def test_extra_ignored_artifact_in_entry_or_coverage_stage_rejected(self):
        manifest = self._create()
        entry_extra = copy.deepcopy(manifest["stages"]["entry"]["artifacts"][0])
        entry_extra["artifact_kind"] = "phase19.entry.review_note"
        tampered = copy.deepcopy(manifest)
        tampered["stages"]["entry"]["artifacts"].append(entry_extra)
        tampered["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(tampered)
        coverage_extra = copy.deepcopy(manifest["stages"]["coverage"]["artifacts"][0])
        coverage_extra["artifact_kind"] = "coverage_report.summary"
        tampered = copy.deepcopy(manifest)
        tampered["stages"]["coverage"]["artifacts"].append(coverage_extra)
        tampered["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(tampered)
        validate_production_run_manifest(manifest)

    def test_hybrid_target_missing_or_wrong_reference_artifacts_rejected(self):
        manifest = self._create("hybrid", "story_montage", "run-hybrid-target")
        blueprint = json.loads(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"])
        candidates = json.loads(next(row for row in manifest["stages"]["candidate_set"]["artifacts"] if row["artifact_kind"] == "candidate_set")["artifact_json"])
        with self.assertRaises(BlueprintError):
            build_candidate_review_target(blueprint, candidates, self.inventory)
        other = self._strict_remake_entry(tag="other")
        with self.assertRaises(BlueprintError):
            build_candidate_review_target(blueprint, candidates, self.inventory, reference_mechanical_analysis=other["mechanical_analysis"], reference_frame_review=other["frame_review"])

    def test_hybrid_full_phase17_bundle_attaches_and_dry_run_prepare_forward(self):
        manifest, bundle = self._phase18a_ready(run_id="run-hybrid-p18a", mode="hybrid")
        for name in ("slot_map", "edit_plan", "phase17_handoff"):
            self.assertEqual(manifest["stages"][name]["status"], "verified")
            self.assertEqual(manifest["stages"][name]["evidence_context"], "test_only")
        self.assertTrue(manifest["trust_chain"]["slot_map_sha256"] and manifest["trust_chain"]["deterministic_edit_plan_sha256"] and manifest["trust_chain"]["phase17_execution_handoff_sha256"])
        a, runtime = self._phase18a_runtime(manifest, bundle)
        try:
            prepared = prepare_phase18a_dry_run(manifest, runtime)
            validate_production_run_manifest(prepared)
            self.assertEqual(prepared["stages"]["phase18a"]["status"], "pending")
            self.assertEqual(prepared["next_action"], "attach_phase18a_execution_artifacts")
        finally:
            a.tearDown()

    def test_create_and_discover_entries_reject_reference_keys(self):
        with self.assertRaises(BlueprintError):
            create_production_run(self.temp.name, run_id="run-create-leak", mode="create", production_profile="story_montage", entry_artifact={"brief": self._brief("story_montage"), "mechanical_analysis": self._strict_remake_entry()["mechanical_analysis"]}, inventory=self.inventory, execution_context="test_only")
        directions = discover_directions(self.inventory)
        with self.assertRaises(BlueprintError):
            create_production_run(self.temp.name, run_id="run-discover-leak", mode="discover", production_profile="story_montage", entry_artifact={"direction": directions[0], "structure": copy.deepcopy(FIXTURE["structure"]), "slots": copy.deepcopy(FIXTURE["slots"]), "frame_review": self._strict_remake_entry()["frame_review"]}, inventory=self.inventory, execution_context="test_only")

    def test_route_swap_and_manifest_outer_resign_rejected(self):
        manifest = self._create()
        tampered = copy.deepcopy(manifest)
        tampered["production_profile"] = "talking_head"
        tampered["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(tampered)
        tampered = copy.deepcopy(manifest)
        row = next(row for row in tampered["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")
        blueprint = json.loads(row["artifact_json"]); blueprint["blueprint_id"] = "outer-resigned"
        row["artifact_json"] = json.dumps(blueprint, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        row["artifact_sha256"] = canonical_sha256(blueprint)
        tampered["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(tampered)

    def test_cross_run_artifact_and_absolute_path_are_rejected(self):
        first = self._create(run_id="run-first")
        second = self._create(run_id="run-second")
        imported = copy.deepcopy(first["stages"]["blueprint"]["artifacts"][0])
        imported["run_id"] = "run-first"
        second["stages"]["blueprint"]["artifacts"][0] = imported
        second["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in second.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(second)
        with self.assertRaises(BlueprintError): create_production_run(self.temp.name, run_id="run-/tmp/escape", mode="create", production_profile="story_montage", entry_artifact={"brief": self._brief("story_montage")}, inventory=self.inventory, execution_context="test_only")

    def test_pending_cannot_be_relabelled_complete_and_duplicate_run_is_rejected(self):
        manifest = self._create(run_id="run-duplicate")
        tampered = copy.deepcopy(manifest); tampered["current_stage"] = "complete"; tampered["next_action"] = "complete"
        tampered["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in tampered.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(tampered)
        with self.assertRaises(BlueprintError): self._create(run_id="run-duplicate")

    def test_create_production_run_fail_clean_removes_empty_target_and_allows_retry(self):
        run_root = Path(self.temp.name)
        with mock.patch("scripts.production_run._atomic_write_manifest", side_effect=OSError("injected write failure")):
            with self.assertRaises(OSError) as raised: self._create(run_id="run-fail-clean")
        self.assertEqual(str(raised.exception), "injected write failure")
        self.assertFalse((run_root / "run-fail-clean").exists())
        manifest = self._create(run_id="run-fail-clean")
        self.assertTrue((run_root / "run-fail-clean" / "manifest.json").is_file())
        validate_production_run_manifest(manifest)

    def test_create_production_run_fail_clean_never_removes_non_empty_target(self):
        def inject_write(path, manifest, allow_existing):
            (path.parent / "leftover.bin").write_bytes(b"keep me")
            raise OSError("injected write failure after partial artifact")
        with mock.patch("scripts.production_run._atomic_write_manifest", side_effect=inject_write):
            with self.assertRaises(OSError): self._create(run_id="run-fail-nonempty")
        leftover = Path(self.temp.name) / "run-fail-nonempty"
        self.assertTrue(leftover.is_dir())
        self.assertTrue((leftover / "leftover.bin").read_bytes() == b"keep me")
        with self.assertRaises(BlueprintError): self._create(run_id="run-fail-nonempty")
        self.assertTrue((leftover / "leftover.bin").exists())

    def test_create_production_run_preserves_existing_duplicate_directory(self):
        run_root = Path(self.temp.name)
        target = run_root / "run-keep-existing"
        target.mkdir()
        marker = target / "user-notes.txt"; marker.write_text("user content")
        with self.assertRaises(BlueprintError): self._create(run_id="run-keep-existing")
        self.assertTrue(target.is_dir()); self.assertEqual(marker.read_text(), "user content")
        existing = self._create(run_id="run-duplicate")
        with self.assertRaises(BlueprintError): self._create(run_id="run-duplicate")
        self.assertTrue((run_root / "run-duplicate" / "manifest.json").is_file())
        validate_production_run_manifest(existing)

    def test_approval_revocation_and_checkpoint_tamper_are_fail_closed(self):
        manifest = self._create()
        approved = record_approval(manifest, "intake", approved=True)
        self.assertEqual(next_action(approved), "attach_phase17_strict_review")
        revoked = record_approval(approved, "intake", approved=False)
        self.assertEqual(next_action(revoked), "await_approval:intake")
        checkpointed = save_checkpoint(revoked)
        validate_production_run_manifest(checkpointed)
        broken = copy.deepcopy(checkpointed); broken["checkpoint_history"][0]["next_action"] = "skip-to-delivery"
        broken["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in broken.items() if k != "production_run_manifest_sha256"})
        with self.assertRaises(BlueprintError): validate_production_run_manifest(broken)

    def test_checkpoint_is_historical_and_progress_remains_valid(self):
        manifest = self._create(run_id="run-checkpoint-progress")
        manifest = save_checkpoint(manifest)
        checkpoint = copy.deepcopy(manifest["checkpoint_history"])
        manifest = record_approval(manifest, "intake", approved=True)
        validate_production_run_manifest(manifest)
        manifest = attach_phase17_review(manifest, self._phase17_bundle(manifest))
        validate_production_run_manifest(manifest)
        manifest_path = Path(self.temp.name) / "run-checkpoint-progress" / "manifest.json"
        save_production_run(manifest_path, manifest)
        resumed = __import__("scripts.production_run", fromlist=["resume_production_run"]).resume_production_run(manifest_path)
        self.assertEqual(resumed["checkpoint_history"], checkpoint)
        self.assertEqual(resumed["stages"]["candidate_review"]["status"], "proposed")

    def test_approval_must_follow_current_gate_and_reapproval_is_valid(self):
        early = self._create("create", "story_montage", "run-early-rough-approval")
        with self.assertRaises(BlueprintError): record_approval(early, "rough_cut", approved=True)
        talking = self._create("create", "talking_head", "run-early-transcript-approval")
        with self.assertRaises(BlueprintError): record_approval(talking, "transcript", approved=True)
        clip = self._create("create", "clip_factory", "run-early-final-approval")
        with self.assertRaises(BlueprintError): record_approval(clip, "final_review", approved=True)
        manifest = self._create(run_id="run-reapproval")
        manifest = record_approval(manifest, "intake", approved=True)
        manifest = record_approval(manifest, "intake", approved=False)
        self.assertEqual(manifest["next_action"], "await_approval:intake")
        manifest = record_approval(manifest, "intake", approved=True)
        self.assertEqual(manifest["next_action"], "attach_phase17_strict_review")
        with self.assertRaises(BlueprintError): record_approval(manifest, "rough_cut", approved=False)

    def test_save_is_monotonic_and_rejects_rollback_or_divergent_history(self):
        initial = self._create(run_id="run-monotonic-save")
        manifest_path = Path(self.temp.name) / "run-monotonic-save" / "manifest.json"
        advanced = record_approval(initial, "intake", approved=True)
        save_production_run(manifest_path, advanced)
        with self.assertRaises(BlueprintError): save_production_run(manifest_path, initial)
        divergent = copy.deepcopy(advanced)
        divergent["approval_history"][0]["approved"] = False
        divergent = production_run_module._recompute_manifest(divergent)
        with self.assertRaises(BlueprintError): save_production_run(manifest_path, divergent)
        progressed = attach_phase17_review(advanced, self._phase17_bundle(advanced))
        self.assertEqual(save_production_run(manifest_path, progressed)["run_id"], "run-monotonic-save")
        self.assertEqual(__import__("scripts.production_run", fromlist=["resume_production_run"]).resume_production_run(manifest_path)["stages"]["candidate_review"]["status"], "proposed")

    def test_nonfinite_entry_is_rejected_before_artifact_creation(self):
        brief = self._brief("story_montage"); brief["slots"][0]["target_duration_seconds"] = float("nan")
        with self.assertRaises(Exception):
            create_production_run(self.temp.name, run_id="run-nan", mode="create", production_profile="story_montage", entry_artifact={"brief": brief}, inventory=self.inventory, execution_context="test_only")

    def test_phase17_adapter_requires_intake_approval_and_complete_bundle(self):
        manifest = self._create()
        with self.assertRaises(BlueprintError): attach_phase17_review(manifest, {})
        approved = record_approval(manifest, "intake", approved=True)
        with self.assertRaises(BlueprintError): attach_phase17_review(approved, {"review_target": {}, "review_results": [], "manifests": {}})

    def test_generic_stage_attachment_cannot_bypass_phase_validator(self):
        manifest = self._create()
        with self.assertRaises(BlueprintError):
            attach_stage_artifacts(manifest, "audio_captions", [{"forged": True}])

    def test_phase19_b1_generate_bundle_attaches_pending_and_resumes(self):
        manifest, ctx, a = self._phase18b1_ready(run_id="run-b1-generate", profile="talking_head")
        try:
            evidence = self._b1_evidence(ctx)
            caption = self._b1_caption_plan(ctx, evidence)
            request, receipt, approval = self._b1_generate_bundle(ctx, evidence, caption)
            self.assertEqual(receipt["status"], "generated_pending_review")
            attached = attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": approval, "request": request, "receipt": receipt})
            validate_production_run_manifest(attached)
            stage = attached["stages"]["audio_captions"]
            self.assertEqual(stage["status"], "pending")
            self.assertEqual(stage["evidence_context"], "pending_review")
            self.assertNotEqual(stage["status"], "verified")
            self.assertEqual(attached["next_action"], "attach_phase18b1_artifacts")
            self.assertEqual([gap["code"] for gap in attached["gaps"]], ["audio-caption-review-pending"])
            kinds = {row["artifact_kind"] for row in stage["artifacts"] if row["state"] == "attached"}
            self.assertEqual(kinds, {"audio_evidence_manifest", "caption_plan", "audio_approval_bundle", "audio_caption_execution_request", "audio_caption_execution_receipt"})
            self.assertEqual(attached["trust_chain"]["caption_plan_sha256"], caption["caption_plan_sha256"])
            self.assertEqual(attached["trust_chain"]["audio_execution_receipt_sha256"], receipt["audio_caption_execution_receipt_sha256"])
            manifest_path = Path(self.temp.name) / "run-b1-generate" / "manifest.json"
            save_production_run(manifest_path, attached)
            resumed = resume_production_run(manifest_path)
            validate_production_run_manifest(resumed)
            self.assertEqual(resumed["stages"]["audio_captions"]["status"], "pending")
            self.assertEqual(resumed["stages"]["audio_captions"]["evidence_context"], "pending_review")
            self.assertEqual(resumed["next_action"], "attach_phase18b1_artifacts")
            self.assertNotEqual(resumed["stages"]["audio_captions"]["status"], "verified")
        finally:
            a.tearDown()

    def test_phase19_b1_apply_bundle_still_attaches_verified(self):
        manifest, ctx, a = self._phase18b1_ready(run_id="run-b1-apply")
        try:
            evidence = self._b1_evidence(ctx)
            finishing = self._b1_finishing(ctx, evidence)
            request, receipt, approval = self._b1_apply_bundle(ctx, evidence, finishing)
            self.assertEqual(receipt["status"], "applied_verified")
            attached = attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": approval, "request": request, "receipt": receipt})
            validate_production_run_manifest(attached)
            self.assertEqual(attached["stages"]["audio_captions"]["status"], "verified")
            self.assertEqual(attached["stages"]["audio_captions"]["evidence_context"], "test_only")
            self.assertEqual(attached["next_action"], "await_live_grade_or_visual_qc")
        finally:
            a.tearDown()

    def test_phase19_b1_cross_subject_and_shape_mismatches_fail_closed(self):
        manifest, ctx, a = self._phase18b1_ready(run_id="run-b1-reject", profile="talking_head")
        try:
            evidence = self._b1_evidence(ctx)
            caption = self._b1_caption_plan(ctx, evidence)
            finishing = self._b1_finishing(ctx, evidence)
            caption_approval = self._b1_approval(ctx, evidence, "caption_plan", caption["caption_plan_sha256"])
            finishing_approval = self._b1_approval(ctx, evidence, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
            gen_request, gen_receipt, _ = self._b1_generate_bundle(ctx, evidence, caption)
            app_request, app_receipt, _ = self._b1_apply_bundle(ctx, evidence, finishing)
            dry_request, dry_receipt = self._b1_dry_run_bundle(ctx, evidence, finishing)
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": finishing_approval, "request": gen_request, "receipt": gen_receipt})
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": caption_approval, "request": app_request, "receipt": app_receipt})
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": finishing, "approval_bundle": caption_approval, "request": gen_request, "receipt": gen_receipt})
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": finishing, "approval_bundle": finishing_approval, "request": app_request, "receipt": app_receipt})
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": finishing_approval, "request": dry_request, "receipt": dry_receipt})
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": None, "request": gen_request, "receipt": gen_receipt})
            with self.assertRaises(BlueprintError):
                attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": None, "request": app_request, "receipt": app_receipt})
        finally:
            a.tearDown()

    def test_phase19_b1_outer_resign_and_attached_replay_fail_closed(self):
        manifest, ctx, a = self._phase18b1_ready(run_id="run-b1-replay", profile="talking_head")
        try:
            evidence = self._b1_evidence(ctx)
            caption = self._b1_caption_plan(ctx, evidence)
            finishing = self._b1_finishing(ctx, evidence)
            finishing_approval = self._b1_approval(ctx, evidence, "audio_finishing_plan", finishing["audio_finishing_plan_sha256"])
            request, receipt, approval = self._b1_generate_bundle(ctx, evidence, caption)
            attached = attach_phase18b1_artifacts(manifest, {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": approval, "request": request, "receipt": receipt})
            validate_production_run_manifest(attached)
            forged = copy.deepcopy(attached)
            forged["stages"]["audio_captions"]["status"] = "verified"
            forged["stages"]["audio_captions"]["evidence_context"] = "test_only"
            forged["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError):
                validate_production_run_manifest(forged)
            forged = copy.deepcopy(attached)
            row = next(row for row in forged["stages"]["audio_captions"]["artifacts"] if row["artifact_kind"] == "audio_approval_bundle")
            row["artifact_json"] = json.dumps(finishing_approval, sort_keys=True, separators=(",", ":"))
            row["artifact_sha256"] = canonical_sha256(finishing_approval)
            forged["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError):
                validate_production_run_manifest(forged)
            forged = copy.deepcopy(attached)
            forged["stages"]["audio_captions"]["artifacts"] = [row for row in forged["stages"]["audio_captions"]["artifacts"] if row["artifact_kind"] != "caption_plan"]
            forged["production_run_manifest_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "production_run_manifest_sha256"})
            with self.assertRaises(BlueprintError):
                validate_production_run_manifest(forged)
        finally:
            a.tearDown()


if __name__ == "__main__":
    unittest.main()
