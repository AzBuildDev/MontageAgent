from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from scripts.candidate_geometry_job import (
    GEMMA_MODEL_ID,
    GEMMA_MODEL_REVISION,
    DEFAULT_MODEL_ID,
    DEFAULT_MODEL_REVISION,
)
from scripts.candidate_geometry_plan import (
    REPAIR_PLAN_FILENAME,
    RESULT_FILENAME,
    assemble_candidate_repair_plan,
    geometry_frame_id,
    validate_candidate_geometry_result_payload,
    write_json,
)
from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.phase18a_live_workspace import (
    build_phase18a_picture_capture_handoff,
    build_phase18a_picture_repair_handoff,
    complete_phase18a_picture_capture,
    complete_phase18a_picture_repairs,
)
from scripts.production_run import (
    build_phase18a_live_handoff,
    prepare_phase18a_from_live_bootstrap,
    resume_production_run,
    save_production_run,
    validate_production_run_manifest,
)
from scripts.semantic_frame_contract import sha256_file
from tests import test_phase18a_bootstrap as phase18a_bootstrap_module


class Phase18ALiveWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.bootstrap = phase18a_bootstrap_module.Phase18ABootstrapTests(
            "test_live_completion_attaches_dry_run_and_emits_post_duplicate_handoff"
        )
        self.bootstrap.setUp()
        self.addCleanup(self.bootstrap.tearDown)
        self.manifest = prepare_phase18a_from_live_bootstrap(
            self.bootstrap.manifest,
            self.bootstrap.preflight,
            self.bootstrap.duplicate_execution,
        )
        self.live_handoff = build_phase18a_live_handoff(self.manifest)
        self.root = Path(self.bootstrap.helper.temp.name) / "phase18a-live"
        self.root.mkdir()
        self.duplicate_id = self.live_handoff["duplicate_timeline_id"]
        self.duplicate_name = self.live_handoff["duplicate_timeline_name"]
        self.original_id = self.live_handoff["original_timeline_id"]
        self.original_name = self.live_handoff["original_timeline_name"]
        self.timeline_item_id = "phase18a-real-item-1"
        self.transform = {
            "Pan": 0.0,
            "Tilt": 0.0,
            "ZoomX": 1.0,
            "ZoomY": 1.0,
            "ZoomGang": 1.0,
            "RotationAngle": 0.0,
            "AnchorPointX": 0.0,
            "AnchorPointY": 0.0,
            "Pitch": 0.0,
            "Yaw": 0.0,
            "FlipX": False,
            "FlipY": False,
        }
        self.crop = {
            "CropLeft": 0.0,
            "CropRight": 0.0,
            "CropTop": 0.0,
            "CropBottom": 0.0,
            "CropSoftness": 0.0,
            "CropRetain": False,
        }
        self.assembly_execution = self._assembly_execution()
        self.capture_handoff = build_phase18a_picture_capture_handoff(
            self.manifest, self.assembly_execution, output_root=self.root
        )
        self.capture_execution = self._capture_execution()

    @staticmethod
    def _execution(handoff: dict, results: list[dict]) -> dict:
        return {
            "schema_version": 1,
            "handoff": copy.deepcopy(handoff),
            "results": [
                {
                    "sequence": step["sequence"],
                    "tool": step["tool"],
                    "action": step["action"],
                    "result": result,
                }
                for step, result in zip(handoff["request_steps"], results)
            ],
        }

    @staticmethod
    def _current(timeline_id: str, name: str) -> dict:
        return {
            "name": name,
            "id": timeline_id,
            "start_frame": 0,
            "end_frame": 600,
            "start_timecode": "00:00:00:00",
        }

    def _structure(self, timeline_id: str, name: str, *, with_item: bool) -> dict:
        video_tracks = []
        if with_item:
            video_tracks = [{
                "track_index": 1,
                "items": [{
                    "timeline_item_id": self.timeline_item_id,
                    "media_pool_item_id": "media-1",
                    "start": 0,
                    "end": 45,
                }],
            }]
        return {
            "name": name,
            "id": timeline_id,
            "start_frame": 0,
            "tracks": {
                "video": {"track_count": len(video_tracks), "tracks": video_tracks},
                "audio": {"track_count": 0, "tracks": []},
                "subtitle": {"track_count": 0, "tracks": []},
            },
        }

    def _append_response(self) -> dict:
        def readback(item_ids: list[str]) -> dict:
            tracks = [] if not item_ids else [{
                "track_index": 1,
                "item_count": len(item_ids),
                "item_ids": item_ids,
            }]
            return {
                "available": True,
                "timeline": {"name": self.duplicate_name, "id": self.duplicate_id},
                "item_count": len(item_ids),
                "tracks": {
                    "video": {"track_count": len(tracks), "tracks": tracks},
                    "audio": {"track_count": 0, "tracks": []},
                    "subtitle": {"track_count": 0, "tracks": []},
                },
                "warnings": [],
            }

        before = readback([])
        after = readback([self.timeline_item_id])
        return {
            "success": True,
            "count": 1,
            "items": [{"timeline_item_id": self.timeline_item_id, "name": "synthetic.mp4"}],
            "verified_operation": {
                "name": "media_pool.append_to_timeline",
                "preflight": {
                    "ok": True,
                    "current_timeline_available": True,
                    "expected_item_count_delta": 1,
                },
                "requested": {"mode": "clip_infos", "clip_info_count": 1, "expected_count": 1},
                "execution": {"api": "MediaPool.AppendToTimeline", "attempted": True, "success": True},
                "readback": {
                    "before": before,
                    "after": after,
                    "before_item_count": 0,
                    "after_item_count": 1,
                    "item_count_delta": 1,
                    "expected_item_count_delta": 1,
                },
                "verified": True,
                "verification_status": "readback_verified",
                "journal_event": {
                    "type": "timeline.appended",
                    "success": True,
                    "verified": True,
                    "expected_count": 1,
                    "item_count_delta": 1,
                },
            },
        }

    def _assembly_execution(self) -> dict:
        current = self._current(self.duplicate_id, self.duplicate_name)
        results = [
            {"success": True},
            current,
            current,
            {"success": True, "_versioning": {"analysis_run_id": "run-versioned"}},
            {"count": 1},
            current,
            self._append_response(),
        ]
        return self._execution(self.live_handoff, results)

    def _capture_execution(self) -> dict:
        results = []
        for step in self.capture_handoff["request_steps"]:
            action = step["action"]
            if action == "set_current":
                results.append({"success": True})
            elif action == "get_current":
                target = step["target_timeline_id"]
                results.append(self._current(
                    target,
                    self.original_name if target == self.original_id else self.duplicate_name,
                ))
            elif action == "probe_timeline_structure":
                target = step["target_timeline_id"]
                results.append(self._structure(
                    target,
                    self.original_name if target == self.original_id else self.duplicate_name,
                    with_item=target == self.duplicate_id,
                ))
            elif action == "phase18a_picture_capture":
                items = []
                output_directory = Path(step["params"]["output_directory"])
                for request in step["params"]["items"]:
                    frames = []
                    for frame in request["frames"]:
                        path = output_directory / f"{request['execution_placement_id']}-{frame['index']}.png"
                        path.write_bytes(
                            f"resolve frame {request['execution_placement_id']} {frame['index']}".encode()
                        )
                        frames.append({
                            "index": frame["index"],
                            "record_frame": frame["record_frame"],
                            "expected_source_frame": frame["expected_source_frame"],
                            "time_seconds": frame["source_time_seconds"],
                            "timecode": f"00:00:00:{frame['index']:02d}",
                            "absolute_path": str(path.resolve()),
                            "bytes_sha256": sha256_file(path),
                        })
                    items.append({
                        **{key: copy.deepcopy(value) for key, value in request.items() if key != "frames"},
                        "item_index": 0,
                        "transform_before": copy.deepcopy(self.transform),
                        "crop_before": copy.deepcopy(self.crop),
                        "frames": frames,
                    })
                results.append({
                    "success": True,
                    "kind": "phase18a_picture_capture_receipt",
                    "timeline_id": self.duplicate_id,
                    "timeline_name": self.duplicate_name,
                    "item_count": len(items),
                    "items": items,
                })
            else:  # pragma: no cover - handoff is intentionally closed
                self.fail(f"unexpected capture action {action}")
        return self._execution(self.capture_handoff, results)

    @staticmethod
    def _geometry_output(candidate: dict, label: str) -> dict:
        return {
            "frame_reads": [
                {
                    "frame_id": geometry_frame_id(candidate["candidate_id"], frame["index"]),
                    "observation": f"{label} sees upright subjects, normal text direction, and no empty border",
                }
                for frame in candidate["frames"]
            ],
            "orientation_correction": "none",
            "mirror_correction": "none",
            "border_status": "ok",
            "confidence": "high",
            "rationale": f"{label} independently checked orientation, mirror state, and all image edges.",
        }

    def _write_geometry_result(self, job: dict) -> Path:
        generated = []
        reviewed = []
        for batch in job["plan"]["batches"]:
            for candidate in batch["candidates"]:
                generated.append({
                    "candidate_id": candidate["candidate_id"],
                    "output": self._geometry_output(candidate, "Qwen"),
                })
                reviewed.append({
                    "candidate_id": candidate["candidate_id"],
                    "output": self._geometry_output(candidate, "Gemma"),
                })
        _, _, conflicts = validate_candidate_geometry_result_payload(
            generated, reviewed, job["plan"]
        )
        capture = json.loads(Path(job["capture_bundle_path"]).read_text(encoding="utf-8"))
        repair_plan = assemble_candidate_repair_plan(
            review_plan=job["review_plan"],
            capture_bundle=capture,
            geometry_plan=job["plan"],
            generator_outputs=generated,
            reviewer_outputs=reviewed,
            output_directory=self.root / "repaired_frames",
        )
        repair_path = write_json(self.root / REPAIR_PLAN_FILENAME, repair_plan)
        result = {
            "schema_version": 1,
            "job_kind": job["job_kind"],
            "job_id": job["job_id"],
            "status": "repair_plan_ready",
            "provider": "local_qwen",
            "model_id": DEFAULT_MODEL_ID,
            "model_revision": DEFAULT_MODEL_REVISION,
            "reviewer_model_id": GEMMA_MODEL_ID,
            "reviewer_model_revision": GEMMA_MODEL_REVISION,
            "run_id": job["run_id"],
            "manifest_sha256": job["manifest_sha256"],
            "capture_bundle_path": job["capture_bundle_path"],
            "review_plan": job["review_plan"],
            "plan": job["plan"],
            "generator_outputs": generated,
            "blind_review_outputs": reviewed,
            "conflicts": conflicts,
            "repair_plan_path": str(repair_path),
        }
        return write_json(self.root / RESULT_FILENAME, result)

    def _repair_execution(self, handoff: dict) -> dict:
        results = []
        for step in handoff["request_steps"]:
            action = step["action"]
            if action == "set_current":
                results.append({"success": True})
            elif action == "get_current":
                target = step["target_timeline_id"]
                results.append(self._current(
                    target,
                    self.original_name if target == self.original_id else self.duplicate_name,
                ))
            elif action == "probe_timeline_structure":
                target = step["target_timeline_id"]
                results.append(self._structure(
                    target,
                    self.original_name if target == self.original_id else self.duplicate_name,
                    with_item=target == self.duplicate_id,
                ))
            elif action == "phase18a_apply_picture_repairs":
                items = []
                for request in step["params"]["items"]:
                    frame_hash = request["frames"][0]["before_sha256"]
                    marker_info = {
                        "color": "Blue",
                        "duration": 1,
                        "note": request["rationale"],
                        "name": "Phase18A picture repair",
                        "customData": request["marker_custom_data"],
                    }
                    marker_frame = request["record_start_frame_relative"]
                    marker_readback = {"markers": {str(marker_frame): marker_info}}
                    receipt = {
                        "status": "verified",
                        "evidence_origin": "davinci_resolve_pro_live",
                        "duplicate_timeline_id": self.duplicate_id,
                        "timeline_item_id": request["timeline_item_id"],
                        "media_pool_item_id": request["media_pool_item_id"],
                        "target": {
                            "timeline_id": self.duplicate_id,
                            "timeline_item_id": request["timeline_item_id"],
                        },
                        "locator": {
                            "track_type": "video",
                            "track_index": request["track_index"],
                            "item_index": request["item_index"],
                        },
                        "locator_readback": {"id": request["timeline_item_id"]},
                        "repair_action": "confirmed_no_change",
                        "before_frame_sha256": frame_hash,
                        "after_frame_sha256": frame_hash,
                        "marker": {
                            "custom_data": request["marker_custom_data"],
                            "frame": marker_frame,
                            "add_response": {"success": True, "frame": marker_frame},
                            "get_by_custom_data_response": marker_readback,
                            "get_all_response": marker_readback,
                        },
                        "properties_before": {
                            "transform": copy.deepcopy(self.transform),
                            "crop": copy.deepcopy(self.crop),
                        },
                        "properties_after": {
                            "transform": copy.deepcopy(self.transform),
                            "crop": copy.deepcopy(self.crop),
                        },
                        "rotation_confirmed": False,
                        "mirror_confirmed": False,
                        "fit_reason": None,
                    }
                    receipt["picture_repair_receipt_sha256"] = canonical_sha256(receipt)
                    items.append({
                        "execution_placement_id": request["execution_placement_id"],
                        "timeline_item_id": request["timeline_item_id"],
                        "picture_repair_receipt": receipt,
                        "frames": [],
                    })
                results.append({
                    "success": True,
                    "kind": "phase18a_picture_repair_receipt",
                    "status": "repaired_frames_verified",
                    "timeline_id": self.duplicate_id,
                    "timeline_name": self.duplicate_name,
                    "item_count": len(items),
                    "items": items,
                    "_versioning": {"analysis_run_id": "run-versioned"},
                })
            else:  # pragma: no cover - handoff is intentionally closed
                self.fail(f"unexpected repair action {action}")
        return self._execution(handoff, results)

    def test_full_post_assembly_chain_reaches_executed_verified(self):
        completed_capture = complete_phase18a_picture_capture(
            self.manifest,
            self.assembly_execution,
            self.capture_execution,
            output_root=self.root,
        )
        self.assertEqual(completed_capture["status"], "assembled_pending_picture_repair")
        geometry_path = self._write_geometry_result(completed_capture["job"])
        repair_handoff = build_phase18a_picture_repair_handoff(
            self.manifest,
            self.assembly_execution,
            self.capture_execution,
            geometry_result_path=geometry_path,
            output_root=self.root,
        )
        self.assertEqual(repair_handoff["kind"], "phase18a_picture_repair_handoff")
        repaired = self._repair_execution(repair_handoff)
        updated, bundle, bundle_path = complete_phase18a_picture_repairs(
            self.manifest,
            self.assembly_execution,
            self.capture_execution,
            repaired,
            geometry_result_path=geometry_path,
            output_root=self.root,
        )
        validate_production_run_manifest(updated)
        self.assertEqual(bundle["receipt"]["status"], "executed_verified")
        self.assertEqual(bundle["receipt"]["evidence_origin"], "davinci_resolve_pro_live")
        self.assertTrue(bundle["receipt"]["qc"]["repair_complete"])
        self.assertEqual(updated["stages"]["phase18a"]["status"], "verified")
        self.assertTrue(bundle_path.is_file())

    def test_original_timeline_change_is_rejected(self):
        completed_capture = complete_phase18a_picture_capture(
            self.manifest,
            self.assembly_execution,
            self.capture_execution,
            output_root=self.root,
        )
        geometry_path = self._write_geometry_result(completed_capture["job"])
        repair_handoff = build_phase18a_picture_repair_handoff(
            self.manifest,
            self.assembly_execution,
            self.capture_execution,
            geometry_result_path=geometry_path,
            output_root=self.root,
        )
        repaired = self._repair_execution(repair_handoff)
        original_probe_index = next(
            index for index, row in enumerate(repaired["results"])
            if row["action"] == "probe_timeline_structure"
            and repaired["handoff"]["request_steps"][index]["target_timeline_id"] == self.original_id
        )
        repaired["results"][original_probe_index]["result"] = self._structure(
            self.original_id, self.original_name, with_item=True
        )
        with self.assertRaisesRegex(BlueprintError, "original timeline changed"):
            complete_phase18a_picture_repairs(
                self.manifest,
                self.assembly_execution,
                self.capture_execution,
                repaired,
                geometry_result_path=geometry_path,
                output_root=self.root,
            )

    def test_bridge_internal_chain_saves_only_after_executed_verified(self):
        save_production_run(self.bootstrap.manifest_path, self.manifest)
        self.root = self.bootstrap.manifest_path.parent / "phase18a-live"

        capture = self.bootstrap._bridge_call(
            "build_phase18a_picture_capture_handoff",
            assembly_execution=self.assembly_execution,
        )
        self.assertTrue(capture["ok"], capture)
        self.capture_handoff = capture["result"]["handoff"]
        self.capture_execution = self._capture_execution()

        completed = self.bootstrap._bridge_call(
            "complete_phase18a_picture_capture",
            assembly_execution=self.assembly_execution,
            capture_execution=self.capture_execution,
        )
        self.assertTrue(completed["ok"], completed)
        geometry_path = self._write_geometry_result(completed["result"]["job"])

        imported = self.bootstrap._bridge_call(
            "import_phase18a_geometry_result",
            assembly_execution=self.assembly_execution,
            capture_execution=self.capture_execution,
            result_path=str(geometry_path),
        )
        self.assertTrue(imported["ok"], imported)
        repair_handoff = imported["result"]["handoff"]
        repair_execution = self._repair_execution(repair_handoff)

        closed = self.bootstrap._bridge_call(
            "complete_phase18a_picture_repairs",
            assembly_execution=self.assembly_execution,
            capture_execution=self.capture_execution,
            repair_execution=repair_execution,
            result_path=str(geometry_path),
        )
        self.assertTrue(closed["ok"], closed)
        self.assertEqual(closed["result"]["status"], "executed_verified")
        saved = resume_production_run(self.bootstrap.manifest_path)
        self.assertEqual(saved["stages"]["phase18a"]["status"], "verified")


if __name__ == "__main__":
    unittest.main()
