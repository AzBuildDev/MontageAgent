from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import unittest
from pathlib import Path

from scripts import macos_app_bridge as bridge_module
from scripts.editing_blueprint import BlueprintError
from scripts.material_inventory import build_material_inventory
from scripts.production_run import (
    build_phase18a_bootstrap_handoff,
    build_phase18a_duplicate_handoff,
    build_phase18a_live_handoff,
    prepare_phase18a_from_live_bootstrap,
    resume_production_run,
    save_production_run,
    validate_production_run_manifest,
)
from tests import test_phase19 as phase19_module


class Phase18ABootstrapTests(unittest.TestCase):
    def setUp(self):
        self.helper = phase19_module.Phase19RunTests(
            "test_prepare_phase18a_dry_run_early_rejection"
        )
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)

        self.media_root = Path(self.helper.temp.name) / "live-media"
        self.media_root.mkdir()
        self.media_path = self.media_root / "synthetic.mp4"
        self.media_path.write_bytes(b"phase18a-live-source-bytes")
        source_sha = hashlib.sha256(self.media_path.read_bytes()).hexdigest()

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
            connection.execute(
                "UPDATE native_video_attempts SET source_sha256=?", (source_sha,)
            )
            connection.execute(
                "UPDATE native_video_runs SET source_sha256=?", (source_sha,)
            )
            connection.execute(
                "UPDATE native_video_editing_policy_applications SET source_sha256=?, source_video_sha256_before=?, source_video_sha256_after=?",
                (source_sha, source_sha, source_sha),
            )
            connection.commit()
        finally:
            connection.close()
        self.helper.inventory = build_material_inventory(self.helper.db)

        self.manifest, _ = self.helper._phase18a_ready(
            run_id="run-live-bootstrap",
            execution_context="production",
        )
        self.workspace = Path(self.helper.temp.name)
        self.manifest_path = self.workspace / self.manifest["run_id"] / "manifest.json"
        self.manifest = save_production_run(self.manifest_path, self.manifest)
        self.bootstrap = build_phase18a_bootstrap_handoff(self.manifest)
        self.preflight = self._preflight_execution()
        self.duplicate_handoff = build_phase18a_duplicate_handoff(
            self.manifest, self.preflight
        )
        self.duplicate_execution = self._duplicate_execution()

    def _bridge_call(self, command: str, **params) -> dict:
        request_params = {
            "workspace_root": str(self.workspace),
            "run_root": str(self.workspace),
            "run_id": self.manifest["run_id"],
            **params,
        }
        return json.loads(
            bridge_module.handle_line(
                json.dumps(
                    {"command": command, "params": request_params},
                    ensure_ascii=False,
                )
                + "\n"
            )
        )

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
    def _structure(timeline_id: str, name: str) -> dict:
        empty = {"track_count": 0, "tracks": []}
        return {
            "name": name,
            "id": timeline_id,
            "start_frame": 0,
            "tracks": {
                "video": copy.deepcopy(empty),
                "audio": copy.deepcopy(empty),
                "subtitle": copy.deepcopy(empty),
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

    def _preflight_execution(self) -> dict:
        original = self._current("timeline-original", "Original")
        return self._execution(
            self.bootstrap,
            [
                {"success": True},
                {"name": "Project", "id": "project-1"},
                {"timelines": [{"name": "Original", "id": "timeline-original", "index": 1}]},
                original,
                self._structure("timeline-original", "Original"),
            ],
        )

    def _duplicate_execution(self) -> dict:
        name = self.duplicate_handoff["duplicate_intent"]["requested_duplicate_name"]
        return self._execution(
            self.duplicate_handoff,
            [
                self._current("timeline-original", "Original"),
                {"success": True, "name": name},
                {
                    "timelines": [
                        {"name": "Original", "id": "timeline-original", "index": 1},
                        {"name": name, "id": "timeline-real-duplicate", "index": 2},
                    ]
                },
                self._current("timeline-real-duplicate", name),
                self._structure("timeline-real-duplicate", name),
                {
                    "settings": {
                        "timelineFrameRate": "30",
                        "timelineDropFrameTimecode": "0",
                    }
                },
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

    def test_bootstrap_and_duplicate_recipes_are_closed_and_never_predict_future_id(self):
        self.assertEqual(
            [(row["tool"], row["action"]) for row in self.bootstrap["request_steps"]],
            [
                ("resolve_control", "launch"),
                ("project_manager", "get_current"),
                ("timeline", "list"),
                ("timeline", "get_current"),
                ("timeline", "probe_timeline_structure"),
            ],
        )
        steps = self.duplicate_handoff["request_steps"]
        self.assertEqual([row["action"] for row in steps].count("duplicate"), 1)
        self.assertEqual(steps[1]["target_timeline_id"], "timeline-original")
        self.assertNotIn("timeline-real-duplicate", json.dumps(self.duplicate_handoff))
        self.assertFalse(any("target_timeline_id" in row for row in steps[2:]))

    def test_live_completion_attaches_dry_run_and_emits_post_duplicate_handoff(self):
        before = copy.deepcopy(self.manifest)
        prepared = prepare_phase18a_from_live_bootstrap(
            self.manifest, self.preflight, self.duplicate_execution
        )
        self.assertEqual(self.manifest, before)
        validate_production_run_manifest(prepared)
        self.assertEqual(
            [row["artifact_kind"] for row in prepared["stages"]["phase18a"]["artifacts"]],
            [
                "resolve_media_inventory",
                "bound_resolve_edit_plan",
                "resolve_execution_request",
                "resolve_execution_receipt",
            ],
        )
        inventory = next(
            json.loads(row["artifact_json"])
            for row in prepared["stages"]["phase18a"]["artifacts"]
            if row["artifact_kind"] == "resolve_media_inventory"
        )
        self.assertEqual(inventory["use_context"], "production")
        self.assertEqual(inventory["original_timeline"]["timeline_id"], "timeline-original")
        self.assertEqual(
            inventory["duplicate_timeline"]["timeline_id"], "timeline-real-duplicate"
        )
        self.assertEqual(
            inventory["media_pool_rows"][0]["absolute_path"], str(self.media_path.resolve())
        )
        self.assertEqual(
            inventory["media_pool_rows"][0]["source_sha256"],
            hashlib.sha256(self.media_path.read_bytes()).hexdigest(),
        )

        live = build_phase18a_live_handoff(prepared)
        self.assertEqual(live["duplicate_timeline_id"], "timeline-real-duplicate")
        self.assertEqual(live["original_timeline_id"], "timeline-original")
        self.assertNotIn("duplicate", [row["action"] for row in live["request_steps"]])

    def test_wrong_original_duplicate_list_or_structure_is_rejected(self):
        mutations = []
        wrong_original = copy.deepcopy(self.duplicate_execution)
        wrong_original["results"][0]["result"]["id"] = "different-current"
        mutations.append(wrong_original)

        wrong_response = copy.deepcopy(self.duplicate_execution)
        wrong_response["results"][1]["result"]["name"] = "wrong-name"
        mutations.append(wrong_response)

        wrong_list = copy.deepcopy(self.duplicate_execution)
        wrong_list["results"][2]["result"]["timelines"][1]["id"] = "timeline-original"
        mutations.append(wrong_list)

        wrong_structure = copy.deepcopy(self.duplicate_execution)
        wrong_structure["results"][4]["result"]["tracks"]["video"] = {
            "track_count": 1,
            "tracks": [{"track_index": 1, "items": []}],
        }
        mutations.append(wrong_structure)

        for mutation in mutations:
            with self.subTest(mutation=mutations.index(mutation)):
                with self.assertRaises(BlueprintError):
                    prepare_phase18a_from_live_bootstrap(
                        self.manifest, self.preflight, mutation
                    )

    def test_source_path_fps_and_bytes_remain_bound_to_windows_identity(self):
        wrong_path = copy.deepcopy(self.duplicate_execution)
        wrong_path["results"][6]["result"]["clips"][0]["file_path"] = str(
            self.media_root / "other.mp4"
        )
        with self.assertRaises(BlueprintError):
            prepare_phase18a_from_live_bootstrap(
                self.manifest, self.preflight, wrong_path
            )

        wrong_fps = copy.deepcopy(self.duplicate_execution)
        wrong_fps["results"][6]["result"]["clips"][0]["fps"] = "not-a-rate"
        with self.assertRaises(BlueprintError):
            prepare_phase18a_from_live_bootstrap(
                self.manifest, self.preflight, wrong_fps
            )

        original_bytes = self.media_path.read_bytes()
        self.media_path.write_bytes(b"changed-after-index")
        try:
            with self.assertRaises(BlueprintError):
                prepare_phase18a_from_live_bootstrap(
                    self.manifest, self.preflight, self.duplicate_execution
                )
        finally:
            self.media_path.write_bytes(original_bytes)

    def test_bootstrap_requires_production_empty_phase18a_boundary(self):
        wrong_context = copy.deepcopy(self.manifest)
        wrong_context["execution_context"] = "test_only"
        with self.assertRaises(BlueprintError):
            build_phase18a_bootstrap_handoff(wrong_context)

        prepared = prepare_phase18a_from_live_bootstrap(
            self.manifest, self.preflight, self.duplicate_execution
        )
        with self.assertRaises(BlueprintError):
            build_phase18a_bootstrap_handoff(prepared)

    def test_bridge_bootstrap_and_duplicate_builders_are_read_only_then_complete_saves(self):
        before = self.manifest_path.read_bytes()

        bootstrap = self._bridge_call("build_phase18a_bootstrap_handoff")
        self.assertTrue(bootstrap["ok"], bootstrap)
        self.assertEqual(bootstrap["result"]["handoff"], self.bootstrap)
        self.assertEqual(self.manifest_path.read_bytes(), before)

        duplicate = self._bridge_call(
            "build_phase18a_duplicate_handoff",
            preflight_execution=self.preflight,
        )
        self.assertTrue(duplicate["ok"], duplicate)
        self.assertEqual(duplicate["result"]["handoff"], self.duplicate_handoff)
        self.assertNotIn("timeline-real-duplicate", json.dumps(duplicate))
        self.assertEqual(self.manifest_path.read_bytes(), before)

        completed = self._bridge_call(
            "complete_phase18a_live_bootstrap",
            preflight_execution=self.preflight,
            duplicate_execution=self.duplicate_execution,
        )
        self.assertTrue(completed["ok"], completed)
        self.assertEqual(
            completed["result"]["handoff"]["kind"],
            "phase18a_live_execution_handoff",
        )
        self.assertEqual(
            completed["result"]["handoff"]["duplicate_timeline_id"],
            "timeline-real-duplicate",
        )
        self.assertNotIn(
            "duplicate",
            [row["action"] for row in completed["result"]["handoff"]["request_steps"]],
        )
        self.assertNotEqual(self.manifest_path.read_bytes(), before)
        saved = resume_production_run(self.manifest_path)
        validate_production_run_manifest(saved)
        self.assertEqual(
            [row["artifact_kind"] for row in saved["stages"]["phase18a"]["artifacts"]],
            [
                "resolve_media_inventory",
                "bound_resolve_edit_plan",
                "resolve_execution_request",
                "resolve_execution_receipt",
            ],
        )

    def test_bridge_rejects_stale_captured_results_without_manifest_write(self):
        before = self.manifest_path.read_bytes()
        stale_preflight = copy.deepcopy(self.preflight)
        stale_preflight["handoff"]["manifest_sha256"] = "0" * 64
        rejected = self._bridge_call(
            "build_phase18a_duplicate_handoff",
            preflight_execution=stale_preflight,
        )
        self.assertFalse(rejected["ok"])
        self.assertIn("current canonical handoff", rejected["error"]["message"])
        self.assertEqual(self.manifest_path.read_bytes(), before)

        stale_duplicate = copy.deepcopy(self.duplicate_execution)
        stale_duplicate["handoff"]["manifest_sha256"] = "f" * 64
        rejected = self._bridge_call(
            "complete_phase18a_live_bootstrap",
            preflight_execution=self.preflight,
            duplicate_execution=stale_duplicate,
        )
        self.assertFalse(rejected["ok"])
        self.assertIn("current canonical handoff", rejected["error"]["message"])
        self.assertEqual(self.manifest_path.read_bytes(), before)

    def test_bridge_capabilities_keep_live_resolve_false_and_list_app_internal_steps(self):
        response = json.loads(
            bridge_module.handle_line(
                json.dumps({"command": "capabilities", "params": {}}) + "\n"
            )
        )
        self.assertTrue(response["ok"], response)
        self.assertIs(response["result"]["live_resolve"], False)
        commands = response["result"]["commands"]
        self.assertIn("build_phase18a_bootstrap_handoff", commands)
        self.assertIn("build_phase18a_duplicate_handoff", commands)
        self.assertIn("complete_phase18a_live_bootstrap", commands)


if __name__ == "__main__":
    unittest.main()
