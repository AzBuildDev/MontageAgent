from __future__ import annotations

import copy
import hashlib
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from scripts.editing_blueprint import BlueprintError, canonical_sha256
from scripts.phase18b2_live_workspace import (
    complete_phase18b2_grade_execution,
    complete_phase18b2_prepare,
    build_phase18b2_prepare_handoff,
    import_phase18b2_visual_result,
    validate_phase18b2_grade_handoff,
    validate_phase18b2_prepare_handoff,
)
from scripts.phase18b2_visual_job import Phase18B2VisualJobError
from scripts.phase18b2_visual_plan import Phase18B2VisualPlanError
from scripts.production_run import attach_phase18a_artifacts


class Phase18B2LiveWorkspaceTests(unittest.TestCase):
    """Exercise the closed prepare -> grade -> local dual-review import route."""

    def setUp(self):
        # Keep the production-run fixture local so unittest does not collect its
        # harness class as part of this module.
        from tests.test_phase19 import Phase19RunTests

        self.p19 = Phase19RunTests("test_prepare_phase18a_dry_run_test_only_synthetic_forward")
        self.p19.setUp()
        manifest, bundle = self.p19._phase18a_ready(run_id="run-phase18b2-live")
        self.a, runtime, bound, request, executed = self.p19._phase18a_executed(manifest, bundle)
        self.manifest = attach_phase18a_artifacts(
            manifest,
            {
                "media_inventory": runtime,
                "bound_edit_plan": bound,
                "request": request,
                "receipt": executed,
            },
        )
        self.temp = tempfile.TemporaryDirectory(prefix="phase18b2-live-tests-")
        self.roots = Path(self.temp.name).resolve()
        self.root_index = 0

    def tearDown(self):
        try:
            self.a.tearDown()
        finally:
            try:
                self.p19.tearDown()
            finally:
                self.temp.cleanup()

    @staticmethod
    def _sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _new_handoff(self):
        self.root_index += 1
        run_root = self.roots / f"case-{self.root_index}"
        run_root.mkdir()
        return build_phase18b2_prepare_handoff(
            self.manifest,
            run_root=run_root,
            style_name="restrained winter documentary",
            reference_words="cool quiet winter travel; retain faces, snow, and practical highlights",
        )

    def _png(self, directory: Path, name: str, color: tuple[int, int, int]) -> dict:
        path = directory / name
        Image.new("RGB", (12, 8), color).save(path, format="PNG")
        return {
            "absolute_path": str(path),
            "bytes_sha256": self._sha(path),
            "size": path.stat().st_size,
        }

    @staticmethod
    def _current(duplicate: dict, *, timeline_id: str | None = None) -> dict:
        return {
            "name": duplicate["name"],
            "id": timeline_id or duplicate["id"],
            "start_frame": 0,
            "end_frame": 300,
            "start_timecode": "00:00:00:00",
        }

    @staticmethod
    def _journal(handoff: dict, results: list[dict]) -> dict:
        return {
            "schema_version": 1,
            "kind": handoff["kind"],
            "run_id": handoff["run_id"],
            "entries": [
                {
                    "sequence": step["sequence"],
                    "server": step["server"],
                    "tool": step["tool"],
                    "action": step["action"],
                    "tool_use_id": f"{handoff['kind']}:{step['sequence']}",
                    "result": result,
                }
                for step, result in zip(handoff["request_steps"], results)
            ],
        }

    def _prepare_results(self, handoff: dict) -> list[dict]:
        drx_path = Path(handoff["drx_path"])
        drx_path.write_bytes(b"<drx><node role='technical_balance'/></drx>")
        advanced = handoff["request_steps"][0]
        duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
        results = [
            {
                "outputPath": str(drx_path),
                "bytes": drx_path.stat().st_size,
                "nodeCount": len(advanced["params"]["nodes"]),
                "nodes": copy.deepcopy(advanced["params"]["nodes"]),
                "validated": True,
            },
            {"success": True},
            self._current(duplicate),
        ]
        before_root = Path(handoff["workspace_root"]) / "before"
        for batch_index, step in enumerate(handoff["request_steps"][3:]):
            items = []
            for item_index, requested in enumerate(step["params"]["items"]):
                file_record = self._png(
                    before_root,
                    f"{requested['timeline_item_id']}-before.png",
                    (55 + batch_index, 75 + item_index, 105),
                )
                items.append(
                    {
                        "locator": {
                            "timeline_item_id": requested["timeline_item_id"],
                            "media_pool_item_id": requested["media_pool_item_id"],
                            "track_type": "video",
                            "track_index": requested["track_index"],
                            "item_index": requested["item_index"],
                        },
                        "camera_group": requested["camera_group"],
                        "lighting_group": requested["lighting_group"],
                        "recovery_version_name": step["params"]["recovery_version_name"],
                        "working_version_name": "Current working grade",
                        "version_snapshot": {
                            "current": "Current working grade",
                            "local": [step["params"]["recovery_version_name"]],
                            "remote": [],
                            "errors": [],
                        },
                        "node_graph": {"available": True, "source": "item", "nodes": []},
                        "frame": {
                            "frame_id": f"{requested['timeline_item_id']}:before",
                            "phase": "before",
                            "record_frame": requested["record_frame"],
                            "timecode": "00:00:00:17",
                            **file_record,
                        },
                    }
                )
            results.append(
                {
                    "success": True,
                    "kind": "phase18b2_grade_review_before_receipt",
                    "timeline_id": duplicate["id"],
                    "timeline_name": duplicate["name"],
                    "recovery_version_name": step["params"]["recovery_version_name"],
                    "items": items,
                }
            )
        return results

    def _grade_handoff(self):
        prepare = self._new_handoff()
        results = self._prepare_results(prepare)
        grade = complete_phase18b2_prepare(self.manifest, prepare, self._journal(prepare, results))
        return prepare, grade

    def _grade_results(self, handoff: dict) -> list[dict]:
        duplicate = handoff["grade_plan"]["phase18a_binding"]["duplicate_timeline"]
        recovery = handoff["grade_plan"]["recovery"]["version_name"]
        roles = handoff["grade_plan"]["drx"]["nodes"]
        results: list[dict] = []
        after_root = Path(handoff["workspace_root"]) / "after"
        for step in handoff["request_steps"]:
            action = step["action"]
            if action == "set_current":
                results.append({"success": True})
            elif action == "get_current":
                results.append(self._current(duplicate))
            elif action == "grade_boundary_report":
                item_id = step["params"]["locator"]["timeline_item_id"]
                results.append(
                    {
                        "capabilities": {"supported": {}},
                        "item": {"id": item_id},
                        "color_groups": {},
                        "gallery": {},
                        "timeline_graph": {},
                    }
                )
            elif action == "grade_version_snapshot":
                results.append({"current": None, "local": [recovery], "remote": [], "errors": []})
            elif action == "probe_node_graph":
                nodes = [] if step["params"]["phase"] == "before" else copy.deepcopy(roles)
                results.append({"available": True, "source": "item", "nodes": nodes})
            elif action == "safe_apply_drx":
                results.append(
                    {
                        "success": True,
                        "path": step["params"]["path"],
                        "source": "item",
                    }
                )
            elif action == "phase18b2_capture_grade_review":
                items = []
                for item_index, requested in enumerate(step["params"]["items"]):
                    file_record = self._png(
                        after_root,
                        f"{requested['timeline_item_id']}-after.png",
                        (125, 150 + item_index, 190),
                    )
                    items.append(
                        {
                            "locator": {
                                "timeline_item_id": requested["timeline_item_id"],
                                "media_pool_item_id": requested["media_pool_item_id"],
                                "track_type": "video",
                                "track_index": requested["track_index"],
                                "item_index": requested["item_index"],
                            },
                            "camera_group": requested["camera_group"],
                            "lighting_group": requested["lighting_group"],
                            "version_snapshot": {
                                "current": "Current working grade",
                                "local": [recovery],
                                "remote": [],
                                "errors": [],
                            },
                            "node_graph": {
                                "available": True,
                                "source": "item",
                                "nodes": copy.deepcopy(roles),
                            },
                            "frame": {
                                "frame_id": f"{requested['timeline_item_id']}:after",
                                "phase": "after",
                                "record_frame": requested["record_frame"],
                                "timecode": "00:00:00:17",
                                **file_record,
                            },
                        }
                    )
                results.append(
                    {
                        "success": True,
                        "kind": "phase18b2_grade_review_after_receipt",
                        "timeline_id": duplicate["id"],
                        "timeline_name": duplicate["name"],
                        "recovery_version_name": step["params"]["recovery_version_name"],
                        "items": items,
                    }
                )
            else:  # pragma: no cover - makes a newly opened action fail loudly
                self.fail(f"unhandled Phase18B2 action: {action}")
        return results

    def _workspace(self):
        _, grade = self._grade_handoff()
        results = self._grade_results(grade)
        workspace = complete_phase18b2_grade_execution(
            self.manifest, grade, self._journal(grade, results)
        )
        return grade, workspace

    @staticmethod
    def _model_output(frame_ids: list[str], role: str, *, conflict: bool = False) -> dict:
        return {
            "frame_reads": [
                {
                    "frame_id": frame_ids[0],
                    "phase": "before",
                    "observation": f"The before pixels show a red-coated traveler beside textured snow; {role} sees upright framing.",
                    "hdr_highlights": "Snow and window reflections retain multiple visible tonal steps without a blank white island.",
                    "blacks_whites": "Dark coat folds remain separated while pale snow keeps fine local texture and contour.",
                    "skin_tones": "Only a small partly occluded face is visible, so skin rendering remains cautiously assessed.",
                    "saturation": "The red coat is moderate in chroma and remains cleanly separated from blue-gray surroundings.",
                    "geometry": "Vertical edges stay straight, orientation is upright, and the traveler remains inside the crop.",
                },
                {
                    "frame_id": frame_ids[1],
                    "phase": "after",
                    "observation": f"The after pixels keep the traveler and snow placement; {role} sees denser contrast with stable geometry.",
                    "hdr_highlights": "Bright snow remains textured after grading and does not merge into a featureless white patch.",
                    "blacks_whites": "The darkest coat regions gain density while retaining seams against adjacent midtones.",
                    "skin_tones": "The small visible face stays neutral relative to the cool scene without a clear hue cast.",
                    "saturation": "The red accent becomes slightly richer without contouring, channel breakup, or color spill.",
                    "geometry": "Subject proportions, upright orientation, edge alignment, and crop boundaries match the before image.",
                },
            ],
            "comparison": {
                "hdr_highlights": "After grading, snow highlights retain the same visible ridges and reflection detail without clipping.",
                "blacks_whites": "The after view has deeper blacks while shadow boundaries and white texture remain visibly separated.",
                "skin_tones": "The partly visible face remains similarly neutral across both images with no defensible new issue.",
                "saturation": "The after view increases red accent chroma modestly while preserving gradients and separation.",
                "geometry": "Framing, orientation, crop, straight edges, and subject proportions remain unchanged across the pair.",
                "overall": "The grade adds controlled density and color while preserving highlights, shadows, faces, and geometry.",
            },
            "claims": {
                "clipped_highlights": "present" if conflict else "absent",
                "crushed_blacks": "absent",
                "skin_tone_issue": "absent",
                "saturation_issue": "absent",
                "geometry_change": "absent",
            },
        }

    def _visual_result(self, workspace: dict, *, conflict: bool = False) -> dict:
        job = workspace["visual_job"]
        generated = []
        reviewed = []
        for item in job["plan"]["items"]:
            frame_ids = [frame["frame_id"] for frame in item["frames"]]
            generated.append(
                {
                    "timeline_item_id": item["timeline_item_id"],
                    "output": self._model_output(frame_ids, "Qwen"),
                }
            )
            reviewed.append(
                {
                    "timeline_item_id": item["timeline_item_id"],
                    "output": self._model_output(frame_ids, "Gemma", conflict=conflict),
                }
            )
        conflicts = []
        if conflict:
            conflicts.append(
                {
                    "timeline_item_id": job["plan"]["items"][0]["timeline_item_id"],
                    "field": "clipped_highlights",
                    "generator": "absent",
                    "reviewer": "present",
                }
            )
        return {
            "schema_version": job["schema_version"],
            "job_kind": job["job_kind"],
            "job_id": job["job_id"],
            "status": "review_conflict" if conflict else "review_passed",
            "provider": job["provider"],
            "model_id": job["model_id"],
            "model_revision": job["model_revision"],
            "reviewer_model_id": job["reviewer_model_id"],
            "reviewer_model_revision": job["reviewer_model_revision"],
            "plan": copy.deepcopy(job["plan"]),
            "generator_outputs": generated,
            "blind_review_outputs": reviewed,
            "conflicts": conflicts,
        }

    def test_prepare_grade_dual_review_import_roundtrip(self):
        grade, workspace = self._workspace()
        self.assertEqual(workspace["status"], "pending_visual_review")
        self.assertEqual(workspace["grade_receipt"]["status"], "executed_verified")
        self.assertEqual(workspace["grade_receipt"]["evidence_origin"], "davinci_resolve_pro_live")
        self.assertEqual(
            workspace["visual_job"]["plan"]["duplicate_timeline_id"],
            grade["grade_plan"]["phase18a_binding"]["duplicate_timeline"]["id"],
        )
        bundle = import_phase18b2_visual_result(
            self.manifest, workspace, self._visual_result(workspace)
        )
        self.assertEqual(bundle["qc"]["status"], "verified")
        self.assertEqual(bundle["qc"]["strict_review"]["origin"], "resolve_rendered_post_grade")
        self.assertEqual(len(bundle["qc"]["frames"]), len(workspace["targets"]) * 2)

    def test_wrong_timeline_is_rejected_in_prepare_and_grade_readbacks(self):
        prepare = self._new_handoff()
        results = self._prepare_results(prepare)
        results[2]["id"] = "original-or-other-timeline"
        with self.assertRaises(BlueprintError):
            complete_phase18b2_prepare(self.manifest, prepare, self._journal(prepare, results))

        _, grade = self._grade_handoff()
        results = self._grade_results(grade)
        results[1]["id"] = "original-or-other-timeline"
        with self.assertRaises(BlueprintError):
            complete_phase18b2_grade_execution(self.manifest, grade, self._journal(grade, results))

    def test_extra_and_out_of_order_execution_results_are_rejected(self):
        prepare = self._new_handoff()
        results = self._prepare_results(prepare)
        extra = self._journal(prepare, results)
        extra["entries"].append(copy.deepcopy(extra["entries"][-1]))
        with self.assertRaises(BlueprintError):
            complete_phase18b2_prepare(self.manifest, prepare, extra)

        reordered = self._journal(prepare, results)
        reordered["entries"][1], reordered["entries"][2] = (
            reordered["entries"][2],
            reordered["entries"][1],
        )
        with self.assertRaises(BlueprintError):
            complete_phase18b2_prepare(self.manifest, prepare, reordered)

    def test_resigned_prepare_handoff_rejects_changed_advanced_arguments(self):
        prepare = self._new_handoff()
        forged = copy.deepcopy(prepare)
        forged["request_steps"][0]["params"]["nodes"][1]["adjustments"]["saturation"] = 100
        forged["prepare_handoff_sha256"] = canonical_sha256(
            {key: value for key, value in forged.items() if key != "prepare_handoff_sha256"}
        )
        with self.assertRaises(BlueprintError):
            validate_phase18b2_prepare_handoff(forged, self.manifest)

    def test_advanced_result_must_match_exact_requested_node_arguments(self):
        prepare = self._new_handoff()
        results = self._prepare_results(prepare)
        results[0]["nodes"][1]["adjustments"]["saturation"] = 100
        with self.assertRaises(BlueprintError):
            complete_phase18b2_prepare(self.manifest, prepare, self._journal(prepare, results))

    def test_resigned_grade_handoff_cannot_retarget_set_current(self):
        _, grade = self._grade_handoff()
        forged = copy.deepcopy(grade)
        forged["request_steps"][0]["params"]["timeline_id"] = "original-or-other-timeline"
        forged["grade_handoff_sha256"] = canonical_sha256(
            {key: value for key, value in forged.items() if key != "grade_handoff_sha256"}
        )
        with self.assertRaises(BlueprintError):
            validate_phase18b2_grade_handoff(forged, self.manifest)

    def test_recovery_version_is_required_before_and_during_apply(self):
        prepare = self._new_handoff()
        results = self._prepare_results(prepare)
        results[3]["items"][0]["version_snapshot"]["local"] = []
        with self.assertRaises(BlueprintError):
            complete_phase18b2_prepare(self.manifest, prepare, self._journal(prepare, results))

        _, grade = self._grade_handoff()
        results = self._grade_results(grade)
        version_index = next(
            index
            for index, step in enumerate(grade["request_steps"])
            if step["action"] == "grade_version_snapshot"
        )
        results[version_index]["local"] = []
        with self.assertRaises(BlueprintError):
            complete_phase18b2_grade_execution(self.manifest, grade, self._journal(grade, results))

    def test_before_and_after_file_tampering_is_rejected(self):
        _, grade = self._grade_handoff()
        before_path = Path(grade["before_items"][0]["file"]["path"])
        before_path.write_bytes(b"tampered-before")
        results = self._grade_results(grade)
        with self.assertRaises((BlueprintError, Phase18B2VisualPlanError)):
            complete_phase18b2_grade_execution(self.manifest, grade, self._journal(grade, results))

        _, workspace = self._workspace()
        result = self._visual_result(workspace)
        after_path = Path(workspace["after_items"][0]["file"]["path"])
        after_path.write_bytes(b"tampered-after")
        with self.assertRaises((BlueprintError, Phase18B2VisualPlanError, Phase18B2VisualJobError)):
            import_phase18b2_visual_result(self.manifest, workspace, result)

    def test_grade_response_and_capture_node_roles_must_match_drx(self):
        _, grade = self._grade_handoff()
        results = self._grade_results(grade)
        probe_index = next(
            index
            for index, step in enumerate(grade["request_steps"])
            if step["action"] == "probe_node_graph" and step["params"]["phase"] == "after"
        )
        results[probe_index]["nodes"][0]["role"] = "hdr_highlight"
        with self.assertRaises(BlueprintError):
            complete_phase18b2_grade_execution(self.manifest, grade, self._journal(grade, results))

        _, grade = self._grade_handoff()
        results = self._grade_results(grade)
        capture_index = next(
            index
            for index, step in enumerate(grade["request_steps"])
            if step["action"] == "phase18b2_capture_grade_review"
        )
        results[capture_index]["items"][0]["node_graph"]["nodes"][1]["role"] = "technical_balance"
        with self.assertRaises(BlueprintError):
            complete_phase18b2_grade_execution(self.manifest, grade, self._journal(grade, results))

    def test_model_conflict_blocks_visual_import(self):
        _, workspace = self._workspace()
        with self.assertRaises(BlueprintError):
            import_phase18b2_visual_result(
                self.manifest, workspace, self._visual_result(workspace, conflict=True)
            )

    def test_duplicate_or_wrong_visual_job_result_is_rejected(self):
        _, workspace = self._workspace()
        wrong_job = self._visual_result(workspace)
        wrong_job["job_id"] = "another-run:phase18b2"
        with self.assertRaises(BlueprintError):
            import_phase18b2_visual_result(self.manifest, workspace, wrong_job)

        duplicate = self._visual_result(workspace)
        duplicate["generator_outputs"].append(copy.deepcopy(duplicate["generator_outputs"][0]))
        with self.assertRaises(Phase18B2VisualJobError):
            import_phase18b2_visual_result(self.manifest, workspace, duplicate)

        wrong_plan = self._visual_result(workspace)
        wrong_plan["plan"]["duplicate_timeline_id"] = "another-duplicate"
        with self.assertRaises(BlueprintError):
            import_phase18b2_visual_result(self.manifest, workspace, wrong_plan)


if __name__ == "__main__":
    unittest.main()
