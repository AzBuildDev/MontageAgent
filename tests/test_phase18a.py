from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts.blueprint_match import build_candidate_set
from scripts.candidate_review import build_candidate_frame_manifest, build_candidate_review_result, build_candidate_review_target
from scripts.deterministic_edit_plan import build_deterministic_edit_plan
from scripts.editing_blueprint import BlueprintError, canonical_sha256, validate_blueprint
from scripts.phase17_contracts import build_quality_artifact
from scripts.resolve_execution import (
    _validate_append_response,
    _validate_track_creation_receipts,
    _expected_after_snapshot,
    build_bound_resolve_edit_plan,
    build_duplicate_handshake,
    build_duplicate_intent_request,
    build_executed_execution_receipt,
    build_pending_execution_receipt,
    build_resolve_execution_request,
    build_resolve_media_inventory,
    build_timeline_snapshot,
    validate_duplicate_handshake,
    validate_duplicate_intent_request,
    validate_picture_repair_receipt,
    validate_resolve_execution_receipt,
    validate_resolve_execution_request,
    validate_resolve_media_inventory,
)
from scripts.slot_map import compile_slot_map_from_reviews
from tests.test_phase16 import FIXTURE, blueprint_for, inventory_in_temp


class Phase18ATests(unittest.TestCase):
    def setUp(self):
        self.temp, self.db, self.inventory = inventory_in_temp()
        self.blueprint = blueprint_for(self.inventory, {"id": "r", "field": "environment.context", "accepted_values": ["outdoor", "indoor"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}, target=1.5)
        self.candidate_set = build_candidate_set(self.blueprint, self.inventory, top_k=2)
        self.target_artifact = build_candidate_review_target(self.blueprint, self.candidate_set, self.inventory)
        self.target = self.target_artifact["targets"][0]
        self.frame1 = Path(self.temp.name) / "frame-1.jpg"; self.frame1.write_bytes(b"frame-one")
        self.frame2 = Path(self.temp.name) / "frame-2.jpg"; self.frame2.write_bytes(b"frame-two")
        self.manifest = build_candidate_frame_manifest(self.target, frame_paths=[str(self.frame1), str(self.frame2)], frame_times=[self.target["source_start_seconds"], self.target["source_start_seconds"] + 0.25], frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "review-duplicate", "timeline_item_id": "review-item", "picture_repair_marker_id": "review-repair", "picture_repair_receipt_sha256": "d" * 64})
        self.analysis = {"audio_status": "audio_not_reviewed", "slot_reasoning": "frames show the selected outdoor opening", "transition_notes": "cut after motion resolves", "frames": [{"index": 1, "read": True, "observation": "snow and person visible"}, {"index": 2, "read": True, "observation": "person continues walking"}], "shots": [{"shot_id": "shot-1", "frame_indices": [1, 2], "subject": "person", "action": "walking", "timing": "opening", "composition": "wide", "movement": "forward", "lighting": "daylight", "quality_control": "sharp", "editorial_use": "opening"}]}
        self.quality_path = Path(self.temp.name) / "quality.json"
        self.quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": self.manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(self.analysis), "frame_count": 2}), encoding="utf-8")
        self.quality = build_quality_artifact(self.manifest, self.analysis, sidecar_path=str(self.quality_path))
        self.result = build_candidate_review_result(self.target, self.manifest, self.analysis, quality_artifact=self.quality)
        self.phase17 = {"blueprint": self.blueprint, "candidate_set": self.candidate_set, "review_target": self.target_artifact, "review_results": [self.result], "manifests": {self.target["candidate_id"]: self.manifest}, "slot_map": None, "plan": None, "inventory": self.inventory}
        self.phase17["slot_map"] = compile_slot_map_from_reviews(self.blueprint, self.candidate_set, self.target_artifact, [self.result], {self.target["candidate_id"]: self.manifest}, self.inventory)
        self.phase17["plan"] = build_deterministic_edit_plan(self.blueprint, self.phase17["slot_map"])
        self.root = Path(self.temp.name) / "media"; self.root.mkdir()
        self.original = build_timeline_snapshot("original-id", "Original", timeline_index=1, tracks=[])
        self.intent = build_duplicate_intent_request(plan_id=self.phase17["plan"]["plan_id"], original_timeline_id="original-id", original_timeline_name="Original", requested_duplicate_name=f"Original {self.phase17['plan']['plan_id']}")
        self.duplicate = build_timeline_snapshot("real-duplicate-id", self.intent["requested_duplicate_name"], timeline_index=2, tracks=[])
        self.timeline_list = {"timelines": [{"name": self.original["timeline_name"], "id": self.original["timeline_id"], "index": self.original["timeline_index"]}, {"name": self.duplicate["timeline_name"], "id": self.duplicate["timeline_id"], "index": self.duplicate["timeline_index"]}]}
        self.handshake = build_duplicate_handshake(self.intent, project_id="project-1", original_snapshot=self.original, duplicate_snapshot=self.duplicate, mcp_response={"success": True, "name": self.duplicate["timeline_name"]}, timeline_list_readback=self.timeline_list)
        relative = self.target["relative_path"]
        self.media_path = (self.root / relative).resolve(); self.media_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_path.write_bytes(b"synthetic media")
        self.media_row = {"resolve_media_pool_item_id": "resolve-media-1", "absolute_path": str(self.media_path), "source_sha256": self.target["source_sha256"], "clip_id": self.target["clip_id"], "attempt_id": self.target["attempt_id"], "segment_index": self.target["segment_index"], "source_fps": {"numerator": 30000, "denominator": 1001}, "duration_frames": 300}
        self.runtime = self._make_runtime()

    def tearDown(self):
        self.temp.cleanup()

    def _make_runtime(self, *, original=None, duplicate=None, media_rows=None, timeline_fps=None, relative_path=None):
        original = original or self.original; duplicate = duplicate or self.duplicate
        intent = self.intent
        if relative_path is not None:
            mutated = copy.deepcopy(self.phase17); mutated["review_target"] = copy.deepcopy(self.target_artifact); mutated["review_target"]["targets"][0]["relative_path"] = relative_path
            mutated["review_target"]["candidate_review_target_sha256"] = canonical_sha256({k: v for k, v in mutated["review_target"].items() if k != "candidate_review_target_sha256"})
            intent = self.intent
        return build_resolve_media_inventory(self._handoff(), self.phase17, project_id="project-1", project_name="Synthetic", original_snapshot=original, duplicate_snapshot=duplicate, timeline_fps=timeline_fps or {"numerator": 30000, "denominator": 1001}, timecode_base="00:00:00:00", drop_frame=True, media_root=str(self.root), media_pool_rows=media_rows or [self.media_row], duplicate_handshake=self.handshake, duplicate_intent=intent)

    def _handoff(self):
        from scripts.resolve_execution import build_phase17_execution_handoff
        return build_phase17_execution_handoff(self.phase17)

    def _bound_request(self):
        bound = build_bound_resolve_edit_plan(self._handoff(), self.runtime, self.phase17)
        request = build_resolve_execution_request(bound, self._handoff(), self.runtime, self.phase17)
        return bound, request

    def _pending(self):
        bound, request = self._bound_request()
        actual = []
        for index, item in enumerate(bound["expected_structure"]["planned_items"], 1):
            actual.append({"execution_placement_id": item["execution_placement_id"], "timeline_item_id": f"timeline-item-{index}", "media_pool_item_id": item["media_pool_item_id"], "track_type": "video", "track_index": item["track_index"], "item_index": index - 1, "source_start_frame": item["source_start_frame"], "source_end_frame": item["source_end_frame"], "record_start_frame": item["record_start_frame_absolute"], "record_start_frame_relative": item["record_start_frame"], "record_end_frame": item["record_end_frame_absolute"]})
        after = _expected_after_snapshot(self.runtime["duplicate_timeline"], actual)
        pending = build_pending_execution_receipt(request, bound, self._handoff(), self.runtime, self.phase17, mcp_response=self._append_response(actual), actual_items=actual, after_snapshot=after, original_after_snapshot=self.runtime["original_timeline"], track_creation_receipts=self._track_creation_receipts(bound, request))
        return bound, request, actual, after, pending

    def _track_creation_receipts(self, bound, request):
        receipts = []
        for ordinal, row in enumerate(bound["track_creation_steps"], 1):
            add_index = next(index for index, step in enumerate(request["steps"]) if step["action"] == "add_track" and step["params"]["options"]["index"] == row["track_index"])
            current = request["steps"][add_index - 1]; add = request["steps"][add_index]; count = request["steps"][add_index + 1]
            receipts.append({"sequence": ordinal, "target_timeline_id": self.duplicate["timeline_id"], "track_type": "video", "track_index": row["track_index"], "expected_count": row["expected_count"], "current_readback_sequence": current["sequence"], "current_readback": {"name": self.duplicate["timeline_name"], "id": self.duplicate["timeline_id"], "start_frame": 0, "end_frame": 0, "start_timecode": "00:00:00:00"}, "add_track_sequence": add["sequence"], "add_track_response": {"success": True}, "get_track_count_sequence": count["sequence"], "get_track_count_response": {"count": row["expected_count"]}})
        return receipts

    def _append_response(self, actual):
        ids = [item["timeline_item_id"] for item in actual]
        def readback(item_ids, count):
            return {"available": True, "timeline": {"name": self.duplicate["timeline_name"], "id": self.duplicate["timeline_id"]}, "item_count": count, "tracks": {"video": {"track_count": 1 if item_ids else 0, "tracks": [{"track_index": 1, "item_count": len(item_ids), "item_ids": item_ids}] if item_ids else []}, "audio": {"track_count": 0, "tracks": []}, "subtitle": {"track_count": 0, "tracks": []}}, "warnings": []}
        count = len(actual)
        return {"success": True, "count": count, "items": [{"timeline_item_id": item_id, "name": "synthetic"} for item_id in ids], "verified_operation": {"name": "media_pool.append_to_timeline", "preflight": {"ok": True, "current_timeline_available": True, "expected_item_count_delta": count}, "requested": {"mode": "clip_infos", "clip_info_count": count, "expected_count": count}, "execution": {"api": "MediaPool.AppendToTimeline", "attempted": True, "success": True}, "readback": {"before": readback([], 0), "after": readback(ids, count), "before_item_count": 0, "after_item_count": count, "item_count_delta": count, "expected_item_count_delta": count}, "verified": True, "verification_status": "readback_verified", "journal_event": {"type": "timeline.appended", "success": True, "verified": True, "expected_count": count, "item_count_delta": count}}}

    def _repair(self, item, *, action="confirmed_no_change", properties_before=None, properties_after=None, frame="a"):
        base = {"transform": {"Pan": 0.0, "Tilt": 0.0, "ZoomX": 1.0, "ZoomY": 1.0, "ZoomGang": 1.0, "RotationAngle": 0, "AnchorPointX": 0.5, "AnchorPointY": 0.5, "Pitch": 0.0, "Yaw": 0.0, "FlipX": False, "FlipY": False}, "crop": {"CropLeft": 0.0, "CropRight": 0.0, "CropTop": 0.0, "CropBottom": 0.0, "CropSoftness": 0.0, "CropRetain": False}}
        before = copy.deepcopy(properties_before or base); after = copy.deepcopy(properties_after or before)
        custom_data = "phase18a.picture-repair:" + canonical_sha256({"duplicate_timeline_id": self.duplicate["timeline_id"], "timeline_item_id": item["timeline_item_id"], "repair_intent": "post_append_picture_repair"})
        marker_info = {"color": "Blue", "duration": 1, "note": "Phase18A repair", "name": "Phase18A repair", "customData": custom_data}
        relative_frame = item["record_start_frame_relative"]
        marker = {"custom_data": custom_data, "frame": relative_frame, "add_response": {"success": True, "frame": relative_frame}, "get_by_custom_data_response": {"markers": {str(relative_frame): marker_info}}, "get_all_response": {"markers": {str(relative_frame): marker_info}}}
        repair = {"status": "verified", "evidence_origin": "davinci_resolve_pro_live", "duplicate_timeline_id": self.duplicate["timeline_id"], "timeline_item_id": item["timeline_item_id"], "media_pool_item_id": item["media_pool_item_id"], "target": {"timeline_id": self.duplicate["timeline_id"], "timeline_item_id": item["timeline_item_id"]}, "locator": {"track_type": item["track_type"], "track_index": item["track_index"], "item_index": item["item_index"]}, "locator_readback": {"id": item["timeline_item_id"]}, "repair_action": action, "before_frame_sha256": frame * 64, "after_frame_sha256": frame * 64, "marker": marker, "properties_before": before, "properties_after": after, "rotation_confirmed": False, "mirror_confirmed": False, "fit_reason": None}
        repair["picture_repair_receipt_sha256"] = canonical_sha256(repair)
        return repair

    def _phase17_for_blueprint(self, blueprint, ranges=None):
        ranges = ranges or {}
        validate_blueprint(blueprint)
        candidate_set = build_candidate_set(blueprint, self.inventory, top_k=2)
        target_artifact = build_candidate_review_target(blueprint, candidate_set, self.inventory)
        targets = {target["slot_id"]: target for target in target_artifact["targets"] if target["candidate_id"]}
        results = []; manifests = {}
        for slot in blueprint["slots"]:
            target = targets[slot["id"]]
            start, end = ranges.get(slot["id"], (target["source_start_seconds"], target["source_end_seconds"]))
            if slot["id"] in ranges:
                duration = end - start
                start = target["source_start_seconds"]
                end = start + duration
            delta = end - start
            frame_times = [start, start + delta / 2]
            manifest = build_candidate_frame_manifest(target, frame_paths=[str(self.frame1), str(self.frame2)], frame_times=frame_times, frame_origin="resolve_rendered_repaired", use_context="production_accepted", resolve_binding={"duplicate_timeline_id": "review-duplicate", "timeline_item_id": "review-item-" + slot["id"], "picture_repair_marker_id": "review-repair-" + slot["id"], "picture_repair_receipt_sha256": "d" * 64})
            analysis = copy.deepcopy(self.analysis); analysis["slot_reasoning"] = f"frames ground the {slot['id']} selection"; analysis["transition_notes"] = f"cut after {slot['id']} motion resolves"
            quality_path = Path(self.temp.name) / f"quality-{slot['id']}.json"
            quality_path.write_text(json.dumps({"status": "verified", "passed": True, "manifest_sha256": manifest["candidate_frame_manifest_sha256"], "analysis_sha256": canonical_sha256(analysis), "frame_count": 2}), encoding="utf-8")
            quality = build_quality_artifact(manifest, analysis, sidecar_path=str(quality_path))
            result = build_candidate_review_result(target, manifest, analysis, quality_artifact=quality, source_start_seconds=start, source_end_seconds=end)
            results.append(result); manifests[target["candidate_id"]] = manifest
        slot_map = compile_slot_map_from_reviews(blueprint, candidate_set, target_artifact, results, manifests, self.inventory)
        plan = build_deterministic_edit_plan(blueprint, slot_map)
        return {"blueprint": blueprint, "candidate_set": candidate_set, "review_target": target_artifact, "review_results": results, "manifests": manifests, "slot_map": slot_map, "plan": plan, "inventory": self.inventory}

    def _runtime_for_phase17(self, phase17, *, source_fps=None, timeline_fps=None):
        from scripts.resolve_execution import build_phase17_execution_handoff
        handoff = build_phase17_execution_handoff(phase17)
        original = build_timeline_snapshot("original-id", "Original", timeline_index=1, tracks=[])
        intent = build_duplicate_intent_request(plan_id=phase17["plan"]["plan_id"], original_timeline_id="original-id", original_timeline_name="Original", requested_duplicate_name=f"Original {phase17['plan']['plan_id']}")
        duplicate = build_timeline_snapshot("real-duplicate-id-" + phase17["plan"]["plan_id"], intent["requested_duplicate_name"], timeline_index=2, tracks=[])
        timeline_list = {"timelines": [{"name": original["timeline_name"], "id": original["timeline_id"], "index": original["timeline_index"]}, {"name": duplicate["timeline_name"], "id": duplicate["timeline_id"], "index": duplicate["timeline_index"]}]}
        handshake = build_duplicate_handshake(intent, project_id="project-1", original_snapshot=original, duplicate_snapshot=duplicate, mcp_response={"success": True, "name": duplicate["timeline_name"]}, timeline_list_readback=timeline_list)
        rows = []
        seen = set()
        for placement in handoff["placements"]:
            source = placement["source_identity"]
            key = (source["clip_id"], source["attempt_id"], source["segment_index"], source["source_sha256"])
            if key in seen: continue
            seen.add(key)
            path = (self.root / source["relative_path"]).resolve(); path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b"synthetic media")
            rows.append({"resolve_media_pool_item_id": f"resolve-media-{len(rows)+1}", "absolute_path": str(path), "source_sha256": source["source_sha256"], "clip_id": source["clip_id"], "attempt_id": source["attempt_id"], "segment_index": source["segment_index"], "source_fps": source_fps or {"numerator": 30000, "denominator": 1001}, "duration_frames": 300})
        runtime = build_resolve_media_inventory(handoff, phase17, project_id="project-1", project_name="Synthetic", original_snapshot=original, duplicate_snapshot=duplicate, timeline_fps=timeline_fps or {"numerator": 24, "denominator": 1}, timecode_base="00:00:00:00", drop_frame=False, media_root=str(self.root), media_pool_rows=rows, duplicate_handshake=handshake, duplicate_intent=intent)
        return handoff, runtime

    def test_complete_phase17_to_phase18_roundtrip(self):
        bound, request, _, _, pending = self._pending()
        self.assertEqual(request["request_kind"], "post_duplicate_assembly")
        validate_resolve_execution_request(request, bound, self._handoff(), self.runtime, self.phase17)
        validate_resolve_execution_receipt(pending, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_duplicate_intent_has_no_future_id(self):
        validate_duplicate_intent_request(self.intent)
        self.assertFalse(any("duplicate_timeline_id" in step or "future_duplicate_timeline_id" in step for step in self.intent["steps"]))
        forged = copy.deepcopy(self.intent); forged["future_duplicate_timeline_id"] = "future"; forged["resolve_execution_request_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "resolve_execution_request_sha256"})
        with self.assertRaises(Exception): validate_duplicate_intent_request(forged)

    def test_assembly_does_not_reduplicate(self):
        _, request = self._bound_request()
        self.assertNotIn("duplicate", [step["action"] for step in request["steps"]])
        forged = copy.deepcopy(request); forged["steps"].insert(0, {"sequence": 1, "tool": "timeline", "action": "duplicate", "target_timeline_id": "original-id", "params": {"name": self.duplicate["timeline_name"]}, "readback_required": True}); forged["resolve_execution_request_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "resolve_execution_request_sha256"})
        bound, _ = self._bound_request()
        with self.assertRaises(Exception): validate_resolve_execution_request(forged, bound, self._handoff(), self.runtime, self.phase17)

    def test_handshake_binds_real_duplicate_snapshot(self):
        validate_duplicate_handshake(self.handshake, self.intent, project_id="project-1")

    def test_duplicate_index_must_be_bound_to_live_timeline_list(self):
        bad_duplicate = copy.deepcopy(self.duplicate); bad_duplicate["timeline_index"] = 999; bad_duplicate["snapshot_sha256"] = canonical_sha256({k: v for k, v in bad_duplicate.items() if k != "snapshot_sha256"})
        with self.assertRaises(Exception):
            build_duplicate_handshake(self.intent, project_id="project-1", original_snapshot=self.original, duplicate_snapshot=bad_duplicate, mcp_response={"success": True, "name": bad_duplicate["timeline_name"]}, timeline_list_readback=self.timeline_list)
        bad = copy.deepcopy(self.handshake); bad["duplicate_timeline"]["timeline_index"] = 999; bad["duplicate_timeline"]["snapshot_sha256"] = canonical_sha256({k: v for k, v in bad["duplicate_timeline"].items() if k != "snapshot_sha256"}); bad["duplicate_handshake_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "duplicate_handshake_sha256"})
        with self.assertRaises(Exception):
            validate_duplicate_handshake(bad, self.intent, project_id="project-1")

    def test_duplicate_response_failure_name_mismatch_and_extra_id_fail_closed(self):
        for response in (
            {"success": False, "name": self.duplicate["timeline_name"]},
            {"success": True, "name": "wrong-name"},
            {"success": True, "name": self.duplicate["timeline_name"], "id": self.duplicate["timeline_id"]},
        ):
            with self.assertRaisesRegex(BlueprintError, "exact successful timeline.duplicate response"):
                build_duplicate_handshake(self.intent, project_id="project-1", original_snapshot=self.original, duplicate_snapshot=self.duplicate, mcp_response=response, timeline_list_readback=self.timeline_list)
            bad = copy.deepcopy(self.handshake); bad["mcp_response"] = response; bad["mcp_response_sha256"] = canonical_sha256(response); bad["duplicate_handshake_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "duplicate_handshake_sha256"})
            with self.assertRaises(Exception):
                validate_duplicate_handshake(bad, self.intent, project_id="project-1")
        bad = copy.deepcopy(self.handshake); bad["duplicate_timeline"]["timeline_id"] = "unknown-future-id"; bad["duplicate_handshake_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "duplicate_handshake_sha256"})
        with self.assertRaises(Exception): validate_duplicate_handshake(bad, self.intent, project_id="project-1")

    def test_inventory_requires_handshake_not_predicted_duplicate(self):
        with self.assertRaises(Exception): build_resolve_media_inventory(self._handoff(), self.phase17, project_id="project-1", project_name="Synthetic", original_snapshot=self.original, duplicate_snapshot=self.duplicate, timeline_fps={"numerator": 24, "denominator": 1}, timecode_base="00:00:00:00", drop_frame=False, media_root=str(self.root), media_pool_rows=[self.media_row], duplicate_handshake=None, duplicate_intent=self.intent)

    def test_inventory_roundtrip_and_duplicate_snapshot_mismatch(self):
        validate_resolve_media_inventory(self.runtime, self._handoff(), self.phase17)
        bad = copy.deepcopy(self.runtime); bad["duplicate_timeline"]["tracks"] = [{"track_type": "video", "track_index": 1, "items": []}]; bad["duplicate_timeline"]["snapshot_sha256"] = canonical_sha256({k: v for k, v in bad["duplicate_timeline"].items() if k != "snapshot_sha256"}); bad["resolve_media_inventory_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_media_inventory_sha256"})
        with self.assertRaises(Exception): validate_resolve_media_inventory(bad, self._handoff(), self.phase17)

    def test_media_root_traversal_rejected(self):
        bad = copy.deepcopy(self.media_row); bad["absolute_path"] = str((self.root / ".." / "outside.mov").resolve())
        with self.assertRaises(Exception): self._make_runtime(media_rows=[bad])

    def test_relative_source_traversal_rejected_at_handoff(self):
        bad = copy.deepcopy(self.phase17); bad["review_target"] = copy.deepcopy(self.target_artifact); bad["review_target"]["targets"][0]["relative_path"] = "../outside.mov"; bad["review_target"]["candidate_review_target_sha256"] = canonical_sha256({k: v for k, v in bad["review_target"].items() if k != "candidate_review_target_sha256"})
        with self.assertRaises(Exception): self._handoff_from(bad)

    def _handoff_from(self, phase17):
        from scripts.resolve_execution import build_phase17_execution_handoff
        return build_phase17_execution_handoff(phase17)

    def test_duplicate_resolve_media_pool_id_rejected(self):
        second = copy.deepcopy(self.media_row); second["absolute_path"] = str(self.root / "other.mov"); second["resolve_media_pool_item_id"] = self.media_row["resolve_media_pool_item_id"]
        with self.assertRaises(Exception): self._make_runtime(media_rows=[self.media_row, second])

    def test_same_path_different_sha_is_rejected_in_production(self):
        bad = copy.deepcopy(self.media_row); bad["source_sha256"] = "f" * 64
        with self.assertRaises(Exception):
            build_resolve_media_inventory(self._handoff(), self.phase17, project_id="project-1", project_name="Synthetic", original_snapshot=self.original, duplicate_snapshot=self.duplicate, timeline_fps={"numerator": 24, "denominator": 1}, timecode_base="00:00:00:00", drop_frame=False, media_root=str(self.root), media_pool_rows=[bad], duplicate_handshake=self.handshake, duplicate_intent=self.intent, use_context="production", verify_files=True)

    def test_original_equals_duplicate_rejected(self):
        with self.assertRaises(Exception): self._make_runtime(duplicate=self.original)

    def test_occupancy_collision_rejected(self):
        occupied = build_timeline_snapshot("original-id", "Original", timeline_index=1, tracks=[{"track_type": "video", "track_index": 1, "items": [{"timeline_item_id": "existing", "media_pool_item_id": "old-media", "record_start_frame": 0, "record_end_frame": 100}]}])
        duplicate = build_timeline_snapshot("real-duplicate-id", self.duplicate["timeline_name"], timeline_index=2, tracks=occupied["tracks"])
        timeline_list = {"timelines": [{"name": occupied["timeline_name"], "id": occupied["timeline_id"], "index": occupied["timeline_index"]}, {"name": duplicate["timeline_name"], "id": duplicate["timeline_id"], "index": duplicate["timeline_index"]}]}
        handshake = build_duplicate_handshake(self.intent, project_id="project-1", original_snapshot=occupied, duplicate_snapshot=duplicate, mcp_response={"success": True, "name": duplicate["timeline_name"]}, timeline_list_readback=timeline_list)
        runtime = build_resolve_media_inventory(self._handoff(), self.phase17, project_id="project-1", project_name="Synthetic", original_snapshot=occupied, duplicate_snapshot=duplicate, timeline_fps={"numerator": 24, "denominator": 1}, timecode_base="00:00:00:00", drop_frame=False, media_root=str(self.root), media_pool_rows=[self.media_row], duplicate_handshake=handshake, duplicate_intent=self.intent)
        with self.assertRaises(Exception): build_bound_resolve_edit_plan(self._handoff(), runtime, self.phase17)

    def test_locator_item_index_uses_inherited_postflight_track_order(self):
        existing_item = {"timeline_item_id": "inherited", "media_pool_item_id": "old-media", "record_start_frame": -100, "record_end_frame": -1}
        occupied_original = build_timeline_snapshot("original-id", "Original", timeline_index=1, tracks=[{"track_type": "video", "track_index": 1, "items": [existing_item]}])
        occupied_duplicate = build_timeline_snapshot("real-duplicate-id", self.duplicate["timeline_name"], timeline_index=2, tracks=occupied_original["tracks"])
        timeline_list = {"timelines": [{"name": occupied_original["timeline_name"], "id": occupied_original["timeline_id"], "index": 1}, {"name": occupied_duplicate["timeline_name"], "id": occupied_duplicate["timeline_id"], "index": 2}]}
        handshake = build_duplicate_handshake(self.intent, project_id="project-1", original_snapshot=occupied_original, duplicate_snapshot=occupied_duplicate, mcp_response={"success": True, "name": occupied_duplicate["timeline_name"]}, timeline_list_readback=timeline_list)
        runtime = build_resolve_media_inventory(self._handoff(), self.phase17, project_id="project-1", project_name="Synthetic", original_snapshot=occupied_original, duplicate_snapshot=occupied_duplicate, timeline_fps={"numerator": 30000, "denominator": 1001}, timecode_base="00:00:00:00", drop_frame=True, media_root=str(self.root), media_pool_rows=[self.media_row], duplicate_handshake=handshake, duplicate_intent=self.intent)
        bound = build_bound_resolve_edit_plan(self._handoff(), runtime, self.phase17); request = build_resolve_execution_request(bound, self._handoff(), runtime, self.phase17)
        actual = []
        for index, item in enumerate(bound["expected_structure"]["planned_items"], 1):
            actual.append({"execution_placement_id": item["execution_placement_id"], "timeline_item_id": f"timeline-item-{index}", "media_pool_item_id": item["media_pool_item_id"], "track_type": "video", "track_index": item["track_index"], "item_index": 1, "source_start_frame": item["source_start_frame"], "source_end_frame": item["source_end_frame"], "record_start_frame": item["record_start_frame_absolute"], "record_start_frame_relative": item["record_start_frame"], "record_end_frame": item["record_end_frame_absolute"]})
        after = _expected_after_snapshot(runtime["duplicate_timeline"], actual)
        response = self._append_response(actual); operation = response["verified_operation"]; before_readback = operation["readback"]["before"]; after_readback = operation["readback"]["after"]; before_readback["item_count"] = 1; before_readback["tracks"]["video"] = {"track_count": 1, "tracks": [{"track_index": 1, "item_count": 1, "item_ids": ["inherited"]}]}; after_readback["item_count"] = 2; after_readback["tracks"]["video"] = {"track_count": 1, "tracks": [{"track_index": 1, "item_count": 2, "item_ids": ["inherited", "timeline-item-1"]}]}; operation["readback"]["before_item_count"] = 1; operation["readback"]["after_item_count"] = 2; operation["readback"]["item_count_delta"] = 1; operation["readback"]["expected_item_count_delta"] = 1
        pending = build_pending_execution_receipt(request, bound, self._handoff(), runtime, self.phase17, mcp_response=response, actual_items=actual, after_snapshot=after, original_after_snapshot=runtime["original_timeline"], track_creation_receipts=self._track_creation_receipts(bound, request))
        self.assertEqual(pending["actual_items"][0]["item_index"], 1)
        bad = copy.deepcopy(actual); bad[0]["item_index"] = 0
        with self.assertRaisesRegex(BlueprintError, "full postflight track order"):
            build_pending_execution_receipt(request, bound, self._handoff(), runtime, self.phase17, mcp_response=response, actual_items=bad, after_snapshot=_expected_after_snapshot(runtime["duplicate_timeline"], bad), original_after_snapshot=runtime["original_timeline"], track_creation_receipts=self._track_creation_receipts(bound, request))

    def test_missing_track_is_explicit_request_step(self):
        _, request = self._bound_request()
        add_track = next(step for step in request["steps"] if step["action"] == "add_track")
        self.assertEqual(add_track["params"], {"track_type": "video", "options": {"index": 1}})
        self.assertEqual(add_track["target_timeline_id"], self.duplicate["timeline_id"])

    def test_current_index_and_add_track_payload_attacks_rejected(self):
        bound, request = self._bound_request()
        for mutation in (
            lambda bad: bad["steps"][0]["params"].update(index=1),
            lambda bad: bad["steps"][1].update(expected_readback={"action": "get_current", "timeline_id": self.original["timeline_id"], "timeline_name": self.original["timeline_name"]}),
        ):
            bad = copy.deepcopy(request); mutation(bad); bad["resolve_execution_request_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_request_sha256"})
            with self.assertRaises(Exception):
                validate_resolve_execution_request(bad, bound, self._handoff(), self.runtime, self.phase17)
        bad = copy.deepcopy(request); add_track = next(step for step in bad["steps"] if step["action"] == "add_track"); add_track["params"] = {"track_type": "video", "track_index": 1}; bad["resolve_execution_request_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_request_sha256"})
        with self.assertRaises(Exception):
            validate_resolve_execution_request(bad, bound, self._handoff(), self.runtime, self.phase17)

    def test_request_contains_only_real_mcp_actions_and_track_count_readback(self):
        bound, request = self._bound_request()
        self.assertNotIn("post_append_picture_repair_and_qc", [step["action"] for step in request["steps"]])
        self.assertEqual(request["post_append_repair_gate"]["stage"], "orchestrator_policy")
        for row in bound["track_creation_steps"]:
            add_index = next(i for i, step in enumerate(request["steps"]) if step["action"] == "add_track" and step["params"]["options"]["index"] == row["track_index"])
            self.assertEqual(request["steps"][add_index + 1]["action"], "get_track_count")
            self.assertEqual(request["steps"][add_index + 1]["expected_readback"]["count"], row["expected_count"])

    def test_track_creation_receipts_fail_on_success_count_missing_extra_or_order(self):
        bound, request, actual, after, pending = self._pending()
        receipts = pending["track_creation_receipts"]
        if receipts:
            for mutation in (
                lambda value: value[0]["add_track_response"].update(success=False),
                lambda value: value[0]["get_track_count_response"].update(count=999),
                lambda value: value[0]["current_readback"].update(id=self.original["timeline_id"], name=self.original["timeline_name"]),
                lambda value: value.pop(),
                lambda value: value.append(copy.deepcopy(value[-1])),
                lambda value: value[0].update(sequence=999),
            ):
                bad = copy.deepcopy(receipts); mutation(bad)
                with self.assertRaises(Exception):
                    _validate_track_creation_receipts(bad, request, bound, self.runtime["duplicate_timeline"], required=True)

    def test_mixed_fps_conversion_uses_source_rate_not_timeline_rate(self):
        runtime = self._make_runtime(timeline_fps={"numerator": 24, "denominator": 1})
        bound = build_bound_resolve_edit_plan(self._handoff(), runtime, self.phase17)
        item = bound["tracks"][0]["placements"][0]
        self.assertEqual(item["source_fps"], {"numerator": 30000, "denominator": 1001})
        self.assertGreater(item["source_end_frame"], item["source_start_frame"])

    def test_30000_1001_rational_is_exact(self):
        runtime = self._make_runtime(timeline_fps={"numerator": 30000, "denominator": 1001})
        bound = build_bound_resolve_edit_plan(self._handoff(), runtime, self.phase17)
        self.assertEqual(bound["tracks"][0]["placements"][0]["timeline_fps"], {"numerator": 30000, "denominator": 1001})

    def test_boundary_seconds_are_half_open(self):
        bound, request = self._bound_request(); item = bound["tracks"][0]["placements"][0]; clip = next(step for step in request["steps"] if step["action"] == "append_to_timeline")["params"]["clip_infos"][0]
        self.assertEqual(clip["end_frame"] - clip["start_frame"], item["source_end_frame"] - item["source_start_frame"])
        self.assertEqual(clip["end_frame"], item["source_end_frame"])

    def test_shorter_than_one_source_frame_rejected(self):
        bp = copy.deepcopy(self.blueprint); bp["blueprint_id"] = "short-source"
        target_start = self.target["source_start_seconds"]
        phase17 = self._phase17_for_blueprint(bp, {bp["slots"][0]["id"]: (target_start, target_start + 0.000001)})
        handoff, runtime = self._runtime_for_phase17(phase17)
        with self.assertRaisesRegex(BlueprintError, "shorter than one usable source frame"):
            build_bound_resolve_edit_plan(handoff, runtime, phase17)

    def test_record_drift_over_one_frame_rejected(self):
        bp = copy.deepcopy(self.blueprint); bp["blueprint_id"] = "drift-source"
        phase17 = self._phase17_for_blueprint(bp)
        handoff, runtime = self._runtime_for_phase17(phase17, source_fps={"numerator": 1, "denominator": 1}, timeline_fps={"numerator": 24, "denominator": 1})
        with self.assertRaisesRegex(BlueprintError, "duration drift exceeds one timeline frame"):
            build_bound_resolve_edit_plan(handoff, runtime, phase17)

    def test_clip_factory_fails_closed_without_units(self):
        bp = copy.deepcopy(self.blueprint); bp["production_profile"] = "clip_factory"; bp["blueprint_id"] = "factory"
        phase17 = self._phase17_for_blueprint(bp); handoff, runtime = self._runtime_for_phase17(phase17)
        with self.assertRaisesRegex(BlueprintError, "clip_factory requires independent execution units"):
            build_bound_resolve_edit_plan(handoff, runtime, phase17)

    def test_payload_shape_and_no_confirm_token(self):
        bound, request = self._bound_request(); append = next(step for step in request["steps"] if step["action"] == "append_to_timeline"); self.assertEqual(set(append["params"]["clip_infos"][0]), {"media_pool_item_id", "start_frame", "end_frame", "record_frame", "track_index", "media_type", "record_frame_mode"}); self.assertNotIn('"confirm_token"', json.dumps(request))
        validate_resolve_execution_request(request, bound, self._handoff(), self.runtime, self.phase17)

    def test_pending_cannot_claim_complete(self):
        bound, request, actual, after, pending = self._pending(); forged = copy.deepcopy(pending); forged["status"] = "executed_verified"; forged["evidence_origin"] = "davinci_resolve_pro_live"; forged["qc"] = {"source_ranges_valid": True, "gap_overlap_valid": True, "ending_valid": True, "original_unchanged": True, "repair_complete": True}; forged["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in forged.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_receipt(forged, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_append_requires_success_verified_operation_exact_items_and_order(self):
        duplicate = self.runtime["duplicate_timeline"]
        actual = [{"timeline_item_id": "item-a"}, {"timeline_item_id": "item-b"}]
        response = self._append_response(actual)
        _validate_append_response(response, actual, duplicate)
        null_name = copy.deepcopy(response)
        null_name["items"][0]["name"] = None
        _validate_append_response(null_name, actual, duplicate)
        for mutation in (
            lambda value: value.update(success=False, count=0),
            lambda value: value.pop("verified_operation"),
            lambda value: value["items"].__setitem__(0, {"timeline_item_id": "wrong", "name": "synthetic"}),
            lambda value: value["items"].reverse(),
            lambda value: value["items"].pop(),
        ):
            bad = copy.deepcopy(response); mutation(bad)
            with self.assertRaises(Exception):
                _validate_append_response(bad, actual, duplicate)

    def test_failed_pending_cannot_be_upgraded_by_executed_builder(self):
        bound, request, actual, after, pending = self._pending()
        failed = copy.deepcopy(pending); failed["mcp_response"] = {"success": False, "count": 0}; failed["mcp_response_sha256"] = canonical_sha256(failed["mcp_response"]); failed["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in failed.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception):
            build_executed_execution_receipt(failed, [self._repair(actual[0])], request, bound, self._handoff(), self.runtime, self.phase17)

    def test_current_timeline_readback_must_be_duplicate_before_append(self):
        bound, request, actual, after, pending = self._pending()
        bad = copy.deepcopy(pending)
        for phase in ("before", "after"):
            bad["mcp_response"]["verified_operation"]["readback"][phase]["timeline"] = {"id": self.original["timeline_id"], "name": self.original["timeline_name"]}
        bad["mcp_response_sha256"] = canonical_sha256(bad["mcp_response"]); bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception):
            validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_actual_snapshot_mismatch_rejected_after_outer_resign(self):
        bound, request, actual, after, pending = self._pending(); bad = copy.deepcopy(pending); bad["after_snapshot"]["tracks"] = []; bad["after_snapshot"]["snapshot_sha256"] = canonical_sha256({k: v for k, v in bad["after_snapshot"].items() if k != "snapshot_sha256"}); bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_actual_missing_extra_and_wrong_media_mapping_rejected(self):
        bound, request, actual, after, pending = self._pending()
        for mutation in (lambda x: x.pop(), lambda x: x.append(copy.deepcopy(x[-1])), lambda x: x[0].update(media_pool_item_id="wrong")):
            bad = copy.deepcopy(pending); mutation(bad["actual_items"]); bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
            with self.assertRaises(Exception): validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_ending_recomputed_not_caller_flag(self):
        bound, request, actual, after, pending = self._pending(); bad = copy.deepcopy(pending); bad["actual_items"][0]["record_end_frame"] -= 1; bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_original_after_snapshot_is_recomputed_and_bound(self):
        bound, request, actual, after, pending = self._pending(); bad = copy.deepcopy(pending); bad["original_after_snapshot"]["timeline_name"] = "changed"; bad["original_after_snapshot"]["snapshot_sha256"] = canonical_sha256({k: v for k, v in bad["original_after_snapshot"].items() if k != "snapshot_sha256"}); bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_picture_repair_is_staged_and_requires_live_marker(self):
        bound, request, actual, after, pending = self._pending(); item = actual[0]; repair = self._repair(item); executed = build_executed_execution_receipt(pending, [repair], request, bound, self._handoff(), self.runtime, self.phase17); validate_resolve_execution_receipt(executed, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_picture_repair_locator_marker_and_property_attacks_fail(self):
        bound, request, actual, after, pending = self._pending(); item = actual[0]
        valid = self._repair(item)
        for field in ("target", "marker", "locator", "locator_readback"):
            bad = copy.deepcopy(valid); bad.pop(field); bad["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "picture_repair_receipt_sha256"})
            with self.assertRaises(Exception):
                validate_picture_repair_receipt(bad, item, self.duplicate["timeline_id"])
        bad_marker = copy.deepcopy(valid); bad_marker["marker"]["marker_id"] = "invented"; bad_marker["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in bad_marker.items() if k != "picture_repair_receipt_sha256"})
        with self.assertRaises(Exception):
            validate_picture_repair_receipt(bad_marker, item, self.duplicate["timeline_id"])
        rotation = self._repair(item, action="rotation"); rotation["after_frame_sha256"] = "b" * 64; rotation["properties_after"]["transform"]["RotationAngle"] = 90; rotation["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in rotation.items() if k != "picture_repair_receipt_sha256"})
        with self.assertRaises(Exception):
            validate_picture_repair_receipt(rotation, item, self.duplicate["timeline_id"])
        mirror = self._repair(item, action="mirror"); mirror["after_frame_sha256"] = "b" * 64; mirror["properties_after"]["transform"]["FlipX"] = True; mirror["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in mirror.items() if k != "picture_repair_receipt_sha256"})
        with self.assertRaises(Exception):
            validate_picture_repair_receipt(mirror, item, self.duplicate["timeline_id"])
        crop = self._repair(item, action="fit_crop"); crop["after_frame_sha256"] = "b" * 64; crop["properties_after"]["crop"]["CropLeft"] = 0.1; crop["fit_reason"] = None; crop["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in crop.items() if k != "picture_repair_receipt_sha256"})
        with self.assertRaises(Exception):
            validate_picture_repair_receipt(crop, item, self.duplicate["timeline_id"])

    def test_confirmed_rotation_mirror_and_justified_fit_repairs_pass(self):
        bound, request, actual, after, pending = self._pending(); item = actual[0]
        for angle in (90, 180, 270):
            rotation = self._repair(item, action="rotation"); rotation["rotation_confirmed"] = True; rotation["after_frame_sha256"] = "b" * 64; rotation["properties_after"]["transform"]["RotationAngle"] = angle; rotation["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in rotation.items() if k != "picture_repair_receipt_sha256"})
            validate_picture_repair_receipt(rotation, item, self.duplicate["timeline_id"])
            before = copy.deepcopy(rotation["properties_before"]); before["transform"]["RotationAngle"] = angle
            fit_after = copy.deepcopy(before); fit_after["transform"]["ZoomX"] = 1.2
            fit = self._repair(item, action="fit_crop", properties_before=before, properties_after=fit_after); fit["after_frame_sha256"] = "b" * 64; fit["fit_reason"] = {"rotation_angle": angle, "visible_borders": True}; fit["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in fit.items() if k != "picture_repair_receipt_sha256"})
            validate_picture_repair_receipt(fit, item, self.duplicate["timeline_id"])
        for flip_key in ("FlipX", "FlipY"):
            mirror = self._repair(item, action="mirror"); mirror["mirror_confirmed"] = True; mirror["after_frame_sha256"] = "b" * 64; mirror["properties_after"]["transform"][flip_key] = True; mirror["picture_repair_receipt_sha256"] = canonical_sha256({k: v for k, v in mirror.items() if k != "picture_repair_receipt_sha256"})
            validate_picture_repair_receipt(mirror, item, self.duplicate["timeline_id"])

    def test_synthetic_repair_bypass_rejected(self):
        bound, request, actual, after, pending = self._pending(); bad = copy.deepcopy(pending); bad["status"] = "executed_verified"; bad["evidence_origin"] = "davinci_resolve_pro_live"; bad["picture_repair_receipts"] = [{"status": "verified", "evidence_origin": "synthetic_test"}]; bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_outer_resign_cannot_replace_actual_item_identity(self):
        bound, request, actual, after, pending = self._pending(); bad = copy.deepcopy(pending); bad["actual_items"][0]["timeline_item_id"] = "forged"; bad["resolve_execution_receipt_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_receipt_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_receipt(bad, request, bound, self._handoff(), self.runtime, self.phase17)

    def test_talking_head_broll_inside_anchor_is_allowed(self):
        bp = copy.deepcopy(self.blueprint); bp["production_profile"] = "talking_head"; bp["blueprint_id"] = "talking-head"
        bp["slots"][0]["editorial_role"] = "speaker anchor"
        broll = copy.deepcopy(bp["slots"][0]); broll["id"] = "broll"; broll["editorial_role"] = "support b-roll"; bp["slots"].append(broll)
        phase17 = self._phase17_for_blueprint(bp); handoff, runtime = self._runtime_for_phase17(phase17)
        bound = build_bound_resolve_edit_plan(handoff, runtime, phase17)
        self.assertEqual({track["kind"] for track in bound["tracks"]}, {"talking_head_anchor", "talking_head_broll"})
        bad = copy.deepcopy(bound); anchor = next(track for track in bad["tracks"] if track["kind"] == "talking_head_anchor")["placements"][0]; overlay = next(track for track in bad["tracks"] if track["kind"] == "talking_head_broll")["placements"][0]; overlay["record_start_frame"] = anchor["record_end_frame"] + 1; overlay["record_end_frame"] = overlay["record_start_frame"] + 1
        from scripts.resolve_execution import validate_talking_head_broll_ranges
        with self.assertRaisesRegex(BlueprintError, "B-Roll leaves every anchor"):
            validate_talking_head_broll_ranges(bad["tracks"])

    def test_deterministic_rebuilds_are_byte_equal(self):
        a = self._handoff(); b = self._handoff(); self.assertEqual(a, b); self.assertEqual(self.runtime, self._make_runtime()); self.assertEqual(self._bound_request(), self._bound_request())

    def test_request_outer_resign_with_unknown_duplicate_is_rejected(self):
        bound, request = self._bound_request(); bad = copy.deepcopy(request); bad["duplicate_timeline_id"] = "unknown-future-id"; bad["resolve_execution_request_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "resolve_execution_request_sha256"})
        with self.assertRaises(Exception): validate_resolve_execution_request(bad, bound, self._handoff(), self.runtime, self.phase17)

    def test_duplicate_handshake_outer_resign_copy_relation_attack_rejected(self):
        bad = copy.deepcopy(self.handshake); bad["copy_relation_verified"] = True; bad["duplicate_timeline"]["tracks"] = [{"track_type": "video", "track_index": 1, "items": []}]; bad["duplicate_timeline"]["snapshot_sha256"] = canonical_sha256({k: v for k, v in bad["duplicate_timeline"].items() if k != "snapshot_sha256"}); bad["duplicate_handshake_sha256"] = canonical_sha256({k: v for k, v in bad.items() if k != "duplicate_handshake_sha256"})
        with self.assertRaises(Exception): validate_duplicate_handshake(bad, self.intent, project_id="project-1")

    def test_schema_files_are_closed_world(self):
        root = Path(__file__).parents[1] / "contracts"
        names = ["phase17_execution_handoff.schema.json", "resolve_media_inventory.schema.json", "bound_resolve_edit_plan.schema.json", "resolve_execution_request.schema.json", "resolve_execution_receipt.schema.json"]
        for name in names:
            value = json.loads((root / name).read_text(encoding="utf-8"))
            def walk(node):
                if isinstance(node, dict):
                    if node.get("type") == "object": self.assertFalse(node.get("additionalProperties", True), f"{name}:{node}")
                    for child in node.values(): walk(child)
                elif isinstance(node, list):
                    for child in node: walk(child)
            walk(value)


if __name__ == "__main__":
    unittest.main()
