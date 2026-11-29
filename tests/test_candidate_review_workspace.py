from __future__ import annotations

import copy
import json
import sqlite3
import unittest
from pathlib import Path

from scripts.candidate_geometry_plan import (
    assemble_candidate_repair_plan,
    build_candidate_geometry_plan,
    geometry_frame_id,
)
from scripts.candidate_review_workspace import (
    build_candidate_review_assembly_handoff,
    build_candidate_review_bootstrap_handoff,
    build_candidate_review_capture_bundle,
    build_candidate_review_capture_handoff,
    build_candidate_review_duplicate_handoff,
    build_candidate_review_repair_handoff,
    build_candidate_review_workspace_receipt,
)
from scripts.candidate_vision_plan import validate_candidate_review_workspace_receipt
from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.material_inventory import build_material_inventory
from scripts.production_run import candidate_review_plan, record_approval
from scripts.semantic_frame_contract import sha256_file
from tests import test_phase19 as phase19_module


class CandidateReviewWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.helper = phase19_module.Phase19RunTests("test_prepare_phase18a_dry_run_early_rejection")
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)
        self.root = Path(self.helper.temp.name)
        self.media_root = self.root / "live-media"
        self.media_root.mkdir()
        self.media_path = self.media_root / "synthetic.mp4"
        self.media_path.write_bytes(b"candidate-review-live-source")
        source_sha = sha256_file(self.media_path)
        connection = sqlite3.connect(self.helper.db)
        try:
            row = connection.execute(
                "SELECT index_json FROM native_video_editing_indexes WHERE is_current=1"
            ).fetchone()
            index_json = json.loads(row[0])
            index_json["source_sha256"] = source_sha
            connection.execute(
                "UPDATE native_video_editing_indexes SET source_sha256=?, index_json=?",
                (source_sha, json.dumps(index_json, sort_keys=True)),
            )
            connection.execute("UPDATE native_video_attempts SET source_sha256=?", (source_sha,))
            connection.execute("UPDATE native_video_runs SET source_sha256=?", (source_sha,))
            connection.execute(
                "UPDATE native_video_editing_policy_applications SET source_sha256=?, source_video_sha256_before=?, source_video_sha256_after=?",
                (source_sha, source_sha, source_sha),
            )
            connection.commit()
        finally:
            connection.close()
        self.helper.inventory = build_material_inventory(self.helper.db)
        manifest = self.helper._create(
            run_id="run-candidate-review-workspace",
            execution_context="production",
        )
        self.manifest = record_approval(manifest, "intake", approved=True)
        self.review_plan = candidate_review_plan(self.manifest)

        self.bootstrap = build_candidate_review_bootstrap_handoff(self.manifest)
        self.original_current = self._current("timeline-original", "Original")
        self.original_structure = self._structure("timeline-original", "Original")
        self.bootstrap_execution = self._execution(
            self.bootstrap,
            [
                {"success": True},
                {"name": "Project", "id": "project-1"},
                {"timelines": [{"name": "Original", "id": "timeline-original", "index": 1}]},
                self.original_current,
                self.original_structure,
            ],
        )
        self.duplicate_handoff = build_candidate_review_duplicate_handoff(
            self.manifest, self.bootstrap_execution
        )
        self.duplicate_name = self.duplicate_handoff["duplicate_intent"]["requested_duplicate_name"]
        self.duplicate_current = self._current("timeline-review", self.duplicate_name)
        self.timeline_list = {
            "timelines": [
                {"name": "Original", "id": "timeline-original", "index": 1},
                {"name": self.duplicate_name, "id": "timeline-review", "index": 2},
            ]
        }
        self.duplicate_execution = self._execution(
            self.duplicate_handoff,
            [
                self.original_current,
                {
                    "success": True,
                    "name": self.duplicate_name,
                    "_versioning": {"analysis_run_id": "review-run", "archived": True},
                },
                self.timeline_list,
                self.duplicate_current,
                self._structure("timeline-review", self.duplicate_name),
                {"settings": {"timelineFrameRate": "24", "timelineDropFrameTimecode": "0"}},
                {
                    "media_pool_id": "pool-1",
                    "clips": [
                        {
                            "id": "media-1",
                            "name": "synthetic.mp4",
                            "file_path": str(self.media_path),
                            "fps": "30",
                            "frames": "600",
                        }
                    ],
                },
            ],
        )
        self.output_root = self.root / "candidate-review-output"
        self.assembly_handoff = build_candidate_review_assembly_handoff(
            self.manifest,
            self.bootstrap_execution,
            self.duplicate_execution,
            output_root=self.output_root,
        )
        self.item_ids = [f"review-item-{index}" for index in range(1, len(self.assembly_handoff["placements"]) + 1)]
        self.assembly_execution = self._assembly_execution()
        self.capture_handoff = build_candidate_review_capture_handoff(
            self.assembly_handoff, self.assembly_execution
        )
        self.capture_execution = self._capture_execution()
        self.capture_bundle = build_candidate_review_capture_bundle(
            self.capture_handoff, self.capture_execution
        )
        self.geometry_plan = build_candidate_geometry_plan(self.review_plan, self.capture_bundle)
        generator, reviewer = self._geometry_outputs()
        self.repair_plan = assemble_candidate_repair_plan(
            review_plan=self.review_plan,
            capture_bundle=self.capture_bundle,
            geometry_plan=self.geometry_plan,
            generator_outputs=generator,
            reviewer_outputs=reviewer,
            output_directory=self.output_root,
        )
        self.repair_handoff = build_candidate_review_repair_handoff(
            review_plan=self.review_plan,
            capture_bundle=self.capture_bundle,
            repair_plan=self.repair_plan,
        )
        self.repair_execution = self._repair_execution()

    @staticmethod
    def _current(timeline_id: str, name: str) -> dict:
        return {
            "name": name,
            "id": timeline_id,
            "start_frame": 0,
            "end_frame": 600,
            "start_timecode": "00:00:00:00",
        }

    @staticmethod
    def _structure(timeline_id: str, name: str, items: list[dict] | None = None) -> dict:
        video_tracks = []
        if items is not None:
            video_tracks = [{"track_index": 1, "items": items}]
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

    @staticmethod
    def _execution(handoff: dict, result_objects: list[dict]) -> dict:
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
                for step, result in zip(handoff["request_steps"], result_objects)
            ],
        }

    def _append_response(self) -> dict:
        def readback(item_ids: list[str]) -> dict:
            return {
                "available": True,
                "timeline": {"name": self.duplicate_name, "id": "timeline-review"},
                "item_count": len(item_ids),
                "tracks": {
                    "video": {
                        "track_count": 1 if item_ids else 0,
                        "tracks": ([{"track_index": 1, "item_count": len(item_ids), "item_ids": item_ids}] if item_ids else []),
                    },
                    "audio": {"track_count": 0, "tracks": []},
                    "subtitle": {"track_count": 0, "tracks": []},
                },
                "warnings": [],
            }

        count = len(self.item_ids)
        return {
            "success": True,
            "count": count,
            "items": [{"timeline_item_id": item_id, "name": "candidate"} for item_id in self.item_ids],
            "verified_operation": {
                "name": "media_pool.append_to_timeline",
                "preflight": {"ok": True, "current_timeline_available": True, "expected_item_count_delta": count},
                "requested": {"mode": "clip_infos", "clip_info_count": count, "expected_count": count},
                "execution": {"api": "MediaPool.AppendToTimeline", "attempted": True, "success": True},
                "readback": {
                    "before": readback([]),
                    "after": readback(self.item_ids),
                    "before_item_count": 0,
                    "after_item_count": count,
                    "item_count_delta": count,
                    "expected_item_count_delta": count,
                },
                "verified": True,
                "verification_status": "readback_verified",
                "journal_event": {
                    "type": "timeline.appended",
                    "success": True,
                    "verified": True,
                    "expected_count": count,
                    "item_count_delta": count,
                },
            },
            "_versioning": {"analysis_run_id": "review-run", "category": "media_pool"},
        }

    def _assembly_execution(self) -> dict:
        items = [
            {
                "timeline_item_id": item_id,
                "media_pool_item_id": placement["media_pool_item_id"],
                "start": placement["record_start_frame"],
                "end": placement["record_end_frame"],
            }
            for item_id, placement in zip(self.item_ids, self.assembly_handoff["placements"])
        ]
        after_structure = self._structure("timeline-review", self.duplicate_name, items)
        versioned_success = {"success": True, "_versioning": {"analysis_run_id": "review-run", "archived": True}}
        return self._execution(
            self.assembly_handoff,
            [
                {"success": True},
                self.duplicate_current,
                versioned_success,
                {"count": 1},
                self.duplicate_current,
                self._append_response(),
                after_structure,
                {"success": True},
                self.original_current,
                self.original_structure,
                {"success": True},
                self.duplicate_current,
            ],
        )

    def _capture_execution(self) -> dict:
        results = []
        for batch in self.capture_handoff["batches"]:
            candidates = []
            for request in batch["params"]["candidates"]:
                frames = []
                for planned in request["frames"]:
                    path = Path(batch["params"]["output_directory"]) / f"{request['candidate_id'][:8]}-{planned['index']}.png"
                    path.write_bytes(f"raw-{request['candidate_id']}-{planned['index']}".encode())
                    frames.append({
                        "index": planned["index"],
                        "record_frame": planned["record_frame"],
                        "expected_source_frame": planned["expected_source_frame"],
                        "time_seconds": planned["source_time_seconds"],
                        "timecode": f"00:00:20:{planned['index']:02d}",
                        "absolute_path": str(path),
                        "bytes_sha256": sha256_file(path),
                    })
                candidates.append({
                    **{key: request[key] for key in (
                        "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                        "record_start_frame", "record_end_frame", "source_start_frame", "source_end_frame",
                    )},
                    "transform_before": {"RotationAngle": 0.0, "FlipX": False, "FlipY": False},
                    "crop_before": {"CropLeft": 0.0, "CropRight": 0.0, "CropTop": 0.0, "CropBottom": 0.0},
                    "frames": frames,
                })
            result = {
                "success": True,
                "kind": "candidate_review_capture_receipt",
                "timeline_id": "timeline-review",
                "timeline_name": self.duplicate_name,
                "candidate_count": len(candidates),
                "candidates": candidates,
            }
            results.append({
                "batch_id": batch["batch_id"],
                "tool": batch["tool"],
                "action": batch["action"],
                "result": result,
            })
        return {"schema_version": 1, "handoff": copy.deepcopy(self.capture_handoff), "batch_results": results}

    def _geometry_outputs(self):
        generator = []
        reviewer = []
        for batch in self.geometry_plan["batches"]:
            for candidate in batch["candidates"]:
                frame_ids = [geometry_frame_id(candidate["candidate_id"], frame["index"]) for frame in candidate["frames"]]
                def output(tag: str) -> dict:
                    return {
                        "frame_reads": [
                            {"frame_id": frame_id, "observation": f"{tag} sees upright subjects and filled image edges in {frame_id}"}
                            for frame_id in frame_ids
                        ],
                        "orientation_correction": "none",
                        "mirror_correction": "none",
                        "border_status": "ok",
                        "confidence": "high",
                        "rationale": f"{tag} checked visible verticals, text direction, faces, and all image borders.",
                    }
                generator.append({"candidate_id": candidate["candidate_id"], "output": output("qwen")})
                reviewer.append({"candidate_id": candidate["candidate_id"], "output": output("gemma")})
        return generator, reviewer

    def _repair_execution(self) -> dict:
        results = []
        for batch in self.repair_handoff["batches"]:
            candidates = []
            for request in batch["params"]["candidates"]:
                frames = []
                for planned in request["frames"]:
                    path = Path(batch["params"]["output_directory"]) / f"{request['candidate_id'][:8]}-{planned['index']}.png"
                    path.write_bytes(f"repaired-{request['candidate_id']}-{planned['index']}".encode())
                    frames.append({
                        "index": planned["index"],
                        "record_frame": planned["record_frame"],
                        "expected_source_frame": planned["expected_source_frame"],
                        "time_seconds": planned["source_time_seconds"],
                        "timecode": f"00:00:20:{planned['index']:02d}",
                        "absolute_path": str(path),
                        "bytes_sha256": sha256_file(path),
                    })
                repair = {
                    "status": request["repair_status"],
                    "duplicate_timeline_id": "timeline-review",
                    "timeline_item_id": request["timeline_item_id"],
                    "marker_id": request["marker_id"],
                    "transform_before": request["transform_before"],
                    "crop_before": request["crop_before"],
                    "transform_after": {**request["transform_before"], **request["transform_updates"]},
                    "crop_after": {**request["crop_before"], **request["crop_updates"]},
                    "verification_status": "verified",
                }
                repair["receipt_sha256"] = canonical_sha256(repair)
                candidates.append({
                    **{key: request[key] for key in (
                        "candidate_id", "timeline_item_id", "track_index", "item_index", "media_pool_item_id",
                        "source_start_frame", "source_end_frame",
                    )},
                    "picture_repair": repair,
                    "frames": frames,
                })
            result = {
                "success": True,
                "kind": "candidate_review_repair_receipt",
                "status": "repaired_frames_verified",
                "timeline_id": "timeline-review",
                "timeline_name": self.duplicate_name,
                "candidate_count": len(candidates),
                "candidates": candidates,
                "_versioning": {"analysis_run_id": "review-run", "archived": True},
            }
            results.append({
                "batch_id": batch["batch_id"],
                "tool": batch["tool"],
                "action": batch["action"],
                "result": result,
            })
        return {"schema_version": 1, "handoff": copy.deepcopy(self.repair_handoff), "batch_results": results}

    def test_mixed_fps_roundtrip_produces_verified_repaired_workspace(self):
        first = self.assembly_handoff["placements"][0]
        self.assertEqual(first["source_end_frame"] - first["source_start_frame"], 45)
        self.assertEqual(first["record_end_frame"] - first["record_start_frame"], 36)
        receipt = build_candidate_review_workspace_receipt(
            review_plan=self.review_plan,
            capture_bundle=self.capture_bundle,
            repair_plan=self.repair_plan,
            repair_execution=self.repair_execution,
        )
        validate_candidate_review_workspace_receipt(receipt, self.review_plan)
        self.assertEqual(receipt["status"], "repaired_frames_verified")
        self.assertEqual(receipt["review_workspace"]["original_timeline_id"], "timeline-original")
        self.assertTrue(all(
            row["picture_repair"]["status"] == "checked_no_change"
            for batch in receipt["batches"] for row in batch["candidates"]
        ))

    def test_source_bytes_and_original_timeline_are_immutable_gates(self):
        original_bytes = self.media_path.read_bytes()
        self.media_path.write_bytes(b"changed-after-index")
        try:
            with self.assertRaisesRegex(BlueprintError, "source bytes differ"):
                build_candidate_review_assembly_handoff(
                    self.manifest,
                    self.bootstrap_execution,
                    self.duplicate_execution,
                    output_root=self.output_root / "tampered-source",
                )
        finally:
            self.media_path.write_bytes(original_bytes)

        mutated = copy.deepcopy(self.assembly_execution)
        mutated["results"][9]["result"] = self._structure(
            "timeline-original",
            "Original",
            [{"timeline_item_id": "forged", "media_pool_item_id": "media-1", "start": 0, "end": 1}],
        )
        with self.assertRaisesRegex(BlueprintError, "original timeline changed"):
            build_candidate_review_capture_handoff(self.assembly_handoff, mutated)

    def test_repair_handoff_rejects_unreviewed_geometry_and_receipt_tamper(self):
        forged_plan = copy.deepcopy(self.repair_plan)
        request = forged_plan["batches"][0]["params"]["candidates"][0]
        request["repair_status"] = "repaired"
        request["transform_updates"] = {"RotationAngle": 13.0}
        forged_plan["decisions"][0]["status"] = "repaired"
        forged_plan["decisions"][0]["transform_updates"] = {"RotationAngle": 13.0}
        with self.assertRaisesRegex(BlueprintError, "right-angle"):
            build_candidate_review_repair_handoff(
                review_plan=self.review_plan,
                capture_bundle=self.capture_bundle,
                repair_plan=forged_plan,
            )

        forged_execution = copy.deepcopy(self.repair_execution)
        repair = forged_execution["batch_results"][0]["result"]["candidates"][0]["picture_repair"]
        repair["transform_after"]["RotationAngle"] = 90.0
        repair["receipt_sha256"] = canonical_sha256({key: value for key, value in repair.items() if key != "receipt_sha256"})
        with self.assertRaisesRegex(BlueprintError, "unplanned change"):
            build_candidate_review_workspace_receipt(
                review_plan=self.review_plan,
                capture_bundle=self.capture_bundle,
                repair_plan=self.repair_plan,
                repair_execution=forged_execution,
            )


if __name__ == "__main__":
    unittest.main()
