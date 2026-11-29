import copy
import json
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.editing_blueprint import canonical_sha256
from scripts.material_inventory import build_material_inventory, validate_material_inventory, write_material_inventory
from scripts.phase17_contracts import (
    build_reference_frame_review,
    build_reference_mechanical_analysis,
    build_reference_quality_artifact,
    validate_reference_frame_review,
)
from scripts.reference_frame_review_commit import MAX_INTERPRETATION_BYTES, REVIEW_FILENAME, SIDECAR_FILENAME, SIDECAR_GATE_SCOPE
from scripts import macos_app_bridge as bridge_module
from scripts.native_video_v9_readonly import sha256_file
from scripts import production_run as production_run_module
from scripts.macos_app_bridge import BRIDGE_VERSION
from tests.test_phase16 import REAL_DB, REAL_SHA, inventory_in_temp


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts" / "macos_app_bridge.py"


class MacOSAppBridgeTests(unittest.TestCase):
    def setUp(self):
        self.inventory_temp, self.db, self.inventory = inventory_in_temp()
        self.workspace = Path(self.inventory_temp.name)
        self.inventory_path = self.workspace / "inventory.json"
        write_material_inventory(self.inventory, self.inventory_path)
        self.run_root = self.workspace / "runs"
        self._phase19 = None

    def tearDown(self):
        self.inventory_temp.cleanup()

    def call_raw(self, request: str) -> tuple[dict, str]:
        completed = subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=request,
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=20,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("Traceback", completed.stdout)
        self.assertNotIn("Traceback", completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, completed.stdout)
        return json.loads(lines[0]), completed.stderr

    def call(self, command: str, **params) -> dict:
        response, _ = self.call_raw(json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n")
        return response

    def test_cli_process_exits_after_one_request_without_waiting_for_stdin_eof(self):
        process = subprocess.Popen(
            [sys.executable, str(BRIDGE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=ROOT,
        )
        try:
            self.assertIsNotNone(process.stdin)
            self.assertIsNotNone(process.stdout)
            process.stdin.write(json.dumps({"command": "capabilities", "params": {}}) + "\n")
            process.stdin.flush()

            response = json.loads(process.stdout.readline())
            self.assertTrue(response["ok"], response)
            self.assertEqual(process.wait(timeout=5), 0, "single-request bridge must not wait for stdin EOF")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

    def common(self):
        return {"workspace_root": str(self.workspace), "run_root": str(self.run_root)}

    def test_capabilities_and_canonical_structured_response(self):
        response = self.call("capabilities")
        self.assertTrue(response["ok"])
        self.assertEqual(response["error"], None)
        self.assertFalse(response["result"]["live_resolve"])
        self.assertIn("create_idea_run", response["result"]["commands"])

    def test_idea_create_list_inspect_approval_checkpoint_revoke_reapprove(self):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-idea", "profile": "story_montage", "idea": "a quiet walk through winter light", "target_duration_seconds": 6}
        created = self.call("create_idea_run", **params)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["current_stage"], "candidate_review")
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        candidate_summary = created["result"]["candidate_set_summary"]
        manifest = json.loads((self.run_root / "run-idea" / "manifest.json").read_text(encoding="utf-8"))
        candidate_artifact = json.loads(next(
            row["artifact_json"]
            for row in manifest["stages"]["candidate_set"]["artifacts"]
            if row["artifact_kind"] == "candidate_set"
        ))
        self.assertEqual(candidate_summary["candidate_set_sha256"], candidate_artifact["candidate_set_sha256"])
        self.assertGreater(candidate_summary["slot_count"], 0)
        self.assertEqual(candidate_summary["review_required_slot_count"], candidate_summary["slot_count"])
        self.assertGreater(candidate_summary["candidate_count"], 0)
        self.assertEqual(candidate_summary["candidate_count"], candidate_summary["exploratory_only_count"] + candidate_summary["automatic_eligible_count"])
        self.assertGreater(candidate_summary["unique_clip_count"], 0)
        self.assertGreater(candidate_summary["unique_source_count"], 0)
        listed = self.call("list_runs", **self.common())
        self.assertTrue(listed["ok"])
        self.assertEqual([row["run_id"] for row in listed["result"]["runs"]], ["run-idea"])
        self.assertEqual(listed["result"]["runs"][0]["candidate_set_summary"], candidate_summary)
        inspected = self.call("inspect_run", **{**self.common(), "run_id": "run-idea"})
        self.assertEqual(inspected["result"]["stages"]["candidate_review"]["status"], "pending")
        self.assertEqual(inspected["result"]["candidate_set_summary"], candidate_summary)
        approved = self.call("approve", **{**self.common(), "run_id": "run-idea", "gate": "intake"})
        self.assertEqual(approved["result"]["next_action"], "attach_phase17_strict_review")
        checkpoint = self.call("checkpoint", **{**self.common(), "run_id": "run-idea"})
        self.assertEqual(checkpoint["result"]["checkpoint_count"], 1)
        revoked = self.call("revoke", **{**self.common(), "run_id": "run-idea", "gate": "intake"})
        self.assertEqual(revoked["result"]["next_action"], "await_approval:intake")
        reapproved = self.call("approve", **{**self.common(), "run_id": "run-idea", "gate": "intake"})
        self.assertEqual(reapproved["result"]["next_action"], "attach_phase17_strict_review")

    def test_candidate_review_plan_preview_is_gate_bound_batched_and_read_only(self):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-plan", "profile": "story_montage", "idea": "a quiet walk through winter light", "target_duration_seconds": 6}
        self.assertTrue(self.call("create_idea_run", **params)["ok"])
        early = self.call("preview_candidate_review_plan", **{**self.common(), "run_id": "run-plan"})
        self.assertFalse(early["ok"])
        self.assertTrue(self.call("approve", **{**self.common(), "run_id": "run-plan", "gate": "intake"})["ok"])
        manifest_path = self.run_root / "run-plan" / "manifest.json"
        before = manifest_path.read_bytes()
        preview = self.call("preview_candidate_review_plan", **{**self.common(), "run_id": "run-plan"})
        self.assertTrue(preview["ok"], preview)
        plan = preview["result"]["candidate_review_plan"]
        self.assertEqual(plan["schema_version"], 1)
        self.assertEqual(plan["batch_count"], len(plan["batches"]))
        self.assertEqual(plan["total_candidates"], sum(batch["batch_size"] for batch in plan["batches"]))
        self.assertTrue(all(1 <= batch["batch_size"] <= 15 for batch in plan["batches"]))
        self.assertNotIn("candidate_review_plan_sha256", plan)
        self.assertEqual(preview["result"]["summary"]["next_action"], "attach_phase17_strict_review")
        self.assertEqual(manifest_path.read_bytes(), before, "plan preview must not mutate the run manifest")

    def test_early_approval_invalid_manifest_and_malformed_json_are_structured(self):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-early", "profile": "story_montage", "idea": "an idea", "target_duration_seconds": 3}
        self.assertTrue(self.call("create_idea_run", **params)["ok"])
        early = self.call("approve", **{**self.common(), "run_id": "run-early", "gate": "rough_cut"})
        self.assertFalse(early["ok"])
        self.assertEqual(early["error"]["code"], "bridge_error")
        bad, _ = self.call_raw("not-json\n")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "malformed_json")
        bad_dir = self.run_root / "bad"
        bad_dir.mkdir(parents=True)
        (bad_dir / "manifest.json").write_text("{}", encoding="utf-8")
        listed = self.call("list_runs", **self.common())
        invalid = next(row for row in listed["result"]["runs"] if row["run_id"] == "bad")
        self.assertFalse(invalid["valid"])
        self.assertEqual(invalid["error"]["code"], "invalid_manifest")

    def test_artifact_create_and_path_protections(self):
        base = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-base", "profile": "clip_factory", "idea": "short clips", "target_duration_seconds": 4}
        created = self.call("create_idea_run", **base)
        self.assertTrue(created["ok"], created)
        manifest = json.loads((self.run_root / "run-base" / "manifest.json").read_text(encoding="utf-8"))
        entry = json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])
        entry_path = self.workspace / "entry.json"
        entry_path.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        artifact = self.call("create_artifact_run", **{**self.common(), "inventory_path": str(self.inventory_path), "entry_path": str(entry_path), "mode": "create", "profile": "clip_factory", "run_id": "run-artifact"})
        self.assertTrue(artifact["ok"], artifact)
        symlink = self.workspace / "inventory-link.json"
        symlink.symlink_to(self.inventory_path)
        blocked = self.call("create_idea_run", **{**base, "run_id": "run-symlink", "inventory_path": str(symlink)})
        self.assertFalse(blocked["ok"])
        outside = self.workspace.parent / "outside-runs"
        escaped = self.call("create_idea_run", **{**base, "run_id": "run-escape", "run_root": str(outside)})
        self.assertFalse(escaped["ok"])

    def test_database_first_inventory_is_read_only_and_generates_local_artifact(self):
        before = sha256_file(self.db)
        params = {**self.common(), "database_path": str(self.db), "run_id": "run-db", "profile": "talking_head", "idea": "an interview", "target_duration_seconds": 5}
        created = self.call("create_idea_run", **params)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["inventory_source"], "database_readonly_generated_inventory")
        self.assertEqual(before, sha256_file(self.db))
        generated = self.run_root / ".generated-inventory"
        self.assertTrue(any(generated.glob("*.json")))

    def test_inventory_accepts_pretty_json_and_database_path_is_closed(self):
        pretty = self.workspace / "pretty.json"
        pretty.write_text(json.dumps(self.inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        good = self.call("create_idea_run", **{**self.common(), "inventory_path": str(pretty), "run_id": "run-pretty", "profile": "clip_factory", "idea": "a batch", "target_duration_seconds": 3})
        self.assertTrue(good["ok"], good)
        both = self.call("create_idea_run", **{**self.common(), "inventory_path": str(pretty), "database_path": str(self.db), "run_id": "run-both", "profile": "clip_factory", "idea": "a batch", "target_duration_seconds": 3})
        self.assertFalse(both["ok"])
        outside = self.workspace.parent / "not-a-db.txt"
        outside.write_text("not sqlite", encoding="utf-8")
        bad = self.call("create_idea_run", **{**self.common(), "database_path": str(outside), "run_id": "run-bad-db", "profile": "clip_factory", "idea": "a batch", "target_duration_seconds": 3})
        self.assertFalse(bad["ok"])

    def test_repeated_idea_create_without_run_id_creates_distinct_runs(self):
        base = {key: value for key, value in self.common().items() if key != "run_id"}
        params = {**base, "inventory_path": str(self.inventory_path), "profile": "story_montage", "idea": "same local idea", "target_duration_seconds": 3}
        first = self.call("create_idea_run", **params)
        second = self.call("create_idea_run", **params)
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertNotEqual(first["result"]["run_id"], second["result"]["run_id"])

    def _phase19_helper(self):
        if self._phase19 is None:
            from tests.test_phase19 import Phase19RunTests
            self._phase19 = Phase19RunTests()
            self._phase19.setUp()
            self.addCleanup(self._phase19.tearDown)
        return self._phase19

    def _ready_run(self, run_id="run-p21a", brief_suffix="brief"):
        helper = self._phase19_helper()
        brief = helper._brief("story_montage", suffix=brief_suffix)
        entry_path = self.workspace / f"entry-{run_id}.json"
        entry_path.write_text(json.dumps({"brief": brief}, ensure_ascii=False), encoding="utf-8")
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": run_id, "mode": "create", "profile": "story_montage", "entry_path": str(entry_path)}
        created = self.call("create_artifact_run", **params)
        self.assertTrue(created["ok"], created)
        approved = self.call("approve", **{**self.common(), "run_id": run_id, "gate": "intake"})
        self.assertTrue(approved["ok"], approved)
        self.assertEqual(approved["result"]["next_action"], "attach_phase17_strict_review")
        manifest = json.loads((self.run_root / run_id / "manifest.json").read_text(encoding="utf-8"))
        inventory = json.loads(next(row for row in manifest["stages"]["inventory"]["artifacts"] if row["artifact_kind"] == "material_inventory")["artifact_json"])
        helper.inventory = inventory
        return manifest

    def _write_bundle(self, manifest, name="review-bundle.json"):
        bundle = self._phase19_helper()._phase17_bundle(manifest)
        path = self.workspace / name
        path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        return path

    def _attach(self, run_id, bundle_path):
        return self.call("attach_phase17_review", **{**self.common(), "run_id": run_id, "review_bundle_path": str(bundle_path)})

    def test_phase21a_positive_import_saves_atomically_and_exposes_artifact_summaries(self):
        manifest = self._ready_run("run-import")
        bundle_path = self._write_bundle(manifest)
        result = self._attach("run-import", bundle_path)
        self.assertTrue(result["ok"], result)
        summary = result["result"]
        self.assertEqual(summary["next_action"], "await_approval:candidate_review")
        self.assertEqual(summary["stages"]["candidate_review"]["status"], "proposed")
        self.assertEqual(summary["stages"]["candidate_review"]["evidence_context"], "proposed")
        self.assertIn("candidate_review_target", summary["stages"]["candidate_review"]["artifact_kinds"])
        rows = summary["stages"]["candidate_review"]["artifact_summaries"]
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(set(row), {"artifact_kind", "artifact_sha256", "source", "state", "reason"})
            self.assertEqual(row["state"], "attached")
            self.assertEqual(row["source"], "phase17")
            self.assertRegex(row["artifact_sha256"], r"^[0-9a-f]{64}$")
            self.assertIsNone(row["reason"])
        self.assertEqual(summary["stages"]["slot_map"]["artifact_summaries"][0]["artifact_kind"], "slot_map")
        self.assertEqual(summary["stages"]["edit_plan"]["artifact_summaries"][0]["artifact_kind"], "deterministic_edit_plan")
        self.assertEqual(summary["stages"]["phase17_handoff"]["artifact_summaries"][0]["artifact_kind"], "phase17_execution_handoff")
        self.assertEqual(summary["stages"]["phase18a"]["artifact_summaries"], [])
        saved = json.loads((self.run_root / "run-import" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["stages"]["candidate_review"]["status"], "proposed")
        self.assertEqual(saved["next_action"], "await_approval:candidate_review")
        inspected = self.call("inspect_run", **{**self.common(), "run_id": "run-import"})
        self.assertTrue(inspected["ok"], inspected)
        self.assertEqual(inspected["result"]["stages"]["slot_map"]["artifact_summaries"][0]["artifact_sha256"], summary["stages"]["slot_map"]["artifact_summaries"][0]["artifact_sha256"])

    def test_phase21a_early_import_and_reimport_are_rejected(self):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-early", "profile": "story_montage", "idea": "an idea", "target_duration_seconds": 3}
        created = self.call("create_idea_run", **params)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        bundle_path = self.workspace / "unused-bundle.json"
        bundle_path.write_text("{}", encoding="utf-8")
        early = self._attach("run-early", bundle_path)
        self.assertFalse(early["ok"])
        self.assertEqual(early["error"]["code"], "bridge_error")
        self.assertIn("not the current legal action", early["error"]["message"])
        manifest = self._ready_run("run-reimport")
        bundle_path = self._write_bundle(manifest, name="reimport-bundle.json")
        first = self._attach("run-reimport", bundle_path)
        self.assertTrue(first["ok"], first)
        second = self._attach("run-reimport", bundle_path)
        self.assertFalse(second["ok"])
        self.assertIn("not the current legal action", second["error"]["message"])

    def test_phase21a_partial_bundle_and_unknown_fields_are_rejected(self):
        manifest = self._ready_run("run-partial")
        full_bundle = self._phase19_helper()._phase17_bundle(manifest)
        missing = {key: value for key, value in full_bundle.items() if key != "manifests"}
        missing_path = self.workspace / "missing-manifests.json"
        missing_path.write_text(json.dumps(missing, ensure_ascii=False), encoding="utf-8")
        rejected = self._attach("run-partial", missing_path)
        self.assertFalse(rejected["ok"])
        self.assertIn("exactly review_target, review_results, and manifests", rejected["error"]["message"])
        unknown = dict(full_bundle, extra_key={"forged": True})
        unknown_path = self.workspace / "unknown-field.json"
        unknown_path.write_text(json.dumps(unknown, ensure_ascii=False), encoding="utf-8")
        rejected = self._attach("run-partial", unknown_path)
        self.assertFalse(rejected["ok"])
        self.assertIn("exactly review_target, review_results, and manifests", rejected["error"]["message"])
        empty_path = self.workspace / "empty-bundle.json"
        empty_path.write_text("{}", encoding="utf-8")
        rejected = self._attach("run-partial", empty_path)
        self.assertFalse(rejected["ok"])

    def test_phase21a_cross_run_bundle_with_different_blueprint_is_rejected(self):
        source_manifest = self._ready_run("run-source", brief_suffix="source")
        bundle_path = self._write_bundle(source_manifest, name="source-bundle.json")
        target_manifest = self._ready_run("run-target", brief_suffix="target")
        source_blueprint = json.loads(next(row for row in source_manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"])
        target_blueprint = json.loads(next(row for row in target_manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"])
        self.assertNotEqual(source_blueprint["blueprint_id"], target_blueprint["blueprint_id"])
        crossed = self._attach("run-target", bundle_path)
        self.assertFalse(crossed["ok"])
        self.assertEqual(crossed["error"]["code"], "bridge_error")

    def test_phase21a_unsafe_bundle_paths_are_rejected(self):
        manifest = self._ready_run("run-safe")
        bundle = self._phase19_helper()._phase17_bundle(manifest)
        good = self.workspace / "good-bundle.json"
        good.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        symlink = self.workspace / "bundle-link.json"
        symlink.symlink_to(good)
        self.assertFalse(self._attach("run-safe", symlink)["ok"])
        outside = self.workspace.parent / "outside-bundle.json"
        outside.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        self.assertFalse(self._attach("run-safe", outside)["ok"])
        directory = self.workspace / "bundle-dir"
        directory.mkdir()
        self.assertFalse(self._attach("run-safe", directory)["ok"])
        hardlink = self.workspace / "bundle-hardlink.json"
        os.link(good, hardlink)
        self.assertFalse(self._attach("run-safe", hardlink)["ok"])
        os.unlink(hardlink)
        not_json = self.workspace / "not-json.json"
        not_json.write_text("not json", encoding="utf-8")
        self.assertFalse(self._attach("run-safe", not_json)["ok"])
        self.assertTrue(self._attach("run-safe", good)["ok"])

    def test_phase21a_failed_import_leaves_manifest_bytes_and_sha_unchanged(self):
        source_manifest = self._ready_run("run-fail-source", brief_suffix="source")
        bundle_path = self._write_bundle(source_manifest, name="fail-bundle.json")
        self._ready_run("run-fail-target", brief_suffix="target")
        target_path = self.run_root / "run-fail-target" / "manifest.json"
        before = target_path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        crossed = self._attach("run-fail-target", bundle_path)
        self.assertFalse(crossed["ok"])
        self.assertEqual(target_path.read_bytes(), before)
        partial_path = self.workspace / "partial-bundle.json"
        partial_path.write_text('{"review_target": {}}', encoding="utf-8")
        rejected = self._attach("run-fail-target", partial_path)
        self.assertFalse(rejected["ok"])
        after = target_path.read_bytes()
        self.assertEqual(after, before)
        self.assertEqual(hashlib.sha256(after).hexdigest(), before_sha)

    def test_phase21d_preview_positive_replays_in_memory_with_complete_frame_projection(self):
        manifest = self._ready_run("run-p21d-preview")
        bundle_path = self._write_bundle(manifest, name="preview-bundle.json")
        manifest_path = self.run_root / "run-p21d-preview" / "manifest.json"
        before = manifest_path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        target = bundle["review_target"]["targets"][0]
        result = bundle["review_results"][0]
        frame_manifest = bundle["manifests"][target["candidate_id"]]
        base = {**self.common(), "run_id": "run-p21d-preview", "review_bundle_path": str(bundle_path)}
        previewed = self.call("preview_phase17_review_bundle", **base)
        self.assertTrue(previewed["ok"], previewed)
        self.assertEqual(set(previewed["result"]), {"review_workbench", "summary"})
        workbench = previewed["result"]["review_workbench"]
        self.assertIs(workbench["import_ready"], True)
        self.assertEqual(workbench["bundle_sha256"], canonical_sha256(bundle))
        self.assertEqual(workbench["batch_id"], bundle["review_target"]["batch_id"])
        self.assertEqual(workbench["batch_size"], bundle["review_target"]["batch_size"])
        self.assertEqual(workbench["is_tail_batch"], bundle["review_target"]["is_tail_batch"])
        self.assertEqual(workbench["candidate_review_target_sha256"], bundle["review_target"]["candidate_review_target_sha256"])
        updated = production_run_module.attach_phase17_review(manifest, bundle)
        plan = json.loads(next(row for row in updated["stages"]["edit_plan"]["artifacts"] if row["artifact_kind"] == "deterministic_edit_plan")["artifact_json"])
        handoff = json.loads(next(row for row in updated["stages"]["phase17_handoff"]["artifacts"] if row["artifact_kind"] == "phase17_execution_handoff")["artifact_json"])
        self.assertEqual(workbench["deterministic_edit_plan_sha256"], plan["deterministic_edit_plan_sha256"])
        self.assertEqual(workbench["phase17_handoff_sha256"], handoff["phase17_execution_handoff_sha256"])
        candidates = workbench["candidates"]
        self.assertEqual([candidate["candidate_id"] for candidate in candidates], [row["candidate_id"] for row in bundle["review_target"]["targets"]])
        self.assertEqual(workbench["accepted_count"], 1)
        self.assertEqual(workbench["rejected_count"], 0)
        self.assertEqual(workbench["blocking_gap_count"], 0)
        accepted = next(candidate for candidate in candidates if candidate["result_status"] == "accepted")
        self.assertEqual(accepted["candidate_id"], target["candidate_id"])
        self.assertEqual(accepted["slot_id"], target["slot_id"])
        self.assertEqual(accepted["rank"], target["candidate_set_rank"])
        self.assertEqual(accepted["tier"], target["candidate_tier"])
        self.assertEqual(accepted["relative_path"], target["relative_path"])
        self.assertEqual(accepted["candidate_source_start"], target["source_start_seconds"])
        self.assertEqual(accepted["candidate_source_end"], target["source_end_seconds"])
        self.assertEqual(accepted["accepted_source_start"], result["source_start_seconds"])
        self.assertEqual(accepted["accepted_source_end"], result["source_end_seconds"])
        self.assertEqual(accepted["accepted_frame_indices"], result["accepted_frame_indices"])
        self.assertIsNone(accepted["reason"])
        self.assertEqual(accepted["reviewer"], result["reviewer"])
        self.assertEqual(accepted["slot_reasoning"], result["slot_reasoning"])
        self.assertEqual(accepted["transition_notes"], result["transition_notes"])
        self.assertEqual(accepted["quality"], {"status": "verified", "passed": True, "quality_artifact_sha256": result["quality_artifact"]["quality_artifact_sha256"]})
        self.assertEqual(accepted["frame_manifest_sha"], frame_manifest["candidate_frame_manifest_sha256"])
        self.assertEqual(accepted["frame_origin"], frame_manifest["frame_origin"])
        self.assertEqual(accepted["use_context"], frame_manifest["use_context"])
        self.assertEqual(accepted["resolve_binding"], frame_manifest["resolve_binding"])
        frames = accepted["frames"]
        self.assertEqual([frame["index"] for frame in frames], [frame["index"] for frame in frame_manifest["frames"]])
        for frame, manifest_frame in zip(frames, frame_manifest["frames"]):
            self.assertEqual(frame["time_seconds"], manifest_frame["time_seconds"])
            self.assertEqual(frame["absolute_path"], manifest_frame["absolute_path"])
            self.assertEqual(frame["bytes_sha256"], manifest_frame["bytes_sha256"])
            self.assertIs(frame["read"], True)
            self.assertTrue(frame["observation"])
            self.assertEqual(frame["accepted_in_result"], frame["index"] in result["accepted_frame_indices"])
            self.assertTrue(Path(frame["absolute_path"]).is_file())
        analysis = result["visual_analysis"]
        self.assertEqual(accepted["shots"], [{key: shot[key] for key in ("shot_id", "frame_indices", "subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use")} for shot in analysis["shots"]])
        pending = next(candidate for candidate in candidates if candidate["result_status"] == "pending")
        self.assertEqual(pending["candidate_id"], bundle["review_target"]["targets"][1]["candidate_id"])
        self.assertEqual(pending["frames"], [])
        self.assertEqual(pending["shots"], [])
        self.assertIsNone(pending["quality"])
        self.assertIsNone(pending["reason"])
        self.assertIsNone(pending["accepted_source_start"])
        self.assertIsNone(pending["accepted_source_end"])
        self.assertIsNone(pending["accepted_frame_indices"])
        stack = [previewed["result"]]
        raw_keys = []
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if key in {"artifact_json", "visual_analysis", "quality_artifact", "verified_receipt"}:
                        raw_keys.append(key)
                    stack.append(value)
            elif isinstance(item, list):
                stack.extend(item)
        self.assertEqual(raw_keys, [])
        self.assertEqual(previewed["result"]["summary"]["run_id"], "run-p21d-preview")
        self.assertEqual(previewed["result"]["summary"]["next_action"], "attach_phase17_strict_review")
        self.assertEqual(previewed["result"]["summary"]["stages"]["candidate_review"]["status"], "pending")
        self.assertEqual(manifest_path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), before_sha)

    def test_phase21d_preview_accepted_subrange_flags_frames_outside_accepted_range(self):
        manifest = self._ready_run("run-p21d-subrange")
        helper = self._phase19_helper()
        bundle = helper._phase17_bundle(manifest)
        target = bundle["review_target"]["targets"][0]
        result = bundle["review_results"][0]
        frame_manifest = bundle["manifests"][target["candidate_id"]]
        subrange_end = target["source_start_seconds"] + 0.1
        from scripts.phase17_contracts import build_candidate_review_result
        sub = build_candidate_review_result(target, frame_manifest, result["visual_analysis"], quality_artifact=result["quality_artifact"], source_start_seconds=target["source_start_seconds"], source_end_seconds=subrange_end)
        self.assertEqual(sub["accepted_frame_indices"], [1])
        sub_bundle = {"review_target": bundle["review_target"], "review_results": [sub], "manifests": bundle["manifests"]}
        sub_path = self.workspace / "subrange-preview.json"
        sub_path.write_text(json.dumps(sub_bundle, ensure_ascii=False), encoding="utf-8")
        manifest_path = self.run_root / "run-p21d-subrange" / "manifest.json"
        before = manifest_path.read_bytes()
        previewed = self.call("preview_phase17_review_bundle", **{**self.common(), "run_id": "run-p21d-subrange", "review_bundle_path": str(sub_path)})
        self.assertTrue(previewed["ok"], previewed)
        workbench = previewed["result"]["review_workbench"]
        self.assertEqual(workbench["accepted_count"], 1)
        accepted = workbench["candidates"][0]
        self.assertEqual(accepted["candidate_source_start"], target["source_start_seconds"])
        self.assertEqual(accepted["candidate_source_end"], target["source_end_seconds"])
        self.assertEqual(accepted["accepted_source_start"], target["source_start_seconds"])
        self.assertEqual(accepted["accepted_source_end"], subrange_end)
        self.assertEqual(accepted["accepted_frame_indices"], [1])
        self.assertEqual([frame["accepted_in_result"] for frame in accepted["frames"]], [True, False])
        self.assertEqual(manifest_path.read_bytes(), before)

    def test_phase21d_preview_invalid_and_tampered_bundles_fail_closed_without_saving(self):
        manifest = self._ready_run("run-p21d-fail")
        manifest_path = self.run_root / "run-p21d-fail" / "manifest.json"
        bundle = self._phase19_helper()._phase17_bundle(manifest)
        before = manifest_path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        base = {**self.common(), "run_id": "run-p21d-fail"}
        partial = {key: value for key, value in bundle.items() if key != "manifests"}
        partial_path = self.workspace / "partial-preview.json"
        partial_path.write_text(json.dumps(partial, ensure_ascii=False), encoding="utf-8")
        rejected = self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(partial_path)})
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "bridge_error")
        self.assertIn("exactly review_target, review_results, and manifests", rejected["error"]["message"])
        duplicate = dict(bundle, review_results=bundle["review_results"] + bundle["review_results"])
        duplicate_path = self.workspace / "duplicate-preview.json"
        duplicate_path.write_text(json.dumps(duplicate, ensure_ascii=False), encoding="utf-8")
        rejected = self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(duplicate_path)})
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "bridge_error")
        unknown = copy.deepcopy(bundle)
        forged = copy.deepcopy(unknown["review_results"][0])
        forged["candidate_id"] = "f" * 64
        unknown["review_results"] = unknown["review_results"] + [forged]
        unknown_path = self.workspace / "unknown-preview.json"
        unknown_path.write_text(json.dumps(unknown, ensure_ascii=False), encoding="utf-8")
        rejected = self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(unknown_path)})
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "bridge_error")
        frame_path = Path(bundle["manifests"][bundle["review_target"]["targets"][0]["candidate_id"]]["frames"][0]["absolute_path"])
        original_frame_bytes = frame_path.read_bytes()
        frame_path.write_bytes(b"tampered-preview-frame")
        try:
            rejected = self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(partial_path)})
            self.assertFalse(rejected["ok"])
            tampered_path = self.workspace / "tampered-preview.json"
            tampered_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
            rejected = self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(tampered_path)})
            self.assertFalse(rejected["ok"])
            self.assertIn("frame bytes SHA mismatch", rejected["error"]["message"])
        finally:
            frame_path.write_bytes(original_frame_bytes)
        self.assertEqual(manifest_path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), before_sha)
        good_path = self.workspace / "good-preview.json"
        good_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(good_path)})["ok"])
        self.assertEqual(manifest_path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), before_sha)

    def test_phase21d_preview_unsafe_bundle_paths_are_rejected(self):
        manifest = self._ready_run("run-p21d-safe")
        bundle = self._phase19_helper()._phase17_bundle(manifest)
        good = self.workspace / "good-preview.json"
        good.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        base = {**self.common(), "run_id": "run-p21d-safe"}
        manifest_path = self.run_root / "run-p21d-safe" / "manifest.json"
        before = manifest_path.read_bytes()
        symlink = self.workspace / "preview-link.json"
        symlink.symlink_to(good)
        self.assertFalse(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(symlink)})["ok"])
        outside = self.workspace.parent / "outside-preview.json"
        outside.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        self.assertFalse(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(outside)})["ok"])
        directory = self.workspace / "preview-dir"
        directory.mkdir()
        self.assertFalse(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(directory)})["ok"])
        hardlink = self.workspace / "preview-hardlink.json"
        os.link(good, hardlink)
        self.assertFalse(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(hardlink)})["ok"])
        os.unlink(hardlink)
        not_json = self.workspace / "preview-not-json.json"
        not_json.write_text("not json", encoding="utf-8")
        self.assertFalse(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(not_json)})["ok"])
        self.assertTrue(self.call("preview_phase17_review_bundle", **{**base, "review_bundle_path": str(good)})["ok"])
        self.assertEqual(manifest_path.read_bytes(), before)

    def _phase18a_runtime_file(self, run_id="run-p18a-bridge"):
        helper = self._phase19_helper()
        manifest, bundle = helper._phase18a_ready(run_id=run_id, execution_context="test_only")
        manifest["run_directory_sha256"] = production_run_module._run_directory_sha256(self.run_root, run_id)
        manifest = production_run_module._recompute_manifest(manifest)
        production_run_module.validate_production_run_manifest(manifest)
        run_dir = self.run_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        production_run_module._atomic_write_manifest(run_dir / "manifest.json", manifest, allow_existing=False)
        a, runtime = helper._phase18a_runtime(manifest, bundle)
        self.addCleanup(a.tearDown)
        runtime_path = self.workspace / f"{run_id}-runtime.json"
        runtime_path.write_text(json.dumps(runtime, ensure_ascii=False), encoding="utf-8")
        return runtime_path

    def _prepare(self, run_id, runtime_path):
        return self.call("prepare_phase18a_dry_run", **{**self.common(), "run_id": run_id, "media_inventory_path": str(runtime_path)})

    def test_phase21d_capabilities_include_preview_and_live_commands(self):
        response = self.call("capabilities")
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["bridge_version"], BRIDGE_VERSION)
        self.assertIn("preview_phase17_review_bundle", response["result"]["commands"])
        self.assertIn("prepare_phase18a_dry_run", response["result"]["commands"])
        self.assertIn("build_phase18a_live_handoff", response["result"]["commands"])
        self.assertIn("import_phase18a_live_result", response["result"]["commands"])
        self.assertIn("preview_phase18b1_bundle", response["result"]["commands"])
        self.assertIn("preview_delivery_bundle", response["result"]["commands"])
        self.assertFalse(response["result"]["live_resolve"])

    def test_phase21b_prepare_phase18a_dry_run_positive_forward(self):
        runtime_path = self._phase18a_runtime_file("run-p18a-forward")
        manifest_path = self.run_root / "run-p18a-forward" / "manifest.json"
        before = manifest_path.read_bytes()
        prepared = self._prepare("run-p18a-forward", runtime_path)
        self.assertTrue(prepared["ok"], prepared)
        summary = prepared["result"]
        self.assertEqual(summary["current_stage"], "phase18a")
        self.assertEqual(summary["next_action"], "attach_phase18a_execution_artifacts")
        self.assertEqual(summary["stages"]["phase18a"]["status"], "pending")
        self.assertEqual(summary["stages"]["phase18a"]["evidence_context"], "pending_review")
        self.assertEqual(summary["stages"]["phase18a"]["artifact_kinds"], ["resolve_media_inventory", "bound_resolve_edit_plan", "resolve_execution_request", "resolve_execution_receipt"])
        self.assertTrue(summary["stages"]["phase18a"]["artifact_summaries"])
        for row in summary["stages"]["phase18a"]["artifact_summaries"]:
            self.assertEqual(row["state"], "attached")
            self.assertRegex(row["artifact_sha256"], r"^[0-9a-f]{64}$")
        preview = summary["phase18a_preview"]
        self.assertEqual(preview["phase_status"], "pending")
        self.assertEqual(preview["receipt_status"], "dry_run_verified")
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["stages"]["phase18a"]["status"], "pending")
        self.assertEqual(saved["trust_chain"]["resolve_execution_request_sha256"], preview["request_sha256"])
        self.assertNotEqual(before, manifest_path.read_bytes())
        inspected = self.call("inspect_run", **{**self.common(), "run_id": "run-p18a-forward"})
        self.assertTrue(inspected["ok"], inspected)
        self.assertEqual(inspected["result"]["phase18a_preview"], preview)
        listed = self.call("list_runs", **self.common())
        self.assertTrue(listed["ok"])
        row = next(item for item in listed["result"]["runs"] if item["run_id"] == "run-p18a-forward")
        self.assertEqual(row["phase18a_preview"]["request_sha256"], preview["request_sha256"])

    def test_phase21b_phase18a_preview_parsed_from_attached_artifacts_without_artifact_json(self):
        runtime_path = self._phase18a_runtime_file("run-p18a-preview")
        prepared = self._prepare("run-p18a-preview", runtime_path)
        self.assertTrue(prepared["ok"], prepared)
        preview = prepared["result"]["phase18a_preview"]
        self.assertNotIn("artifact_json", json.dumps(preview))
        saved = json.loads((self.run_root / "run-p18a-preview" / "manifest.json").read_text(encoding="utf-8"))
        bound = json.loads(next(row for row in saved["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "bound_resolve_edit_plan")["artifact_json"])
        request = json.loads(next(row for row in saved["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_request")["artifact_json"])
        receipt = json.loads(next(row for row in saved["stages"]["phase18a"]["artifacts"] if row["artifact_kind"] == "resolve_execution_receipt")["artifact_json"])
        self.assertEqual(preview["phase_status"], saved["stages"]["phase18a"]["status"])
        self.assertEqual(preview["request_sha256"], request["resolve_execution_request_sha256"])
        self.assertEqual(preview["receipt_status"], receipt["status"])
        self.assertEqual(preview["original_timeline"], {"timeline_id": bound["original_timeline"]["timeline_id"], "timeline_name": bound["original_timeline"]["timeline_name"], "timeline_index": bound["original_timeline"]["timeline_index"]})
        self.assertEqual(preview["duplicate_timeline"], {"timeline_id": bound["duplicate_timeline"]["timeline_id"], "timeline_name": bound["duplicate_timeline"]["timeline_name"], "timeline_index": bound["duplicate_timeline"]["timeline_index"]})
        self.assertNotEqual(preview["original_timeline"]["timeline_id"], preview["duplicate_timeline"]["timeline_id"])
        self.assertEqual(preview["track_creation_steps"], bound["track_creation_steps"])
        expected_placements = []
        for track in bound["tracks"]:
            for item in track["placements"]:
                expected_placements.append({key: item[key] for key in ("execution_placement_id", "slot_id", "media_pool_item_id", "track_index", "source_start_frame", "source_end_frame", "record_start_frame", "record_end_frame", "record_start_frame_absolute", "record_end_frame_absolute")})
        self.assertEqual(preview["planned_placements"], expected_placements)
        self.assertTrue(preview["planned_placements"])
        for placement in preview["planned_placements"]:
            self.assertEqual(set(placement), {"execution_placement_id", "slot_id", "media_pool_item_id", "track_index", "source_start_frame", "source_end_frame", "record_start_frame", "record_end_frame", "record_start_frame_absolute", "record_end_frame_absolute"})
        expected_actions = [{"sequence": step["sequence"], "tool": step["tool"], "action": step["action"], "target_timeline_id": step["target_timeline_id"], "readback_required": step["readback_required"]} for step in request["steps"]]
        self.assertEqual(preview["request_actions"], expected_actions)
        duplicate_id = preview["duplicate_timeline"]["timeline_id"]
        for action in preview["request_actions"]:
            self.assertEqual(set(action), {"sequence", "tool", "action", "target_timeline_id", "readback_required"})
            self.assertEqual(action["target_timeline_id"], duplicate_id)
        self.assertNotIn("duplicate", [action["action"] for action in preview["request_actions"]])
        self.assertIs(preview["post_append_picture_repair_required"], True)
        self.assertEqual(preview["approval_policy"], request["approval_policy"])
        self.assertIs(preview["approval_policy"]["confirm_token_persisted"], False)
        self.assertNotIn("confirm_token", preview["approval_policy"])

    def test_phase21b_prepare_phase18a_early_and_reimport_are_rejected(self):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-p18a-early", "profile": "story_montage", "idea": "an idea", "target_duration_seconds": 3}
        created = self.call("create_idea_run", **params)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        stub = self.workspace / "stub-runtime.json"
        stub.write_text("{}", encoding="utf-8")
        early_path = self.run_root / "run-p18a-early" / "manifest.json"
        early_bytes = early_path.read_bytes()
        early = self._prepare("run-p18a-early", stub)
        self.assertFalse(early["ok"])
        self.assertEqual(early["error"]["code"], "bridge_error")
        self.assertIn("exact attach_phase18a_execution_artifacts boundary", early["error"]["message"])
        self.assertEqual(early_path.read_bytes(), early_bytes)
        inspected = self.call("inspect_run", **{**self.common(), "run_id": "run-p18a-early"})
        self.assertTrue(inspected["ok"], inspected)
        self.assertNotIn("phase18a_preview", inspected["result"])
        self._ready_run("run-p18a-strict")
        strict_path = self.run_root / "run-p18a-strict" / "manifest.json"
        strict_bytes = strict_path.read_bytes()
        strict = self._prepare("run-p18a-strict", stub)
        self.assertFalse(strict["ok"])
        self.assertIn("exact attach_phase18a_execution_artifacts boundary", strict["error"]["message"])
        self.assertEqual(strict_path.read_bytes(), strict_bytes)
        runtime_path = self._phase18a_runtime_file("run-p18a-reimport")
        first = self._prepare("run-p18a-reimport", runtime_path)
        self.assertTrue(first["ok"], first)
        reimport_path = self.run_root / "run-p18a-reimport" / "manifest.json"
        after_first = reimport_path.read_bytes()
        second = self._prepare("run-p18a-reimport", runtime_path)
        self.assertFalse(second["ok"])
        self.assertEqual(second["error"]["code"], "bridge_error")
        self.assertIn("already has attached artifacts", second["error"]["message"])
        self.assertEqual(reimport_path.read_bytes(), after_first)

    def test_phase21b_prepare_phase18a_unsafe_media_inventory_paths_are_rejected(self):
        good = self._phase18a_runtime_file("run-p18a-safe")
        base = {**self.common(), "run_id": "run-p18a-safe"}
        symlink = self.workspace / "runtime-link.json"
        symlink.symlink_to(good)
        self.assertFalse(self.call("prepare_phase18a_dry_run", **{**base, "media_inventory_path": str(symlink)})["ok"])
        outside = self.workspace.parent / "outside-runtime.json"
        outside.write_text(json.dumps({"use_context": "synthetic_test"}), encoding="utf-8")
        self.assertFalse(self.call("prepare_phase18a_dry_run", **{**base, "media_inventory_path": str(outside)})["ok"])
        directory = self.workspace / "runtime-dir"
        directory.mkdir()
        self.assertFalse(self.call("prepare_phase18a_dry_run", **{**base, "media_inventory_path": str(directory)})["ok"])
        hardlink = self.workspace / "runtime-hardlink.json"
        os.link(good, hardlink)
        self.assertFalse(self.call("prepare_phase18a_dry_run", **{**base, "media_inventory_path": str(hardlink)})["ok"])
        os.unlink(hardlink)
        not_json = self.workspace / "not-json.json"
        not_json.write_text("not json", encoding="utf-8")
        self.assertFalse(self.call("prepare_phase18a_dry_run", **{**base, "media_inventory_path": str(not_json)})["ok"])
        self.assertTrue(self.call("prepare_phase18a_dry_run", **{**base, "media_inventory_path": str(good)})["ok"])

    def test_phase21b_prepare_phase18a_failure_leaves_manifest_bytes_and_sha_unchanged(self):
        runtime_path = self._phase18a_runtime_file("run-p18a-fail")
        manifest_path = self.run_root / "run-p18a-fail" / "manifest.json"
        before = manifest_path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        wrong_context = self.workspace / "wrong-context.json"
        wrong_context.write_text(json.dumps({"use_context": "production"}), encoding="utf-8")
        rejected = self._prepare("run-p18a-fail", wrong_context)
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "bridge_error")
        self.assertIn("use_context=synthetic_test", rejected["error"]["message"])
        self.assertEqual(manifest_path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), before_sha)
        non_object = self.workspace / "non-object.json"
        non_object.write_text("[1, 2, 3]", encoding="utf-8")
        rejected = self._prepare("run-p18a-fail", non_object)
        self.assertFalse(rejected["ok"])
        self.assertIn("must contain a JSON object", rejected["error"]["message"])
        self.assertEqual(manifest_path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), before_sha)
        good = self._prepare("run-p18a-fail", runtime_path)
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["result"]["phase18a_preview"]["phase_status"], "pending")

    def test_phase21c_live_handoff_requires_production_and_is_read_only(self):
        runtime_path = self._phase18a_runtime_file("run-p21c-handoff-gate")
        prepared = self._prepare("run-p21c-handoff-gate", runtime_path)
        self.assertTrue(prepared["ok"], prepared)
        manifest_path = self.run_root / "run-p21c-handoff-gate" / "manifest.json"
        before = manifest_path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        rejected = self.call("build_phase18a_live_handoff", **{**self.common(), "run_id": "run-p21c-handoff-gate"})
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "bridge_error")
        self.assertIn("execution_context=production", rejected["error"]["message"])
        self.assertEqual(manifest_path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), before_sha)
        inspected = self.call("inspect_run", **{**self.common(), "run_id": "run-p21c-handoff-gate"})
        self.assertTrue(inspected["ok"], inspected)
        self.assertNotIn("phase18a_live_status", inspected["result"])

    def test_phase21c_live_import_requires_production_and_failure_is_read_only(self):
        runtime_path = self._phase18a_runtime_file("run-p21c-import-gate")
        prepared = self._prepare("run-p21c-import-gate", runtime_path)
        self.assertTrue(prepared["ok"], prepared)
        manifest_path = self.run_root / "run-p21c-import-gate" / "manifest.json"
        before = manifest_path.read_bytes()
        bundle = self.workspace / "gate-bundle.json"
        bundle.write_text(json.dumps({"media_inventory": {}, "bound_edit_plan": {}, "request": {}, "receipt": {}}), encoding="utf-8")
        rejected = self.call("import_phase18a_live_result", **{**self.common(), "run_id": "run-p21c-import-gate", "result_bundle_path": str(bundle)})
        self.assertFalse(rejected["ok"])
        self.assertIn("execution_context=production", rejected["error"]["message"])
        self.assertEqual(manifest_path.read_bytes(), before)
        self._ready_run("run-p21c-import-prod")
        prod_path = self.run_root / "run-p21c-import-prod" / "manifest.json"
        before_prod = prod_path.read_bytes()
        before_sha = hashlib.sha256(before_prod).hexdigest()
        partial = self.workspace / "partial-live-bundle.json"
        partial.write_text(json.dumps({"media_inventory": {}, "receipt": {}}), encoding="utf-8")
        rejected = self.call("import_phase18a_live_result", **{**self.common(), "run_id": "run-p21c-import-prod", "result_bundle_path": str(partial)})
        self.assertFalse(rejected["ok"])
        self.assertIn("closed", rejected["error"]["message"])
        after = prod_path.read_bytes()
        self.assertEqual(after, before_prod)
        self.assertEqual(hashlib.sha256(after).hexdigest(), before_sha)
        empty = self.workspace / "empty-live-bundle.json"
        empty.write_text(json.dumps({"media_inventory": {}, "bound_edit_plan": {}, "request": {}, "receipt": {}}), encoding="utf-8")
        rejected = self.call("import_phase18a_live_result", **{**self.common(), "run_id": "run-p21c-import-prod", "result_bundle_path": str(empty)})
        self.assertFalse(rejected["ok"])
        self.assertIn("attach_phase18a_execution_artifacts boundary", rejected["error"]["message"])
        self.assertEqual(prod_path.read_bytes(), before_prod)

    def test_phase21c_live_import_unsafe_result_paths_are_rejected(self):
        self._ready_run("run-p21c-unsafe")
        manifest_path = self.run_root / "run-p21c-unsafe" / "manifest.json"
        before = manifest_path.read_bytes()
        bundle = self.workspace / "live-bundle.json"
        bundle.write_text(json.dumps({"media_inventory": {}, "bound_edit_plan": {}, "request": {}, "receipt": {}}), encoding="utf-8")
        base = {**self.common(), "run_id": "run-p21c-unsafe"}
        symlink = self.workspace / "live-link.json"
        symlink.symlink_to(bundle)
        self.assertFalse(self.call("import_phase18a_live_result", **{**base, "result_bundle_path": str(symlink)})["ok"])
        outside = self.workspace.parent / "outside-live-bundle.json"
        outside.write_text(json.dumps({"media_inventory": {}}), encoding="utf-8")
        self.assertFalse(self.call("import_phase18a_live_result", **{**base, "result_bundle_path": str(outside)})["ok"])
        directory = self.workspace / "live-dir"
        directory.mkdir()
        self.assertFalse(self.call("import_phase18a_live_result", **{**base, "result_bundle_path": str(directory)})["ok"])
        hardlink = self.workspace / "live-hardlink.json"
        os.link(bundle, hardlink)
        self.assertFalse(self.call("import_phase18a_live_result", **{**base, "result_bundle_path": str(hardlink)})["ok"])
        os.unlink(hardlink)
        not_json = self.workspace / "live-not-json.json"
        not_json.write_text("not json", encoding="utf-8")
        self.assertFalse(self.call("import_phase18a_live_result", **{**base, "result_bundle_path": str(not_json)})["ok"])
        non_object = self.workspace / "live-non-object.json"
        non_object.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertFalse(self.call("import_phase18a_live_result", **{**base, "result_bundle_path": str(non_object)})["ok"])
        self.assertEqual(manifest_path.read_bytes(), before)

    def test_phase21c_live_status_compact_helper_is_manifest_derived(self):
        from scripts import macos_app_bridge as bridge_module

        def artifact(kind, value):
            return {"artifact_kind": kind, "state": "attached", "artifact_json": json.dumps(value, ensure_ascii=False)}

        policy = {"human_approval_required": True, "ephemeral_confirm_token_required_at_execution": True, "confirm_token_persisted": False}
        request = {"resolve_execution_request_sha256": "r" * 64, "original_timeline_id": "orig-1", "duplicate_timeline_id": "dupe-1", "approval_policy": policy}
        media = {"original_timeline": {"timeline_name": "Original"}, "duplicate_timeline": {"timeline_name": "Original plan-1"}}

        def manifest_for(receipt, status, context):
            return {
                "execution_context": "production",
                "production_run_manifest_sha256": "m" * 64,
                "trust_chain": {"resolve_execution_request_sha256": "r" * 64},
                "stages": {"phase18a": {"status": status, "evidence_context": context, "artifacts": [
                    artifact("resolve_media_inventory", media),
                    artifact("bound_resolve_edit_plan", {}),
                    artifact("resolve_execution_request", request),
                    artifact("resolve_execution_receipt", receipt),
                ]}},
            }

        dry = manifest_for({"status": "dry_run_verified"}, "pending", "pending_review")
        status = bridge_module._phase18a_live_status(dry)
        self.assertIsNotNone(status)
        self.assertEqual(status["live_state"], "ready_for_controlled_execution")
        self.assertIs(status["ready_for_controlled_execution"], True)
        self.assertIs(status["verified"], False)
        self.assertEqual(status["manifest_sha256"], "m" * 64)
        self.assertEqual(status["request_sha256"], "r" * 64)
        self.assertEqual(status["duplicate_timeline_id"], "dupe-1")
        self.assertEqual(status["duplicate_timeline_name"], "Original plan-1")
        self.assertIs(status["requires_explicit_human_confirmation"], True)
        self.assertIs(status["ephemeral_confirm_token_required"], True)
        self.assertIs(status["confirm_token_persisted"], False)
        self.assertNotIn("request_steps", json.dumps(status))
        self.assertNotIn("approval_policy", json.dumps(status))
        stack = [status]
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
        executed = manifest_for({"status": "executed_verified"}, "verified", "production_readback")
        status = bridge_module._phase18a_live_status(executed)
        self.assertEqual(status["live_state"], "executed_verified")
        self.assertIs(status["verified"], True)
        self.assertIs(status["ready_for_controlled_execution"], False)
        self.assertEqual(status["evidence_context"], "production_readback")
        self.assertNotIn("duplicate_timeline_id", status)
        self.assertNotIn("ephemeral_confirm_token_required", status)
        self.assertIsNone(bridge_module._phase18a_live_status({**dry, "execution_context": "test_only"}))
        early = {**dry, "stages": {"phase18a": {"status": "pending", "evidence_context": "none", "artifacts": []}}}
        self.assertIsNone(bridge_module._phase18a_live_status(early))
        self.assertIsNone(bridge_module._phase18a_live_status({}))

    def test_phase21c_handoff_core_forwarding_in_process_mock(self):
        from scripts import macos_app_bridge as bridge_module
        helper = self._phase19_helper()
        manifest, _ = helper._phase18a_ready(run_id="run-p21c-forward", execution_context="production")
        manifest["run_directory_sha256"] = production_run_module._run_directory_sha256(self.run_root, "run-p21c-forward")
        manifest = production_run_module._recompute_manifest(manifest)
        production_run_module.validate_production_run_manifest(manifest)
        run_dir = self.run_root / "run-p21c-forward"
        run_dir.mkdir(parents=True, exist_ok=True)
        production_run_module._atomic_write_manifest(run_dir / "manifest.json", manifest, allow_existing=False)
        manifest_path = run_dir / "manifest.json"
        before = manifest_path.read_bytes()
        fake_handoff = {"kind": "phase18a_live_execution_handoff", "run_id": "run-p21c-forward", "manifest_sha256": manifest["production_run_manifest_sha256"]}
        request = json.dumps({"command": "build_phase18a_live_handoff", "params": {**self.common(), "run_id": "run-p21c-forward"}}) + "\n"
        with mock.patch.object(bridge_module, "build_phase18a_live_handoff", return_value=fake_handoff) as core:
            response = json.loads(bridge_module.handle_line(request))
        self.assertTrue(response["ok"], response)
        self.assertEqual(set(response["result"]), {"handoff", "summary"})
        self.assertEqual(response["result"]["handoff"], fake_handoff)
        self.assertEqual(response["result"]["summary"]["run_id"], "run-p21c-forward")
        core.assert_called_once()
        self.assertEqual(core.call_args.args[0]["run_id"], "run-p21c-forward")
        self.assertEqual(core.call_args.args[0]["execution_context"], "production")
        self.assertEqual(manifest_path.read_bytes(), before)

    def test_phase21a_pending_artifact_summary_keeps_nullable_sha_and_state_reason(self):
        self._ready_run("run-pending")
        from scripts import production_run as production_run_module
        manifest_path = self.run_root / "run-pending" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["stages"]["candidate_review"]["artifacts"].append({"run_id": "run-pending", "state": "pending", "artifact_kind": "candidate_frame_manifest", "artifact_json": None, "artifact_sha256": None, "source": "system", "reason": "waiting for the review bundle"})
        manifest = production_run_module._recompute_manifest(manifest)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False) + "\n", encoding="utf-8")
        inspected = self.call("inspect_run", **{**self.common(), "run_id": "run-pending"})
        self.assertTrue(inspected["ok"], inspected)
        rows = inspected["result"]["stages"]["candidate_review"]["artifact_summaries"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["artifact_kind"], "candidate_frame_manifest")
        self.assertIsNone(rows[0]["artifact_sha256"])
        self.assertEqual(rows[0]["state"], "pending")
        self.assertEqual(rows[0]["source"], "system")
        self.assertEqual(rows[0]["reason"], "waiting for the review bundle")

    # ---- Phase 21E helper -> bridge thin integration -------------------------

    def _write_manifest(self, manifest, run_id):
        from scripts import production_run as production_run_module
        manifest = copy.deepcopy(manifest)
        manifest["run_directory_sha256"] = production_run_module._run_directory_sha256(self.run_root, run_id)
        manifest = production_run_module._recompute_manifest(manifest)
        production_run_module.validate_production_run_manifest(manifest)
        run_dir = self.run_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        production_run_module._atomic_write_manifest(run_dir / "manifest.json", manifest, allow_existing=False)
        return run_dir / "manifest.json"

    def _write_bundle_file(self, bundle, name):
        path = self.workspace / name
        path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        return path

    def _phase18b1_run(self, run_id, profile="story_montage"):
        from tests.test_phase19 import Phase19RunTests
        p19 = Phase19RunTests()
        p19.setUp()
        self.addCleanup(p19.tearDown)
        manifest, ctx, a = p19._phase18b1_ready(run_id=run_id, profile=profile)
        self.addCleanup(a.tearDown)
        self.assertEqual(manifest["next_action"], "attach_phase18b1_artifacts")
        self.assertEqual(manifest["stages"]["audio_captions"]["artifacts"], [])
        path = self._write_manifest(manifest, run_id)
        return p19, ctx, path

    def _production_phase18b1_run(self, run_id):
        from tests.test_phase19 import Phase19RunTests
        from scripts.production_run import attach_phase18a_artifacts

        p19 = Phase19RunTests()
        p19.setUp()
        self.addCleanup(p19.tearDown)
        manifest, phase17 = p19._phase18a_ready(
            run_id=run_id, execution_context="production"
        )
        a, runtime, bound, request, executed = p19._phase18a_executed(manifest, phase17)
        self.addCleanup(a.tearDown)
        manifest = attach_phase18a_artifacts(
            manifest,
            {
                "media_inventory": runtime,
                "bound_edit_plan": bound,
                "request": request,
                "receipt": executed,
            },
        )
        self.assertEqual(manifest["next_action"], "attach_phase18b1_artifacts")
        path = self._write_manifest(manifest, run_id)
        return manifest, path

    def test_phase18b_live_bridge_builds_b1_review_and_b2_prepare_without_external_bundles(self):
        run_id = "run-phase18b-live-bridge"
        _, manifest_path = self._production_phase18b1_run(run_id)
        before = manifest_path.read_bytes()
        base = {**self.common(), "run_id": run_id}

        built = self.call("build_phase18b1_review_handoff", **base)
        self.assertTrue(built["ok"], built)
        directive = built["result"]["directive"]
        self.assertEqual(directive["kind"], "phase18b1_review")
        self.assertEqual(directive["run_id"], run_id)
        self.assertEqual(
            [row["action"] for row in directive["steps"]],
            ["set_current", "get_current", "get_transcript"],
        )
        handoff_path = Path(built["result"]["handoff_path"])
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        duplicate = handoff["phase18a_binding"]["duplicate_timeline"]
        results = [
            {"success": True},
            {
                "name": duplicate["name"], "id": duplicate["id"],
                "start_frame": 0, "end_frame": 300,
                "start_timecode": "00:00:00:00",
            },
            {
                "text": "One line", "cue_count": 1, "has_subtitles": True,
                "cues": [{"text": "One line", "start": 0, "end": 100}],
            },
        ]
        log = {
            "schema_version": 1,
            "kind": directive["kind"],
            "run_id": run_id,
            "entries": [
                {
                    "sequence": step["sequence"], "server": step["server"],
                    "tool": step["tool"], "action": step["action"],
                    "tool_use_id": f"b1:{step['sequence']}", "result": result,
                }
                for step, result in zip(directive["steps"], results)
            ],
        }
        completed = self.call(
            "complete_phase18b1_live_execution",
            **{**base, "handoff_path": str(handoff_path), "execution_log": log},
        )
        self.assertTrue(completed["ok"], completed)
        self.assertTrue(completed["result"]["workbench"]["import_ready"])
        self.assertEqual(manifest_path.read_bytes(), before)

        imported = self.call(
            "import_phase18b1_bundle",
            **{**base, "bundle_path": completed["result"]["bundle_path"]},
        )
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["result"]["next_action"], "await_live_grade_or_visual_qc")

        b2 = self.call(
            "build_phase18b2_prepare_handoff",
            **{**base, "style_name": "restrained documentary", "reference_words": "quiet natural light"},
        )
        self.assertTrue(b2["ok"], b2)
        self.assertEqual(b2["result"]["directive"]["kind"], "phase18b2_prepare")
        self.assertEqual(b2["result"]["directive"]["steps"][0]["server"], "davinci-resolve-advanced")

    def test_phase18b_delivery_bridge_uses_explicit_profile_subject_approval(self):
        from tests.test_phase19 import Phase19RunTests
        from scripts.production_run import (
            attach_phase18a_artifacts,
            attach_phase18b1_artifacts,
            attach_phase18b2_artifacts,
            record_approval,
        )

        run_id = "run-phase18b-delivery-live"
        p19 = Phase19RunTests()
        p19.setUp()
        self.addCleanup(p19.tearDown)
        manifest, phase17 = p19._phase18a_ready(
            run_id=run_id, execution_context="production"
        )
        a, runtime, bound, request, executed = p19._phase18a_executed(manifest, phase17)
        self.addCleanup(a.tearDown)
        manifest = attach_phase18a_artifacts(
            manifest,
            {"media_inventory": runtime, "bound_edit_plan": bound, "request": request, "receipt": executed},
        )
        context = {
            "executed_receipt": executed, "request": request, "bound": bound,
            "inventory": runtime, "handoff": a._handoff(), "phase17": a.phase17,
        }
        evidence = p19._b1_evidence(context)
        finishing = p19._b1_finishing(context, evidence)
        b1_request, b1_receipt, b1_approval = p19._b1_apply_bundle(
            context, evidence, finishing
        )
        manifest = attach_phase18b1_artifacts(
            manifest,
            {
                "audio_evidence_manifest": evidence, "caption_plan": None,
                "finishing_plan": finishing, "approval_bundle": b1_approval,
                "request": b1_request, "receipt": b1_receipt,
            },
        )
        manifest = attach_phase18b2_artifacts(manifest, p19._b2_live_bundle(context))
        self.assertEqual(manifest["next_action"], "await_approval:final_review")
        manifest = record_approval(manifest, "final_review", approved=True)
        self.assertEqual(manifest["next_action"], "attach_delivery_dry_run_artifacts")
        manifest_path = self._write_manifest(manifest, run_id)
        before = manifest_path.read_bytes()
        base = {**self.common(), "run_id": run_id}

        prepared = self.call("prepare_phase18b_delivery_profile", **base)
        self.assertTrue(prepared["ok"], prepared)
        subject = prepared["result"]["subject_sha256"]
        self.assertEqual(prepared["result"]["profile"]["status"], "pending_approval")
        self.assertEqual(manifest_path.read_bytes(), before)

        denied = self.call(
            "build_phase18b_delivery_live_handoff",
            **{**base, "approved_subject_sha256": "0" * 64},
        )
        self.assertFalse(denied["ok"], denied)
        built = self.call(
            "build_phase18b_delivery_live_handoff",
            **{**base, "approved_subject_sha256": subject},
        )
        self.assertTrue(built["ok"], built)
        directive = built["result"]["directive"]
        self.assertEqual(directive["kind"], "phase18b_delivery")
        self.assertEqual(directive["run_id"], run_id)
        self.assertIn("safe_execute_delivery", [row["action"] for row in directive["steps"]])
        self.assertEqual(manifest_path.read_bytes(), before)

    def _b1_bundle(self, p19, ctx, kind="applied"):
        evidence = p19._b1_evidence(ctx)
        if kind == "applied":
            finishing = p19._b1_finishing(ctx, evidence)
            request, receipt, approval = p19._b1_apply_bundle(ctx, evidence, finishing)
            return {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": approval, "request": request, "receipt": receipt}
        if kind == "dry":
            finishing = p19._b1_finishing(ctx, evidence)
            request, receipt = p19._b1_dry_run_bundle(ctx, evidence, finishing)
            return {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": None, "request": request, "receipt": receipt}
        caption = p19._b1_caption_plan(ctx, evidence)
        request, receipt, approval = p19._b1_generate_bundle(ctx, evidence, caption)
        return {"audio_evidence_manifest": evidence, "caption_plan": caption, "finishing_plan": None, "approval_bundle": approval, "request": request, "receipt": receipt}

    def _assert_no_raw_tokens(self, value):
        stack = [value]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, sub in item.items():
                    self.assertNotIn(key, {"artifact_json", "response_json", "confirm_token"}, f"raw key {key!r} leaked")
                    stack.append(sub)
            elif isinstance(item, list):
                stack.extend(item)

    def test_phase21e_capabilities_upgrade_lists_bundle_commands(self):
        response = self.call("capabilities")
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"]["bridge_version"], BRIDGE_VERSION)
        self.assertFalse(response["result"]["live_resolve"])
        self.assertFalse(response["result"]["cloud"])
        for command in ("preview_phase18b1_bundle", "import_phase18b1_bundle", "preview_phase18b2_bundle", "import_phase18b2_bundle", "preview_delivery_bundle", "import_delivery_bundle"):
            self.assertIn(command, response["result"]["commands"])

    def test_phase21e_all_six_commands_reject_wrong_action_read_only(self):
        self._ready_run("run-p21e-gate-sweep")
        manifest_path = self.run_root / "run-p21e-gate-sweep" / "manifest.json"
        before = manifest_path.read_bytes()
        bundle = self.workspace / "gate-sweep-bundle.json"
        bundle.write_text("{}", encoding="utf-8")
        base = {**self.common(), "run_id": "run-p21e-gate-sweep", "bundle_path": str(bundle)}
        for command in ("preview_phase18b1_bundle", "import_phase18b1_bundle", "preview_phase18b2_bundle", "import_phase18b2_bundle", "preview_delivery_bundle", "import_delivery_bundle"):
            response = self.call(command, **base)
            self.assertFalse(response["ok"], (command, response))
            self.assertEqual(response["error"]["code"], "bridge_error")
            self.assertIn("requires the exact", response["error"]["message"])
        self.assertEqual(manifest_path.read_bytes(), before)

    def test_phase21e_b1_applied_preview_read_only_import_saves_duplicate_rejected(self):
        p19, ctx, path = self._phase18b1_run("run-b1-applied")
        bundle = self._b1_bundle(p19, ctx, "applied")
        bundle_path = self._write_bundle_file(bundle, "b1-applied.json")
        before = path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        base = {**self.common(), "run_id": "run-b1-applied", "bundle_path": str(bundle_path)}
        missing = {key: value for key, value in bundle.items() if key != "receipt"}
        missing_path = self._write_bundle_file(missing, "b1-missing-receipt.json")
        rejected = self.call("preview_phase18b1_bundle", **{**base, "bundle_path": str(missing_path)})
        self.assertFalse(rejected["ok"])
        self.assertIn("must contain exactly", rejected["error"]["message"])
        extra_path = self._write_bundle_file(dict(bundle, forged={"x": 1}), "b1-extra-key.json")
        rejected = self.call("preview_phase18b1_bundle", **{**base, "bundle_path": str(extra_path)})
        self.assertFalse(rejected["ok"])
        self.assertIn("must contain exactly", rejected["error"]["message"])
        self.assertEqual(path.read_bytes(), before)
        previewed = self.call("preview_phase18b1_bundle", **base)
        self.assertTrue(previewed["ok"], previewed)
        self.assertEqual(set(previewed["result"]), {"workbench", "summary"})
        workbench = previewed["result"]["workbench"]
        self.assertEqual(workbench["kind"], "phase18b1_bundle")
        self.assertIs(workbench["import_ready"], True)
        self.assertEqual(workbench["resulting_stage_status"], "verified")
        self.assertEqual(workbench["receipt_status"], "applied_verified")
        self.assertEqual(previewed["result"]["summary"]["run_id"], "run-b1-applied")
        self.assertEqual(previewed["result"]["summary"]["next_action"], "attach_phase18b1_artifacts")
        self.assertEqual(previewed["result"]["summary"]["stages"]["audio_captions"]["status"], "pending")
        self._assert_no_raw_tokens(previewed["result"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before_sha)
        imported = self.call("import_phase18b1_bundle", **base)
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["result"]["next_action"], "await_live_grade_or_visual_qc")
        self.assertEqual(imported["result"]["stages"]["audio_captions"]["status"], "verified")
        self.assertEqual(imported["result"]["stages"]["audio_captions"]["evidence_context"], "test_only")
        self.assertIn("audio_caption_execution_receipt", imported["result"]["stages"]["audio_captions"]["artifact_kinds"])
        self._assert_no_raw_tokens(imported["result"])
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["stages"]["audio_captions"]["status"], "verified")
        for command in ("preview_phase18b1_bundle", "import_phase18b1_bundle"):
            again = self.call(command, **base)
            self.assertFalse(again["ok"], (command, again))
            self.assertIn("attach_phase18b1_artifacts", again["error"]["message"])
        after = path.read_bytes()
        self.assertNotEqual(after, before)
        again = self.call("import_phase18b1_bundle", **base)
        self.assertFalse(again["ok"])
        self.assertEqual(path.read_bytes(), after)

    def test_phase21e_b1_generated_and_dry_preview_ok_but_import_rejected(self):
        p19, ctx, path = self._phase18b1_run("run-b1-pending")
        base = {**self.common(), "run_id": "run-b1-pending"}
        before = path.read_bytes()
        for kind, name, receipt_status in (("generated", "b1-generated.json", "generated_pending_review"), ("dry", "b1-dry.json", "dry_run_verified")):
            bundle = self._b1_bundle(p19, ctx, kind)
            bundle_path = self._write_bundle_file(bundle, name)
            previewed = self.call("preview_phase18b1_bundle", **{**base, "bundle_path": str(bundle_path)})
            self.assertTrue(previewed["ok"], (kind, previewed))
            workbench = previewed["result"]["workbench"]
            self.assertEqual(workbench["kind"], "phase18b1_bundle")
            self.assertIs(workbench["import_ready"], False)
            self.assertEqual(workbench["resulting_stage_status"], "pending")
            self.assertEqual(workbench["receipt_status"], receipt_status)
            self.assertEqual(previewed["result"]["summary"]["next_action"], "attach_phase18b1_artifacts")
            imported = self.call("import_phase18b1_bundle", **{**base, "bundle_path": str(bundle_path)})
            self.assertFalse(imported["ok"], (kind, imported))
            self.assertIn("import_ready", imported["error"]["message"])
            self.assertEqual(path.read_bytes(), before)

    def test_phase21e_b2_local_pending_preview_read_only_import_rejected(self):
        from tests.test_phase21e_b2_bridge import Phase21EB2BridgeTests
        b2 = Phase21EB2BridgeTests()
        b2.setUp()
        self.addCleanup(b2.tearDown)
        evidence = b2.p19._b1_evidence(b2.ctx)
        finishing = b2.p19._b1_finishing(b2.ctx, evidence)
        request, receipt, approval = b2.p19._b1_apply_bundle(b2.ctx, evidence, finishing)
        b1_bundle = {"audio_evidence_manifest": evidence, "caption_plan": None, "finishing_plan": finishing, "approval_bundle": approval, "request": request, "receipt": receipt}
        from scripts import production_run as production_run_module
        manifest = production_run_module.attach_phase18b1_artifacts(b2.manifest, b1_bundle)
        self.assertEqual(manifest["next_action"], "await_live_grade_or_visual_qc")
        self.assertEqual(manifest["stages"]["style_hdr_qc"]["artifacts"], [])
        path = self._write_manifest(manifest, manifest["run_id"])
        bundle_path = self._write_bundle_file(b2.bundle, "b2-pending.json")
        before = path.read_bytes()
        base = {**self.common(), "run_id": manifest["run_id"], "bundle_path": str(bundle_path)}
        missing = {key: value for key, value in b2.bundle.items() if key != "grade_receipt"}
        rejected = self.call("preview_phase18b2_bundle", **{**base, "bundle_path": str(self._write_bundle_file(missing, "b2-missing-receipt.json"))})
        self.assertFalse(rejected["ok"])
        self.assertIn("must contain exactly", rejected["error"]["message"])
        extra = dict(b2.bundle, forged={"x": 1})
        rejected = self.call("preview_phase18b2_bundle", **{**base, "bundle_path": str(self._write_bundle_file(extra, "b2-extra-key.json"))})
        self.assertFalse(rejected["ok"])
        self.assertIn("must contain exactly", rejected["error"]["message"])
        self.assertEqual(path.read_bytes(), before)
        previewed = self.call("preview_phase18b2_bundle", **base)
        self.assertTrue(previewed["ok"], previewed)
        workbench = previewed["result"]["workbench"]
        self.assertEqual(workbench["kind"], "phase18b2_workbench.v1")
        self.assertIs(workbench["import_ready"], False)
        self.assertEqual(workbench["resulting_stage_status"], "pending")
        self.assertEqual(workbench["grade_receipt"]["status"], "dry_run_verified")
        self.assertEqual(workbench["qc"]["status"], "pending_visual_review")
        self.assertEqual(previewed["result"]["summary"]["next_action"], "await_live_grade_or_visual_qc")
        self.assertEqual(previewed["result"]["summary"]["stages"]["style_hdr_qc"]["status"], "pending")
        self._assert_no_raw_tokens(previewed["result"])
        self.assertEqual(path.read_bytes(), before)
        imported = self.call("import_phase18b2_bundle", **base)
        self.assertFalse(imported["ok"], imported)
        self.assertIn("import_ready", imported["error"]["message"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.read_bytes().hex(), before.hex())

    def test_phase21e_delivery_wrong_action_rejected_with_real_bundle(self):
        from tests.test_phase21e_delivery_bridge import Phase21EDeliveryBridgeTests
        d = Phase21EDeliveryBridgeTests()
        d.setUp()
        self.addCleanup(d.doCleanups)
        self.addCleanup(d.tearDown)
        manifest, context, artifacts = d._ready(run_id="run-delivery-wrong")
        self.assertNotEqual(manifest["next_action"], "attach_delivery_dry_run_artifacts")
        path = self._write_manifest(manifest, manifest["run_id"])
        bundle = d._bundle(context, artifacts)
        bundle_path = self._write_bundle_file(bundle, "delivery-wrong.json")
        before = path.read_bytes()
        base = {**self.common(), "run_id": manifest["run_id"], "bundle_path": str(bundle_path)}
        for command in ("preview_delivery_bundle", "import_delivery_bundle"):
            response = self.call(command, **base)
            self.assertFalse(response["ok"], (command, response))
            self.assertEqual(response["error"]["code"], "bridge_error")
            self.assertIn("attach_delivery_dry_run_artifacts", response["error"]["message"])
        self.assertEqual(path.read_bytes(), before)

    def test_phase21e_delivery_dispatch_positive_mocked_helper_and_load_not_live_truth(self):
        """Dispatch-level unit coverage for the legal delivery gate.

        The legal gate (``attach_delivery_dry_run_artifacts`` with an empty
        ``delivery`` stage) is now reachable through the local builders after
        final_review approval (covered by the real end-to-end test
        ``test_phase21e_delivery_import_positive_real_manifest_and_repeat_attach_rejected``).
        This test keeps the mocked pure dispatch coverage for bridge wiring,
        exact gating, and save-after-import_ready ordering in isolation: it is
        explicitly NOT live truth, since the bundle and manifest load are
        mocked and nothing is written to disk (save and resume are mocked).
        """
        from scripts import macos_app_bridge as bridge_module
        manifest = {
            "run_id": "run-delivery-dispatch", "mode": "create", "production_profile": "story_montage",
            "execution_context": "test_only", "current_stage": "delivery",
            "next_action": "attach_delivery_dry_run_artifacts", "gaps": [],
            "stages": {"delivery": {"status": "pending", "evidence_context": "none", "artifacts": [], "gaps": []}},
            "approval_history": [], "checkpoint_history": [],
        }
        resumed = dict(manifest, next_action="await_delivery_readback")
        updated = {"production_run_manifest_sha256": "u" * 64, "stages": {"delivery": {"status": "dry_run", "evidence_context": "dry_run", "artifacts": []}}}
        workbench = {"kind": "phase18b2_delivery_bundle", "import_ready": True, "bundle_sha256": "b" * 64}
        bundle_path = self.workspace / "delivery-dispatch-bundle.json"
        bundle_path.write_text("{}", encoding="utf-8")
        base = {**self.common(), "run_id": "run-delivery-dispatch", "bundle_path": str(bundle_path)}
        with mock.patch.object(bridge_module, "_load", return_value=(self.workspace, Path("unused"), manifest)) as load_mock, \
                mock.patch.object(bridge_module, "validate_and_project_delivery", return_value=(updated, workbench)) as helper_mock, \
                mock.patch.object(bridge_module, "save_production_run", return_value=updated) as save_mock, \
                mock.patch.object(bridge_module, "resume_production_run", return_value=resumed) as resume_mock:
            previewed = json.loads(bridge_module.handle_line(json.dumps({"command": "preview_delivery_bundle", "params": base}) + "\n"))
            imported = json.loads(bridge_module.handle_line(json.dumps({"command": "import_delivery_bundle", "params": base}) + "\n"))
        self.assertTrue(previewed["ok"], previewed)
        self.assertEqual(previewed["result"]["workbench"], workbench)
        self.assertEqual(previewed["result"]["summary"]["run_id"], "run-delivery-dispatch")
        self.assertEqual(previewed["result"]["summary"]["next_action"], "attach_delivery_dry_run_artifacts")
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["result"]["run_id"], "run-delivery-dispatch")
        self.assertEqual(imported["result"]["next_action"], "await_delivery_readback")
        self.assertEqual(helper_mock.call_count, 2)
        self.assertEqual(load_mock.call_count, 2)
        save_mock.assert_called_once()
        self.assertEqual(save_mock.call_args.args[1], updated)
        resume_mock.assert_called_once()
        self.assertFalse((self.run_root / "run-delivery-dispatch").exists())

    def test_phase21e_import_refuses_not_ready_workbench_before_save_via_mocked_helper(self):
        from scripts import macos_app_bridge as bridge_module
        manifest = {
            "run_id": "run-delivery-not-ready", "mode": "create", "production_profile": "story_montage",
            "execution_context": "test_only", "current_stage": "delivery",
            "next_action": "attach_delivery_dry_run_artifacts", "gaps": [],
            "stages": {"delivery": {"status": "pending", "evidence_context": "none", "artifacts": [], "gaps": []}},
            "approval_history": [], "checkpoint_history": [],
        }
        updated = {"production_run_manifest_sha256": "u" * 64, "stages": {"delivery": {"status": "pending", "evidence_context": "pending_review", "artifacts": []}}}
        workbench = {"kind": "phase18b2_delivery_bundle", "import_ready": False, "bundle_sha256": "b" * 64}
        bundle_path = self.workspace / "delivery-not-ready-bundle.json"
        bundle_path.write_text("{}", encoding="utf-8")
        base = {**self.common(), "run_id": "run-delivery-not-ready", "bundle_path": str(bundle_path)}
        with mock.patch.object(bridge_module, "_load", return_value=(self.workspace, Path("unused"), manifest)), \
                mock.patch.object(bridge_module, "validate_and_project_delivery", return_value=(updated, workbench)), \
                mock.patch.object(bridge_module, "save_production_run") as save_mock:
            response = json.loads(bridge_module.handle_line(json.dumps({"command": "import_delivery_bundle", "params": base}) + "\n"))
        self.assertFalse(response["ok"], response)
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("import_ready", response["error"]["message"])
        save_mock.assert_not_called()
        self.assertFalse((self.run_root / "run-delivery-not-ready").exists())

    def test_phase21e_delivery_missing_unknown_keys_rejected_by_real_helper_via_mocked_load(self):
        """Real helper + real bundle; only the manifest load is mocked.

        The manifest is a synthetic dispatch stand-in (never written to disk)
        that mirrors the empty pending delivery stage now reachable after
        final_review approval.  The bundle is a genuine locally-built delivery
        contract and the helper is the real validator, which rejects the
        missing/unknown key before any manifest-bundle consistency check.
        """
        from scripts import macos_app_bridge as bridge_module
        from tests.test_phase21e_delivery_bridge import Phase21EDeliveryBridgeTests
        d = Phase21EDeliveryBridgeTests()
        d.setUp()
        self.addCleanup(d.doCleanups)
        self.addCleanup(d.tearDown)
        manifest, context, artifacts = d._ready(run_id="run-delivery-keys")
        bundle = d._bundle(context, artifacts)
        self.assertNotEqual(manifest["next_action"], "attach_delivery_dry_run_artifacts")
        gate_manifest = {
            "run_id": manifest["run_id"], "mode": manifest["mode"], "production_profile": manifest["production_profile"],
            "execution_context": manifest["execution_context"], "current_stage": "delivery",
            "next_action": "attach_delivery_dry_run_artifacts", "gaps": [],
            "stages": {"delivery": {"status": "pending", "evidence_context": "none", "artifacts": [], "gaps": []}},
            "approval_history": [], "checkpoint_history": [],
        }
        missing_path = self._write_bundle_file({key: value for key, value in bundle.items() if key != "receipt"}, "delivery-missing-receipt.json")
        extra_path = self._write_bundle_file(dict(bundle, forged={"x": 1}), "delivery-extra-key.json")
        base = {**self.common(), "run_id": manifest["run_id"]}
        for path, label in ((missing_path, "missing receipt"), (extra_path, "extra forged key")):
            with mock.patch.object(bridge_module, "_load", return_value=(self.workspace, Path("unused"), gate_manifest)), \
                    mock.patch.object(bridge_module, "save_production_run") as save_mock:
                response = json.loads(bridge_module.handle_line(json.dumps({"command": "import_delivery_bundle", "params": {**base, "bundle_path": str(path)}}) + "\n"))
            self.assertFalse(response["ok"], (label, response))
            self.assertEqual(response["error"]["code"], "bridge_error")
            self.assertIn("delivery bundle must contain exactly", response["error"]["message"])
            save_mock.assert_not_called()
        self.assertFalse((self.run_root / manifest["run_id"]).exists())

    def test_phase21e_delivery_import_positive_real_manifest_and_repeat_attach_rejected(self):
        """Real full-pipeline manifest: delivery workbench commands are reachable.

        After final_review approval the empty delivery stage projects exactly
        ``attach_delivery_dry_run_artifacts``, so preview/import of a real
        dry-run bundle succeed through the bridge and land on
        ``await_delivery_readback``.  A repeated preview/import is then
        rejected because the one-shot Phase 21E gate forbids overwriting
        attached artifacts, and the manifest bytes stay unchanged.
        """
        from tests.test_phase21e_delivery_bridge import Phase21EDeliveryBridgeTests
        d = Phase21EDeliveryBridgeTests()
        d.setUp()
        self.addCleanup(d.doCleanups)
        self.addCleanup(d.tearDown)
        manifest, context, b2 = d._at_delivery_boundary(run_id="run-delivery-real-import")
        path = self._write_manifest(manifest, manifest["run_id"])
        bundle = d._bundle(context, {"style": b2["style_card"], "grade": b2["grade_plan"], "grade_request": b2["grade_request"], "grade_receipt": b2["grade_receipt"], "qc": b2["qc"]})
        bundle_path = self._write_bundle_file(bundle, "delivery-real-import.json")
        base = {**self.common(), "run_id": manifest["run_id"], "bundle_path": str(bundle_path)}
        before = path.read_bytes()

        previewed = self.call("preview_delivery_bundle", **base)
        self.assertTrue(previewed["ok"], previewed)
        workbench = previewed["result"]["workbench"]
        self.assertEqual(workbench["kind"], "phase18b2_delivery_bundle")
        self.assertIs(workbench["import_ready"], True)
        self.assertEqual(workbench["resulting_stage_status"], "dry_run")
        self.assertEqual(previewed["result"]["summary"]["next_action"], "attach_delivery_dry_run_artifacts")
        self.assertEqual(previewed["result"]["summary"]["stages"]["delivery"]["status"], "pending")
        self.assertEqual(previewed["result"]["summary"]["stages"]["delivery"]["artifact_kinds"], [])
        self._assert_no_raw_tokens(previewed["result"])
        self.assertEqual(path.read_bytes(), before)

        imported = self.call("import_delivery_bundle", **base)
        self.assertTrue(imported["ok"], imported)
        self.assertEqual(imported["result"]["next_action"], "await_delivery_readback")
        self.assertEqual(imported["result"]["stages"]["delivery"]["status"], "dry_run")
        after_import = path.read_bytes()
        self.assertNotEqual(after_import, before)

        for command in ("preview_delivery_bundle", "import_delivery_bundle"):
            repeated = self.call(command, **base)
            self.assertFalse(repeated["ok"], (command, repeated))
            self.assertEqual(repeated["error"]["code"], "bridge_error")
            self.assertIn("attach_delivery_dry_run_artifacts", repeated["error"]["message"])
            self.assertEqual(path.read_bytes(), after_import)

    def test_phase21e_gate_rejects_stage_with_attached_artifacts_via_mocked_load(self):
        from scripts import macos_app_bridge as bridge_module
        manifest = {
            "run_id": "run-delivery-occupied", "mode": "create", "production_profile": "story_montage",
            "execution_context": "test_only", "current_stage": "delivery",
            "next_action": "attach_delivery_dry_run_artifacts", "gaps": [],
            "stages": {"delivery": {"status": "dry_run", "evidence_context": "dry_run", "artifacts": [{"artifact_kind": "delivery_profile", "state": "attached"}], "gaps": []}},
            "approval_history": [], "checkpoint_history": [],
        }
        bundle_path = self.workspace / "delivery-occupied-bundle.json"
        bundle_path.write_text("{}", encoding="utf-8")
        base = {**self.common(), "run_id": "run-delivery-occupied", "bundle_path": str(bundle_path)}
        for command in ("preview_delivery_bundle", "import_delivery_bundle"):
            with mock.patch.object(bridge_module, "_load", return_value=(self.workspace, Path("unused"), manifest)), \
                    mock.patch.object(bridge_module, "save_production_run") as save_mock:
                response = json.loads(bridge_module.handle_line(json.dumps({"command": command, "params": base}) + "\n"))
            self.assertFalse(response["ok"], (command, response))
            self.assertEqual(response["error"]["code"], "bridge_error")
            self.assertIn("no attached artifacts", response["error"]["message"])
            save_mock.assert_not_called()
        self.assertFalse((self.run_root / "run-delivery-occupied").exists())

    def test_phase21e_unsafe_bundle_paths_are_rejected(self):
        p19, ctx, path = self._phase18b1_run("run-b1-unsafe")
        bundle = self._b1_bundle(p19, ctx, "applied")
        good = self._write_bundle_file(bundle, "b1-safe.json")
        base = {**self.common(), "run_id": "run-b1-unsafe"}
        before = path.read_bytes()
        symlink = self.workspace / "b1-link.json"
        symlink.symlink_to(good)
        outside = self.workspace.parent / "outside-b1-bundle.json"
        outside.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        directory = self.workspace / "b1-bundle-dir"
        directory.mkdir()
        hardlink = self.workspace / "b1-hardlink.json"
        os.link(good, hardlink)
        not_json = self.workspace / "b1-not-json.json"
        not_json.write_text("not json", encoding="utf-8")
        non_object = self.workspace / "b1-non-object.json"
        non_object.write_text("[1, 2, 3]", encoding="utf-8")
        for command in ("preview_phase18b1_bundle", "import_phase18b1_bundle"):
            for bad_path in (symlink, outside, directory, hardlink, not_json, non_object):
                response = self.call(command, **{**base, "bundle_path": str(bad_path)})
                self.assertFalse(response["ok"], (command, bad_path, response))
                self.assertEqual(response["error"]["code"], "bridge_error")
            self.assertEqual(path.read_bytes(), before)
        os.unlink(hardlink)
        previewed = self.call("preview_phase18b1_bundle", **{**base, "bundle_path": str(good)})
        self.assertTrue(previewed["ok"], previewed)
        imported = self.call("import_phase18b1_bundle", **{**base, "bundle_path": str(good)})
        self.assertTrue(imported["ok"], imported)

    def test_phase21e_tamper_after_preview_import_fails_bytes_unchanged(self):
        p19, ctx, path = self._phase18b1_run("run-b1-tamper")
        bundle = self._b1_bundle(p19, ctx, "applied")
        bundle_path = self._write_bundle_file(bundle, "b1-tamper.json")
        base = {**self.common(), "run_id": "run-b1-tamper", "bundle_path": str(bundle_path)}
        before = path.read_bytes()
        before_sha = hashlib.sha256(before).hexdigest()
        previewed = self.call("preview_phase18b1_bundle", **base)
        self.assertTrue(previewed["ok"], previewed)
        self.assertIs(previewed["result"]["workbench"]["import_ready"], True)
        self.assertEqual(path.read_bytes(), before)
        tampered = copy.deepcopy(bundle)
        tampered["audio_evidence_manifest"]["cues"][0]["text"] = "Tampered text"
        bundle_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        imported = self.call("import_phase18b1_bundle", **base)
        self.assertFalse(imported["ok"], imported)
        self.assertEqual(imported["error"]["code"], "bridge_error")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before_sha)
        bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        restored = self.call("import_phase18b1_bundle", **base)
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(restored["result"]["stages"]["audio_captions"]["status"], "verified")

class Phase21FDiscoverBridgeTests(unittest.TestCase):
    def setUp(self):
        self.inventory_temp, self.db, self.inventory = inventory_in_temp()
        self.workspace = Path(self.inventory_temp.name)
        self.inventory_path = self.workspace / "inventory.json"
        write_material_inventory(self.inventory, self.inventory_path)
        self.run_root = self.workspace / "runs"

    def tearDown(self):
        self.inventory_temp.cleanup()

    def call(self, command: str, **params) -> dict:
        request = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        completed = subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=request,
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=20,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("Traceback", completed.stdout)
        self.assertNotIn("Traceback", completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, completed.stdout)
        return json.loads(lines[0])

    def common(self):
        return {"workspace_root": str(self.workspace), "run_root": str(self.run_root)}

    def _listed(self, **overrides):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", **overrides}
        response = self.call("list_discover_directions", **params)
        self.assertTrue(response["ok"], response)
        return response["result"]

    def test_phase21f_capabilities_list_discover_commands(self):
        response = self.call("capabilities")
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["bridge_version"], BRIDGE_VERSION)
        self.assertIn("list_discover_directions", response["result"]["commands"])
        self.assertIn("create_discover_run", response["result"]["commands"])
        self.assertFalse(response["result"]["live_resolve"])
        self.assertFalse(response["result"]["cloud"])

    def test_list_discover_directions_inventory_json_is_read_only(self):
        before = hashlib.sha256(self.inventory_path.read_bytes()).hexdigest()
        listed = self._listed(limit=5)
        self.assertEqual(listed["material_inventory_sha256"], self.inventory["material_inventory_sha256"])
        self.assertEqual(listed["inventory_source"], "inventory_json")
        self.assertTrue(listed["directions"])
        for direction in listed["directions"]:
            self.assertEqual(direction["material_inventory_sha256"], self.inventory["material_inventory_sha256"])
            self.assertEqual(direction["production_profile"], "story_montage")
            self.assertTrue(direction["requirements"])
            self.assertEqual(direction["blocking_gaps"], [])
        self.assertEqual(hashlib.sha256(self.inventory_path.read_bytes()).hexdigest(), before)
        defaulted = self._listed()
        self.assertEqual(defaulted["directions"], listed["directions"])

    def test_list_discover_directions_synthetic_database_is_read_only(self):
        before = sha256_file(self.db)
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(self.db), "profile": "story_montage"})
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["result"]["inventory_source"], "database_readonly_generated_inventory")
        self.assertEqual(listed["result"]["material_inventory_sha256"], self.inventory["material_inventory_sha256"])
        self.assertEqual(before, sha256_file(self.db))
        self.assertTrue(any((self.run_root / ".generated-inventory").glob("*.json")))

    def test_list_discover_directions_real_database_is_read_only(self):
        real = self._real_database()
        before = sha256_file(real)
        self.assertEqual(before, REAL_SHA)
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(real), "profile": "story_montage"})
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["result"]["inventory_source"], "database_readonly_generated_inventory")
        self.assertEqual(before, sha256_file(real))

    def _real_database(self):
        if not REAL_DB.is_file():
            self.skipTest("private native-video v9-r2 integration database is not present")
        real = self.workspace / "real-index.sqlite"
        real.write_bytes(REAL_DB.read_bytes())
        self.assertEqual(sha256_file(real), REAL_SHA)
        return real

    def _manifest_artifacts(self, run_id):
        manifest = json.loads((self.run_root / run_id / "manifest.json").read_text(encoding="utf-8"))

        def artifact(kind, stage):
            return json.loads(next(row for row in manifest["stages"][stage]["artifacts"] if row["artifact_kind"] == kind)["artifact_json"])

        return manifest, artifact("editing_blueprint", "blueprint"), artifact("coverage_report", "coverage"), artifact("candidate_set", "candidate_set")

    def _assert_automatic_candidates_cover_required_stable_facts(self, blueprint, candidate_set):
        candidates_by_slot = {row["slot_id"]: row["candidates"] for row in candidate_set["slots"]}
        self.assertEqual(set(candidates_by_slot), {slot["id"] for slot in blueprint["slots"]})
        for slot in blueprint["slots"]:
            if not slot.get("required"):
                continue
            required = [requirement for requirement in slot["semantic_requirements"] if requirement.get("required")]
            self.assertTrue(required, f"required slot {slot['id']} declares no required semantic requirements")
            for requirement in required:
                self.assertEqual(requirement["match"], "exact", requirement)
                self.assertEqual(requirement["eligibility_layer"], "stable_only", requirement)
            candidates = candidates_by_slot[slot["id"]]
            automatic = [candidate for candidate in candidates if candidate["automatic_eligible"] is True]
            self.assertTrue(automatic, f"required slot {slot['id']} has no automatic_eligible candidate")
            for candidate in automatic:
                identity = f"{candidate['clip_id']}:{candidate['attempt_id']}:{candidate['segment_index']}"
                for requirement in required:
                    matches = [row for row in candidate["stable_match_basis"] if row["requirement_id"] == requirement["id"]]
                    self.assertTrue(matches, f"automatic candidate {identity} lacks required stable fact {requirement['id']}")
                    self.assertTrue(
                        any(row["field"] == requirement["field"] and row["value"] in requirement["accepted_values"] for row in matches),
                        f"automatic candidate {identity} required stable fact {requirement['id']} is not an exact accepted value",
                    )

    def _assert_top_automatic_picks_unique_across_slots(self, blueprint, candidate_set):
        candidates_by_slot = {row["slot_id"]: row["candidates"] for row in candidate_set["slots"]}
        range_picks = []
        for slot in blueprint["slots"]:
            if not slot.get("required"):
                continue
            candidates = sorted(candidates_by_slot[slot["id"]], key=lambda candidate: candidate["rank"])
            automatic = [candidate for candidate in candidates if candidate["automatic_eligible"] is True]
            self.assertTrue(automatic, f"required slot {slot['id']} has no automatic_eligible candidate")
            pick = automatic[0]
            range_picks.append((pick["clip_id"], pick["attempt_id"], pick["segment_index"], pick["source_start_seconds"], pick["source_end_seconds"]))
        self.assertEqual(
            len(range_picks), len(set(range_picks)),
            "rank-1 automatic_eligible source range must be unique across required slots",
        )
        for index, left in enumerate(range_picks):
            for right in range_picks[index + 1:]:
                if left[:3] != right[:3]:
                    continue
                self.assertTrue(
                    left[4] <= right[3] or right[4] <= left[3],
                    "rank-1 automatic_eligible windows from the same source segment must not overlap",
                )

    def test_create_discover_run_real_database_every_direction_yields_candidates_with_full_required_stable_facts(self):
        real = self._real_database()
        before = sha256_file(real)
        caps = self.call("capabilities")
        self.assertFalse(caps["result"]["live_resolve"])
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(real), "profile": "story_montage", "limit": 10})
        self.assertTrue(listed["ok"], listed)
        directions = listed["result"]["directions"]
        self.assertGreaterEqual(len(directions), 2)
        for direction in directions:
            self.assertEqual(direction["blocking_gaps"], [], direction["direction_id"])
            self.assertTrue(direction["requirements"], direction["direction_id"])
        for index, direction in enumerate(directions):
            run_id = f"run-real-{index}"
            created = self.call("create_discover_run", **{**self.common(), "database_path": str(real), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["result"]["material_inventory_sha256"], "target_duration_seconds": 30, "run_id": run_id})
            self.assertTrue(created["ok"], created)
            self.assertEqual(created["result"]["next_action"], "await_approval:intake")
            _, blueprint, coverage, candidate_set = self._manifest_artifacts(run_id)
            self.assertEqual(coverage["aggregate_status"], "supported", f"{direction['direction_id']} coverage is {coverage['aggregate_status']} for a direction listed as compilable")
            self._assert_automatic_candidates_cover_required_stable_facts(blueprint, candidate_set)
            self._assert_top_automatic_picks_unique_across_slots(blueprint, candidate_set)
        self.assertEqual(before, sha256_file(real))

    def test_create_discover_run_real_database_total_duration_is_distributed_across_slots(self):
        real = self._real_database()
        before = sha256_file(real)
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(real), "profile": "story_montage", "limit": 10})
        self.assertTrue(listed["ok"], listed)
        direction = listed["result"]["directions"][0]
        total = 30.0
        created = self.call("create_discover_run", **{**self.common(), "database_path": str(real), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["result"]["material_inventory_sha256"], "target_duration_seconds": total, "run_id": "run-30s"})
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        _, blueprint, coverage, candidate_set = self._manifest_artifacts("run-30s")
        slots = blueprint["slots"]
        self.assertGreater(len(slots), 1, "a 30s discover must distribute the total across multiple per-shot slots")
        self.assertAlmostEqual(sum(slot["target_duration_seconds"] for slot in slots), total, places=6)
        for slot in slots:
            self.assertTrue(0.0 < slot["target_duration_seconds"] < total, slot)
        self.assertFalse(len(slots) == 1 and slots[0]["target_duration_seconds"] == 3.0, "30s discover must not collapse to a single 3s slot")
        self.assertEqual(coverage["aggregate_status"], "supported")
        self._assert_automatic_candidates_cover_required_stable_facts(blueprint, candidate_set)
        self._assert_top_automatic_picks_unique_across_slots(blueprint, candidate_set)
        self.assertEqual(before, sha256_file(real))

    def test_create_discover_run_real_database_25s_total_tiles_by_cropping_not_subset_sum(self):
        real = self._real_database()
        before = sha256_file(real)
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(real), "profile": "story_montage", "limit": 10})
        self.assertTrue(listed["ok"], listed)
        direction = listed["result"]["directions"][0]
        inventory = build_material_inventory(real, expected_sha256=REAL_SHA)
        support_durations = []
        for clip in inventory["clips"]:
            if clip["editing_status"] != "index_ready":
                continue
            for segment in clip["segments"]:
                if segment.get("quality", {}).get("usable") is not True:
                    continue
                if not all(
                    any(fact.get("field") == requirement["field"] and fact.get("usable_for_auto_edit") is True and fact.get("value") in requirement["accepted_values"] for fact in segment["stable_facts"])
                    for requirement in direction["requirements"]
                ):
                    continue
                support_durations.append(round(float(segment["end_seconds"]) - float(segment["start_seconds"]), 6))
        created = self.call("create_discover_run", **{**self.common(), "database_path": str(real), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["result"]["material_inventory_sha256"], "target_duration_seconds": 25, "run_id": "run-25s"})
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        _, blueprint, coverage, candidate_set = self._manifest_artifacts("run-25s")
        slots = blueprint["slots"]
        self.assertGreater(len(slots), 1, "a 25s discover must split into multiple per-shot slots")
        self.assertAlmostEqual(sum(slot["target_duration_seconds"] for slot in slots), 25.0, places=6)
        self.assertTrue(support_durations)
        self.assertTrue(
            any(slot["target_duration_seconds"] not in support_durations for slot in slots),
            "25s tile must be able to crop longer segments; requiring exact subset sums of full segment durations is forbidden",
        )
        self.assertEqual(coverage["aggregate_status"], "supported")
        self._assert_automatic_candidates_cover_required_stable_facts(blueprint, candidate_set)
        self._assert_top_automatic_picks_unique_across_slots(blueprint, candidate_set)
        self.assertEqual(before, sha256_file(real))

    def test_create_discover_run_real_database_exceeding_support_capacity_fails_clean(self):
        real = self._real_database()
        before = sha256_file(real)
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(real), "profile": "story_montage", "limit": 10})
        self.assertTrue(listed["ok"], listed)
        direction = listed["result"]["directions"][0]
        inventory = build_material_inventory(real, expected_sha256=REAL_SHA)
        capacity = 0.0
        for clip in inventory["clips"]:
            if clip["editing_status"] != "index_ready":
                continue
            for segment in clip["segments"]:
                if segment.get("quality", {}).get("usable") is not True:
                    continue
                if not all(
                    any(fact.get("field") == requirement["field"] and fact.get("usable_for_auto_edit") is True and fact.get("value") in requirement["accepted_values"] for fact in segment["stable_facts"])
                    for requirement in direction["requirements"]
                ):
                    continue
                capacity += float(segment["end_seconds"]) - float(segment["start_seconds"])
        run_id = "run-over-capacity"
        created = self.call("create_discover_run", **{**self.common(), "database_path": str(real), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["result"]["material_inventory_sha256"], "target_duration_seconds": capacity + 5.0, "run_id": run_id})
        self.assertFalse(created["ok"], created)
        self.assertEqual(created["error"]["code"], "bridge_error")
        self.assertFalse((self.run_root / run_id).exists(), "failed discover run must leave no run directory behind")
        self.assertFalse((self.run_root / run_id / "manifest.json").exists())
        self.assertEqual(before, sha256_file(real))

    def test_create_discover_run_success_stops_at_await_approval_intake(self):
        listed = self._listed()
        direction = listed["directions"][0]
        created = self.call("create_discover_run", **{**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["material_inventory_sha256"], "target_duration_seconds": 6, "run_id": "run-discover"})
        self.assertTrue(created["ok"], created)
        result = created["result"]
        self.assertEqual(result["run_id"], "run-discover")
        self.assertEqual(result["mode"], "discover")
        self.assertEqual(result["production_profile"], "story_montage")
        self.assertEqual(result["execution_context"], "production")
        self.assertEqual(result["current_stage"], "candidate_review")
        self.assertEqual(result["next_action"], "await_approval:intake")
        self.assertEqual(result["inventory_source"], "inventory_json")
        manifest = json.loads((self.run_root / "run-discover" / "manifest.json").read_text(encoding="utf-8"))
        entry = json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])
        self.assertEqual(set(entry), {"direction", "structure", "slots"})
        self.assertEqual(entry["direction"]["direction_id"], direction["direction_id"])
        self.assertEqual(entry["direction"]["requirements"], direction["requirements"])
        self.assertEqual(entry["direction"]["material_inventory_sha256"], self.inventory["material_inventory_sha256"])
        self.assertEqual(entry["structure"], {"beats": [{"id": "b1", "order": 0, "role": "material_hook", "duration_seconds": 6.0}], "ending": {"kind": "button"}})
        self.assertEqual(len(entry["slots"]), 1)
        slot = entry["slots"][0]
        self.assertEqual(slot["id"], "s1")
        self.assertEqual(slot["beat_id"], "b1")
        self.assertIs(slot["required"], True)
        self.assertEqual(slot["target_duration_seconds"], 6.0)
        self.assertEqual(slot["visual_query"], direction["title"])
        self.assertEqual(slot["semantic_requirements"], direction["requirements"])
        self.assertEqual(slot["editorial_role"], "material-supported candidate; strict frame review required")
        blueprint = json.loads(next(row for row in manifest["stages"]["blueprint"]["artifacts"] if row["artifact_kind"] == "editing_blueprint")["artifact_json"])
        self.assertEqual(blueprint["mode"], "discover")
        self.assertEqual(blueprint["blueprint_id"], f"blueprint-{direction['direction_id']}")
        listed_runs = self.call("list_runs", **self.common())
        self.assertIn("run-discover", [row["run_id"] for row in listed_runs["result"]["runs"]])

    def test_create_discover_run_synthetic_database_success_is_read_only(self):
        listed = self.call("list_discover_directions", **{**self.common(), "database_path": str(self.db), "profile": "story_montage"})
        self.assertTrue(listed["ok"], listed)
        direction = listed["result"]["directions"][0]
        before = sha256_file(self.db)
        created = self.call("create_discover_run", **{**self.common(), "database_path": str(self.db), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["result"]["material_inventory_sha256"], "target_duration_seconds": 4, "run_id": "run-discover-db"})
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        self.assertEqual(created["result"]["inventory_source"], "database_readonly_generated_inventory")
        self.assertEqual(before, sha256_file(self.db))

    def test_create_discover_run_auto_run_id_and_unknown_direction_rejected(self):
        listed = self._listed()
        auto = self.call("create_discover_run", **{**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", "direction_id": listed["directions"][0]["direction_id"], "material_inventory_sha256": listed["material_inventory_sha256"], "target_duration_seconds": 3})
        self.assertTrue(auto["ok"], auto)
        self.assertTrue(auto["result"]["run_id"].startswith("run-"))
        unknown = self.call("create_discover_run", **{**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", "direction_id": "discover-story_montage-99", "material_inventory_sha256": listed["material_inventory_sha256"], "target_duration_seconds": 3, "run_id": "run-unknown"})
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"]["code"], "bridge_error")
        self.assertIn("does not exist", unknown["error"]["message"])
        self.assertFalse((self.run_root / "run-unknown").exists())

    def test_create_discover_run_rejects_stale_sha_and_ignores_client_direction_content(self):
        listed = self._listed()
        direction = listed["directions"][0]
        stale = self.call("create_discover_run", **{**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": "0" * 64, "target_duration_seconds": 3, "run_id": "run-stale"})
        self.assertFalse(stale["ok"])
        self.assertIn("expired", stale["error"]["message"])
        forged = copy.deepcopy(direction)
        forged["requirements"] = [{"id": "forged-r1", "field": "subject.category", "accepted_values": ["forged"], "required": True, "match": "exact", "eligibility_layer": "stable_only"}]
        injected = self.call("create_discover_run", **{**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", "direction_id": direction["direction_id"], "material_inventory_sha256": listed["material_inventory_sha256"], "target_duration_seconds": 3, "run_id": "run-forge", "direction": forged})
        self.assertTrue(injected["ok"], injected)
        manifest = json.loads((self.run_root / "run-forge" / "manifest.json").read_text(encoding="utf-8"))
        entry = json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])
        self.assertEqual(entry["direction"]["requirements"], direction["requirements"])
        self.assertNotEqual(entry["direction"]["requirements"], forged["requirements"])

    def test_create_discover_run_rejects_gap_direction(self):
        gap = copy.deepcopy(self.inventory)
        for clip in gap["clips"]:
            for segment in clip["segments"]:
                for fact in segment["stable_facts"]:
                    fact["usable_for_auto_edit"] = False
        gap["material_inventory_sha256"] = canonical_sha256({key: value for key, value in gap.items() if key != "material_inventory_sha256"})
        validate_material_inventory(gap)
        gap_path = self.workspace / "gap.json"
        write_material_inventory(gap, gap_path)
        listed = self.call("list_discover_directions", **{**self.common(), "inventory_path": str(gap_path), "profile": "story_montage"})
        self.assertTrue(listed["ok"], listed)
        self.assertEqual([d["direction_id"] for d in listed["result"]["directions"]], ["discover-story_montage-gap"])
        base = {**self.common(), "inventory_path": str(gap_path), "profile": "story_montage", "material_inventory_sha256": gap["material_inventory_sha256"], "target_duration_seconds": 3}
        explicit = self.call("create_discover_run", **{**base, "direction_id": "discover-story_montage-gap", "run_id": "run-gap"})
        self.assertFalse(explicit["ok"])
        self.assertIn("gap direction", explicit["error"]["message"])
        unknown = self.call("create_discover_run", **{**base, "direction_id": "discover-story_montage-1", "run_id": "run-gap2"})
        self.assertFalse(unknown["ok"])
        self.assertIn("does not exist", unknown["error"]["message"])

    def test_create_discover_run_invalid_params(self):
        listed = self._listed()
        direction_id = listed["directions"][0]["direction_id"]
        base = {**self.common(), "inventory_path": str(self.inventory_path), "profile": "story_montage", "direction_id": direction_id, "material_inventory_sha256": listed["material_inventory_sha256"], "target_duration_seconds": 3, "run_id": "run-invalid"}
        for label, overrides in (
            ("profile", {"profile": "nope"}),
            ("duration zero", {"target_duration_seconds": 0}),
            ("duration too long", {"target_duration_seconds": 3601}),
            ("duration bool", {"target_duration_seconds": True}),
            ("duration nan", {"target_duration_seconds": float("nan")}),
            ("duration string", {"target_duration_seconds": "6"}),
            ("sha short", {"material_inventory_sha256": "abc"}),
            ("sha non-hex", {"material_inventory_sha256": "z" * 64}),
            ("missing direction", {"direction_id": ""}),
            ("direction not str", {"direction_id": 7}),
            ("run id invalid", {"run_id": "run-id with space"}),
        ):
            rejected = self.call("create_discover_run", **{**base, **overrides})
            self.assertFalse(rejected["ok"], label)
            self.assertEqual(rejected["error"]["code"], "bridge_error", label)
        both = self.call("create_discover_run", **{**base, "database_path": str(self.db)})
        self.assertFalse(both["ok"])
        self.assertIn("exactly one", both["error"]["message"])
        neither = {key: value for key, value in base.items() if key != "inventory_path"}
        missing = self.call("create_discover_run", **neither)
        self.assertFalse(missing["ok"])
        self.assertIn("exactly one", missing["error"]["message"])

    def test_list_discover_directions_invalid_params(self):
        base = {**self.common(), "inventory_path": str(self.inventory_path)}
        for label, limit in (("zero", 0), ("eleven", 11), ("bool", True), ("float", 1.5), ("string", "3")):
            rejected = self.call("list_discover_directions", **{**base, "profile": "story_montage", "limit": limit})
            self.assertFalse(rejected["ok"], label)
            self.assertIn("limit", rejected["error"]["message"])
        bad_profile = self.call("list_discover_directions", **{**base, "profile": "unknown_profile"})
        self.assertFalse(bad_profile["ok"])
        self.assertIn("profile", bad_profile["error"]["message"])
        both = self.call("list_discover_directions", **{**base, "database_path": str(self.db), "profile": "story_montage"})
        self.assertFalse(both["ok"])
        self.assertIn("exactly one", both["error"]["message"])


class Phase21GReferenceBridgeTests(unittest.TestCase):
    """Phase 21G: four-mode bridge with real idea/reference entry points.

    create_idea_run compiles a real multi-shot idea brief;
    analyze_reference_video runs the local mechanical analyzer into a
    dedicated container and never claims visual understanding;
    create_reference_run replays strict mechanical + frame-review artifacts
    through the reference brief planner into production remake/hybrid runs.
    """

    def setUp(self):
        self.inventory_temp, self.db, self.inventory = inventory_in_temp()
        self.workspace = Path(self.inventory_temp.name)
        self.inventory_path = self.workspace / "inventory.json"
        write_material_inventory(self.inventory, self.inventory_path)
        self.run_root = self.workspace / "runs"

    def tearDown(self):
        self.inventory_temp.cleanup()

    def call(self, command: str, **params) -> dict:
        request = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        completed = subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=request,
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("Traceback", completed.stdout)
        self.assertNotIn("Traceback", completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, completed.stdout)
        return json.loads(lines[0])

    def common(self):
        return {"workspace_root": str(self.workspace), "run_root": str(self.run_root)}

    def _reference_artifacts(self, tag="ref", shot_count=2, source=None):
        root = self.workspace
        source = source if source is not None else root / f"{tag}.mov"
        source.write_bytes(f"phase21g-{tag}-source".encode())
        frames = []
        for index in range(shot_count):
            frame = root / f"{tag}-frame-{index + 1}.jpg"
            frame.write_bytes(f"phase21g-{tag}-frame-{index + 1}".encode())
            frames.append({"time_seconds": index + 0.5, "absolute_path": str(frame)})
        detected = [
            {"id": f"shot-{index + 1}", "in_seconds": float(index), "out_seconds": float(index + 1), "frames": [frames[index]]}
            for index in range(shot_count)
        ]
        mechanical = build_reference_mechanical_analysis(source, detected_shots=detected, ffprobe_receipt={"tool": "synthetic", "version": "phase21g-test"})
        interpretations = [
            {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "a red kite lifts off from wet sand"}], "subject": "kite", "action": "lifts off", "timing": "early beat", "composition": "low angle", "movement": "rising", "lighting": "overcast", "quality_control": "sharp", "editorial_use": "opening grammar"},
            {"frame_indices": [1], "frame_reads": [{"index": 1, "read": True, "observation": "the kite banks over a wave crest"}], "subject": "kite", "action": "banks over", "timing": "late beat", "composition": "wide tracking", "movement": "lateral", "lighting": "soft light", "quality_control": "steady", "editorial_use": "closing grammar"},
        ][:shot_count]
        reviewed = [dict(interpretations[index], shot_id=detected[index]["id"]) for index in range(shot_count)]
        quality_path = root / f"{tag}-quality.json"
        quality_path.write_text(json.dumps({
            "status": "verified", "passed": True,
            "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
            "frame_count": shot_count, "shot_count": shot_count,
            "reviewed_shots_sha256": canonical_sha256(reviewed),
        }), encoding="utf-8")
        quality = build_reference_quality_artifact(mechanical, reviewed_shots=reviewed, sidecar_path=str(quality_path))
        review = build_reference_frame_review(mechanical, interpretations=interpretations, quality_artifact=quality, reviewer="phase21g-test")
        mechanical_path = root / f"{tag}-mechanical.json"
        mechanical_path.write_text(json.dumps(mechanical, ensure_ascii=False), encoding="utf-8")
        review_path = root / f"{tag}-review.json"
        review_path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
        return {"mechanical": mechanical, "review": review, "mechanical_path": mechanical_path, "review_path": review_path, "source": source, "quality_path": quality_path}

    def _manifest_entry(self, run_id):
        manifest = json.loads((self.run_root / run_id / "manifest.json").read_text(encoding="utf-8"))
        return json.loads(manifest["stages"]["entry"]["artifacts"][0]["artifact_json"])

    def _assert_no_frame_review(self, value):
        stack = [value]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                self.assertNotIn("frame_review", item, "frame_review leaked from the bridge response")
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)

    def _tampered_review(self, review):
        forged = dict(review)
        forged["reference_frame_review_sha256"] = "0" * 64
        path = self.workspace / "forged-review.json"
        path.write_text(json.dumps(forged, ensure_ascii=False), encoding="utf-8")
        return path

    def _nan_artifact(self):
        path = self.workspace / "nan-mechanical.json"
        path.write_text(json.dumps({"schema_version": float("nan")}), encoding="utf-8")
        return path

    def _not_dict_artifact(self):
        path = self.workspace / "array-mechanical.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")
        return path

    def _fake_receipt(self, mechanical, out_dir):
        receipt = {
            "schema_version": 1,
            "kind": "reference_video_analyzer_receipt",
            "adapter": "local-ffmpeg",
            "toolchain": "local ffmpeg/ffprobe",
            "audio_status": "not_analyzed",
            "reference_mechanical_analysis_path": str(out_dir / "reference_mechanical_analysis.json"),
            "reference_mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        }
        receipt["receipt_sha256"] = canonical_sha256({key: value for key, value in receipt.items() if key != "receipt_sha256"})
        return receipt

    def _write_fake_analysis(self, out_dir, mechanical, receipt=None):
        (out_dir / "frames").mkdir()
        (out_dir / "reference_mechanical_analysis.json").write_text(json.dumps(mechanical, ensure_ascii=False), encoding="utf-8")
        (out_dir / "reference_video_analyzer_receipt.json").write_text(json.dumps(receipt if receipt is not None else self._fake_receipt(mechanical, out_dir), ensure_ascii=False), encoding="utf-8")

    def test_phase21g_capabilities_four_modes_and_new_commands(self):
        response = self.call("capabilities")
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"]["bridge_version"], BRIDGE_VERSION)
        self.assertEqual(set(response["result"]["modes"]), {"create", "discover", "remake", "hybrid"})
        commands = response["result"]["commands"]
        self.assertIn("analyze_reference_video", commands)
        self.assertIn("commit_reference_frame_review", commands)
        self.assertIn("create_reference_run", commands)
        for legacy in ("create_idea_run", "create_artifact_run", "list_discover_directions", "create_discover_run", "attach_phase17_review", "preview_phase17_review_bundle", "prepare_phase18a_dry_run", "approve", "revoke", "checkpoint"):
            self.assertIn(legacy, commands)
        self.assertFalse(response["result"]["live_resolve"])
        self.assertFalse(response["result"]["cloud"])

    def test_phase21g_create_idea_run_30s_is_multislot_exact_and_within_ceiling(self):
        params = {**self.common(), "inventory_path": str(self.inventory_path), "run_id": "run-idea-30", "profile": "story_montage", "idea": "dawn fog lifting over the harbor", "target_duration_seconds": 30}
        created = self.call("create_idea_run", **params)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        self.assertEqual(created["result"]["current_stage"], "candidate_review")
        brief = self._manifest_entry("run-idea-30")["brief"]
        slots = brief["slots"]
        self.assertGreater(len(slots), 1)
        self.assertEqual(sum(slot["target_duration_seconds"] for slot in slots), 30.0)
        self.assertEqual(sum(beat["duration_seconds"] for beat in brief["structure"]["beats"]), 30.0)
        self.assertEqual(brief["deliverables"][0]["duration_seconds"], 30.0)
        self.assertTrue(all(slot["target_duration_seconds"] <= 6.0 for slot in slots), "story_montage shot ceiling")
        self.assertTrue(all(req["eligibility_layer"] == "search_only" for slot in slots for req in slot["semantic_requirements"]))

    def test_phase21g_analyze_reference_video_mechanical_only_closed_response(self):
        from scripts import macos_app_bridge as bridge_module
        external = self.workspace.parent / "external-source.mov"
        external.write_bytes(b"phase21g-external-source-bytes")
        artifacts = self._reference_artifacts(tag="an", shot_count=2, source=external)
        mechanical = artifacts["mechanical"]

        def fake_analyzer(src, out_dir, **kwargs):
            self._write_fake_analysis(out_dir, mechanical)
            return mechanical

        request = json.dumps({"command": "analyze_reference_video", "params": {**self.common(), "source_path": str(external), "analysis_id": "analysis-an-1"}}) + "\n"
        with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer) as core:
            response = json.loads(bridge_module.handle_line(request))
        self.assertTrue(response["ok"], response)
        result = response["result"]
        container = self.run_root / ".reference-analysis" / "analysis-an-1"
        self.assertEqual(core.call_args.args[0], external)
        self.assertEqual(core.call_args.args[1], container)
        self.assertEqual(
            core.call_args.kwargs,
            {"scene_threshold": 0.15, "frames_per_shot": 3},
        )
        self.assertEqual(result["analysis_id"], "analysis-an-1")
        self.assertEqual(result["analysis_container_path"], str(container))
        self.assertEqual(result["mechanical_analysis_path"], str(container / "reference_mechanical_analysis.json"))
        self.assertEqual(result["analyzer_receipt_path"], str(container / "reference_video_analyzer_receipt.json"))
        self.assertTrue(Path(result["mechanical_analysis_path"]).is_file())
        self.assertTrue(Path(result["analyzer_receipt_path"]).is_file())
        self.assertEqual(result["reference_file_sha256"], mechanical["reference_file"]["bytes_sha256"])
        self.assertEqual(result["mechanical_analysis_sha256"], mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(result["audio_status"], "audio_not_reviewed")
        self.assertEqual(result["understanding_status"], "mechanical_only")
        self.assertEqual(result["next_action"], "agent_frame_review_required")
        self.assertEqual([shot["id"] for shot in result["shots"]], ["shot-1", "shot-2"])
        self.assertEqual([shot["in_seconds"] for shot in result["shots"]], [0.0, 1.0])
        self.assertEqual([shot["out_seconds"] for shot in result["shots"]], [1.0, 2.0])
        self.assertEqual([shot["frames"][0]["index"] for shot in result["shots"]], [1, 1])
        self.assertEqual([shot["frames"][0]["sha256"] for shot in result["shots"]], [mechanical["detected_shots"][index]["frames"][0]["bytes_sha256"] for index in range(2)])
        self.assertEqual([Path(shot["frames"][0]["absolute_path"]).resolve() for shot in result["shots"]], [Path(frame["absolute_path"]).resolve() for frame in (frame for shot in mechanical["detected_shots"] for frame in shot["frames"])])
        self._assert_no_frame_review(result)
        with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer):
            generated = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**self.common(), "source_path": str(external), "analysis_id": None}}) + "\n"))
        self.assertTrue(generated["ok"], generated)
        self.assertRegex(generated["result"]["analysis_id"], r"^analysis-[0-9a-f]{32}$")
        self.assertEqual(Path(generated["result"]["analysis_container_path"]).name, generated["result"]["analysis_id"])

    def test_phase21g_analyze_reference_video_path_safety(self):
        from scripts import macos_app_bridge as bridge_module
        external = self.workspace.parent / "external-source.mov"
        external.write_bytes(b"phase21g-external-source-bytes")
        artifacts = self._reference_artifacts(tag="safe", source=external)
        mechanical = artifacts["mechanical"]

        def fake_analyzer(src, out_dir, **kwargs):
            self._write_fake_analysis(out_dir, mechanical)
            return mechanical

        base = {**self.common(), "source_path": str(external)}
        with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer) as core:
            ok1 = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**base, "analysis_id": "analysis-safe-1"}}) + "\n"))
            reused = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**base, "analysis_id": "analysis-safe-1"}}) + "\n"))
        self.assertTrue(ok1["ok"], ok1)
        self.assertFalse(reused["ok"])
        self.assertIn("already exists", reused["error"]["message"])
        self.assertEqual(core.call_count, 1)
        for bad in ("a/b", "..", "../escape", "bad id", ""):
            with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer) as core:
                rejected = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**base, "analysis_id": bad}}) + "\n"))
            self.assertFalse(rejected["ok"], bad)
            self.assertIn("analysis_id", rejected["error"]["message"])
            self.assertEqual(core.call_count, 0, bad)
        shutil.rmtree(self.run_root / ".reference-analysis")
        link_target = self.workspace / "elsewhere"
        link_target.mkdir()
        self.run_root.mkdir(parents=True, exist_ok=True)
        (self.run_root / ".reference-analysis").symlink_to(link_target, target_is_directory=True)
        with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer) as core:
            linked = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**base, "analysis_id": "analysis-link"}}) + "\n"))
        self.assertFalse(linked["ok"])
        self.assertEqual(linked["error"]["code"], "bridge_error")
        self.assertEqual(core.call_count, 0)

    def test_phase21g_analyze_reference_video_mock_cannot_forge_frame_review(self):
        from scripts import macos_app_bridge as bridge_module
        external = self.workspace.parent / "external-source.mov"
        external.write_bytes(b"phase21g-external-source-bytes")
        artifacts = self._reference_artifacts(tag="forge", source=external)
        forged = dict(artifacts["mechanical"])
        forged["frame_review"] = {"status": "verified", "shots": [], "understanding_status": "visual_reviewed"}

        def fake_forged(src, out_dir, **kwargs):
            (out_dir / "frames").mkdir()
            (out_dir / "reference_mechanical_analysis.json").write_text(json.dumps(forged), encoding="utf-8")
            (out_dir / "reference_video_analyzer_receipt.json").write_text(json.dumps({"kind": "x"}), encoding="utf-8")
            return forged

        with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_forged):
            response = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**self.common(), "source_path": str(external), "analysis_id": "analysis-forge-1"}}) + "\n"))
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("frame_review", response["error"]["message"])

    def test_phase21g_analyze_reference_video_real_fail_closed_integration(self):
        missing = self.workspace / "missing-source.mov"
        response = self.call("analyze_reference_video", **{**self.common(), "source_path": str(missing), "analysis_id": "analysis-missing-1"})
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertFalse((self.run_root / ".reference-analysis" / "analysis-missing-1").exists())

    def test_phase21g_analyze_reference_video_disk_artifact_must_match_return(self):
        from scripts import macos_app_bridge as bridge_module
        external = self.workspace.parent / "external-source.mov"
        external.write_bytes(b"phase21g-external-source-bytes")
        returned = self._reference_artifacts(tag="ret", shot_count=2, source=external)
        disk = self._reference_artifacts(tag="dsk", shot_count=2, source=external)
        mechanical_a = returned["mechanical"]
        mechanical_b = disk["mechanical"]
        self.assertNotEqual(mechanical_a["reference_mechanical_analysis_sha256"], mechanical_b["reference_mechanical_analysis_sha256"])

        def mismatched_analyzer(src, out_dir, **kwargs):
            self._write_fake_analysis(out_dir, mechanical_b)
            return mechanical_a

        with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=mismatched_analyzer):
            response = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**self.common(), "source_path": str(external), "analysis_id": "analysis-mismatch-1"}}) + "\n"))
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("does not match the on-disk", response["error"]["message"])

    def test_phase21g_analyze_reference_video_receipt_must_be_bound_and_self_hashed(self):
        from scripts import macos_app_bridge as bridge_module
        external = self.workspace.parent / "external-source.mov"
        external.write_bytes(b"phase21g-external-source-bytes")
        artifacts = self._reference_artifacts(tag="rcpt", shot_count=2, source=external)
        mechanical = artifacts["mechanical"]
        other_source = self.workspace.parent / "external-source-2.mov"
        other_source.write_bytes(b"phase21g-external-source-bytes-2")
        other = self._reference_artifacts(tag="rcpt2", shot_count=2, source=other_source)["mechanical"]

        def make_bad_receipt(out_dir, case):
            receipt = self._fake_receipt(mechanical, out_dir)
            if case == "wrong kind":
                receipt["kind"] = "some_other_receipt"
            elif case == "wrong sha":
                receipt["reference_mechanical_analysis_sha256"] = other["reference_mechanical_analysis_sha256"]
            elif case == "missing self hash":
                del receipt["receipt_sha256"]
            elif case == "wrong self hash":
                receipt["receipt_sha256"] = "0" * 64
            return receipt

        for index, case in enumerate(("wrong kind", "wrong sha", "missing self hash", "wrong self hash"), 1):
            def fake_analyzer(src, out_dir, **kwargs):
                self._write_fake_analysis(out_dir, mechanical, receipt=make_bad_receipt(out_dir, case))
                return mechanical
            with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer):
                response = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**self.common(), "source_path": str(external), "analysis_id": f"analysis-receipt-{index}"}}) + "\n"))
            self.assertFalse(response["ok"], case)
            self.assertEqual(response["error"]["code"], "bridge_error", case)
            self.assertIn("receipt", response["error"]["message"])

    def test_phase21g_analyze_reference_video_parent_swap_after_check_external_empty(self):
        from scripts import macos_app_bridge as bridge_module
        external = self.workspace.parent / "external-source.mov"
        external.write_bytes(b"phase21g-external-source-bytes")
        self._reference_artifacts(tag="swap", shot_count=2, source=external)
        analysis_id = "analysis-swap-1"
        parent = self.run_root / ".reference-analysis"
        parent.mkdir(parents=True)
        external_parent = self.workspace.parent / "external-parent"
        external_parent.mkdir(exist_ok=True)
        moved_parent = self.workspace / ".reference-analysis.moved"
        real_mkdir = os.mkdir
        swapped = {"done": False}

        def swapping_mkdir(name, mode=0o777, dir_fd=None):
            if dir_fd is not None and name == analysis_id and not swapped["done"]:
                swapped["done"] = True
                os.rename(parent, moved_parent)
                os.symlink(external_parent, parent)
            return real_mkdir(name, mode=mode, dir_fd=dir_fd)

        def fake_analyzer(src, out_dir, **kwargs):
            return self._reference_artifacts(tag="swap", shot_count=2, source=external)["mechanical"]

        with mock.patch.object(os, "mkdir", side_effect=swapping_mkdir):
            with mock.patch.object(bridge_module, "analyze_reference_video", side_effect=fake_analyzer) as core:
                response = json.loads(bridge_module.handle_line(json.dumps({"command": "analyze_reference_video", "params": {**self.common(), "source_path": str(external), "analysis_id": analysis_id}}) + "\n"))
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertEqual(swapped["done"], True)
        self.assertEqual(core.call_count, 0)
        self.assertEqual(list(external_parent.iterdir()), [], "child must never land in the swapped external parent")
        self.assertFalse((moved_parent / analysis_id).exists(), "this-run-created child must be cleaned up")

    def test_phase21g_create_reference_run_remake_and_hybrid_from_strict_review(self):
        artifacts = self._reference_artifacts(tag="ref", shot_count=2)
        mechanical, review = artifacts["mechanical"], artifacts["review"]
        base = {**self.common(), "inventory_path": str(self.inventory_path), "mechanical_analysis_path": str(artifacts["mechanical_path"]), "frame_review_path": str(artifacts["review_path"]), "profile": "story_montage"}
        remake = self.call("create_reference_run", **{**base, "mode": "remake", "run_id": "run-ref-remake"})
        self.assertTrue(remake["ok"], remake)
        result = remake["result"]
        self.assertEqual(result["mode"], "remake")
        self.assertEqual(result["production_profile"], "story_montage")
        self.assertEqual(result["next_action"], "await_approval:intake")
        self.assertEqual(result["current_stage"], "candidate_review")
        self.assertEqual(result["inventory_source"], "inventory_json")
        binding = result["reference_binding"]
        self.assertEqual(set(binding), {"mechanical_analysis_sha256", "reference_frame_review_sha256", "reference_source_sha256", "shot_count"})
        self.assertEqual(binding["mechanical_analysis_sha256"], mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(binding["reference_frame_review_sha256"], review["reference_frame_review_sha256"])
        self.assertEqual(binding["reference_source_sha256"], mechanical["reference_file"]["bytes_sha256"])
        self.assertEqual(binding["shot_count"], 2)
        entry = self._manifest_entry("run-ref-remake")
        self.assertEqual(set(entry), {"mechanical_analysis", "frame_review", "structure", "slots"})
        self.assertEqual(entry["mechanical_analysis"]["reference_mechanical_analysis_sha256"], mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(entry["frame_review"]["reference_frame_review_sha256"], review["reference_frame_review_sha256"])
        self.assertEqual(len(entry["slots"]), 2)
        self.assertEqual(sum(slot["target_duration_seconds"] for slot in entry["slots"]), 2.0)
        self.assertTrue(all(req["id"] == "reference-grammar-search-only" and req["eligibility_layer"] == "search_only" for slot in entry["slots"] for req in slot["semantic_requirements"]))
        hybrid = self.call("create_reference_run", **{**base, "mode": "hybrid", "run_id": "run-ref-hybrid", "idea": "kite surfing at dawn", "target_duration_seconds": 3.0})
        self.assertTrue(hybrid["ok"], hybrid)
        self.assertEqual(hybrid["result"]["mode"], "hybrid")
        self.assertEqual(hybrid["result"]["next_action"], "await_approval:intake")
        self.assertEqual(hybrid["result"]["reference_binding"]["mechanical_analysis_sha256"], mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(hybrid["result"]["reference_binding"]["reference_frame_review_sha256"], review["reference_frame_review_sha256"])
        self.assertEqual(hybrid["result"]["reference_binding"]["shot_count"], 2)
        entry2 = self._manifest_entry("run-ref-hybrid")
        self.assertEqual(set(entry2), {"brief", "mechanical_analysis", "frame_review"})
        brief = entry2["brief"]
        self.assertEqual(sum(slot["target_duration_seconds"] for slot in brief["slots"]), 3.0)
        self.assertEqual(brief["deliverables"][0]["duration_seconds"], 3.0)
        self.assertTrue(all(req["id"] == "idea-search-only" and req["eligibility_layer"] == "search_only" for slot in brief["slots"] for req in slot["semantic_requirements"]))
        self.assertTrue(all("kite surfing at dawn" in slot["visual_query"] for slot in brief["slots"]))

    def test_phase21g_create_reference_run_fail_closed_creates_no_run(self):
        good = self._reference_artifacts(tag="good", shot_count=2)
        other = self._reference_artifacts(tag="other", shot_count=2)
        base = {**self.common(), "inventory_path": str(self.inventory_path), "mechanical_analysis_path": str(good["mechanical_path"]), "frame_review_path": str(good["review_path"]), "profile": "story_montage", "run_id": "run-ref-bad"}
        cases = [
            ("missing review", {**base, "mode": "remake", "frame_review_path": None}),
            ("missing mechanical", {**base, "mode": "remake", "mechanical_analysis_path": None}),
            ("forged review", {**base, "mode": "remake", "frame_review_path": str(self._tampered_review(good["review"]))}),
            ("swapped review", {**base, "mode": "remake", "frame_review_path": str(other["review_path"])}),
            ("wrong mode", {**base, "mode": "create"}),
            ("unknown mode", {**base, "mode": "discover"}),
            ("wrong profile", {**base, "mode": "remake", "profile": "podcast_repurpose"}),
            ("remake with idea", {**base, "mode": "remake", "idea": "must not carry"}),
            ("hybrid no idea", {**base, "mode": "hybrid"}),
            ("NaN artifact", {**base, "mode": "remake", "mechanical_analysis_path": str(self._nan_artifact())}),
            ("non-object artifact", {**base, "mode": "remake", "mechanical_analysis_path": str(self._not_dict_artifact())}),
        ]
        for label, params in cases:
            response = self.call("create_reference_run", **params)
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)
            self.assertTrue(self._no_run("run-ref-bad"), label)
        outside_mech = self.workspace.parent / "outside-mech.json"
        outside_mech.write_text(json.dumps(good["mechanical"]), encoding="utf-8")
        outside_review = self.workspace.parent / "outside-review.json"
        outside_review.write_text(json.dumps(good["review"]), encoding="utf-8")
        mech_link = self.workspace / "mech-link.json"
        mech_link.symlink_to(good["mechanical_path"])
        for label, mech in (("outside mechanical", str(outside_mech)), ("symlinked mechanical", str(mech_link)), ("missing mechanical", str(self.workspace / "nope.json"))):
            response = self.call("create_reference_run", **{**base, "mode": "remake", "mechanical_analysis_path": mech})
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)
            self.assertTrue(self._no_run("run-ref-bad"), label)
        response = self.call("create_reference_run", **{**base, "mode": "hybrid", "idea": "x", "frame_review_path": str(outside_review)})
        self.assertFalse(response["ok"])
        self.assertTrue(self._no_run("run-ref-bad"))
        self.assertEqual(self.call("create_reference_run", **{**base, "mode": "remake", "target_duration_seconds": float("nan")})["error"]["code"], "bridge_error")
        self.assertEqual(self.call("create_reference_run", **{**base, "mode": "remake", "target_duration_seconds": 3601})["error"]["code"], "bridge_error")

    def _no_run(self, run_id):
        return not (self.run_root / run_id).exists()

    def test_phase21g_create_reference_run_database_readonly_and_evidence_unchanged(self):
        artifacts = self._reference_artifacts(tag="db", shot_count=2)
        evidence_paths = (artifacts["mechanical_path"], artifacts["review_path"], artifacts["quality_path"], artifacts["source"])
        hashes_before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in evidence_paths}
        db_before = sha256_file(self.db)
        self.assertFalse(Path(str(self.db) + "-wal").exists())
        self.assertFalse(Path(str(self.db) + "-shm").exists())
        params = {**self.common(), "database_path": str(self.db), "mechanical_analysis_path": str(artifacts["mechanical_path"]), "frame_review_path": str(artifacts["review_path"]), "profile": "talking_head", "mode": "hybrid", "idea": "an interview with a sailor", "run_id": "run-ref-db"}
        created = self.call("create_reference_run", **params)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["result"]["inventory_source"], "database_readonly_generated_inventory")
        self.assertEqual(created["result"]["mode"], "hybrid")
        self.assertEqual(created["result"]["next_action"], "await_approval:intake")
        self.assertEqual(db_before, sha256_file(self.db))
        self.assertFalse(Path(str(self.db) + "-wal").exists())
        self.assertFalse(Path(str(self.db) + "-shm").exists())
        manifest = json.loads((self.run_root / "run-ref-db" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["mode"], "hybrid")
        for path, before in hashes_before.items():
            self.assertEqual(before, hashlib.sha256(path.read_bytes()).hexdigest(), path)


class Phase21GCommitReferenceReviewBridgeTests(unittest.TestCase):
    """Phase 21G: closed ``commit_reference_frame_review`` bridge command.

    Commits strict visual interpretations through the real canonical commit
    API (scripts.reference_frame_review_commit) into a real analysis
    container under the fixed run root and verifies the raw closed receipt,
    fail-closed wire validation, path safety and error sanitization.  No
    production run, database, Resolve or source media is ever touched.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="montage-commit-")
        self.workspace = Path(self.tmp.name)
        self.run_root = self.workspace / "runs"
        self.container = self.run_root / ".reference-analysis" / "analysis-commit-1"
        self.container.mkdir(parents=True)
        self.frames_dir = self.container / "frames"
        self.frames_dir.mkdir()
        self.source = self.workspace / "media" / "target.mov"
        self.source.parent.mkdir()
        self.source.write_bytes(b"commit-source-bytes-v1")
        self.frame1 = self.frames_dir / "frame-1.jpg"
        self.frame2 = self.frames_dir / "frame-2.jpg"
        self.frame1.write_bytes(b"commit-frame-bytes-1")
        self.frame2.write_bytes(b"commit-frame-bytes-2")
        self.mechanical = build_reference_mechanical_analysis(
            self.source,
            detected_shots=[
                {"id": "shot-1", "in_seconds": 0.0, "out_seconds": 1.0, "frames": [{"time_seconds": 0.5, "absolute_path": str(self.frame1)}]},
                {"id": "shot-2", "in_seconds": 1.0, "out_seconds": 2.0, "frames": [{"time_seconds": 1.5, "absolute_path": str(self.frame2)}]},
            ],
            ffprobe_receipt={"tool": "synthetic", "version": "phase21g-commit-test"},
        )
        self.mechanical_path = self.container / "reference_mechanical_analysis.json"
        self.mechanical_path.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, command: str, **params) -> dict:
        request = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        return json.loads(bridge_module.handle_line(request))

    def call_process(self, command: str, **params) -> tuple[dict, str]:
        request = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        completed = subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=request,
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("Traceback", completed.stdout)
        self.assertNotIn("Traceback", completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, completed.stdout)
        return json.loads(lines[0]), completed.stderr

    def common(self):
        return {"workspace_root": str(self.workspace), "run_root": str(self.run_root)}

    def interpretations(self, seed_a="a-red-kite-lifts", seed_b="b-boat-banks"):
        return [
            {
                "shot_id": "shot-1",
                "frame_indices": [1],
                "frame_reads": [{"index": 1, "read": True, "observation": f"{seed_a} visible subject moving across frame 1"}],
                "subject": f"{seed_a} subject",
                "action": f"{seed_a} action",
                "timing": f"{seed_a} timing",
                "composition": f"{seed_a} composition",
                "movement": f"{seed_a} movement",
                "lighting": f"{seed_a} lighting",
                "quality_control": f"{seed_a} sharp stable",
                "editorial_use": f"{seed_a} opening beat",
            },
            {
                "shot_id": "shot-2",
                "frame_indices": [1],
                "frame_reads": [{"index": 1, "read": True, "observation": f"{seed_b} visible subject moving across frame 1"}],
                "subject": f"{seed_b} subject",
                "action": f"{seed_b} action",
                "timing": f"{seed_b} timing",
                "composition": f"{seed_b} composition",
                "movement": f"{seed_b} movement",
                "lighting": f"{seed_b} lighting",
                "quality_control": f"{seed_b} sharp stable",
                "editorial_use": f"{seed_b} closing beat",
            },
        ]

    def interpretations_json(self, **kwargs):
        return json.dumps(self.interpretations(**kwargs), ensure_ascii=False)

    def review_path(self):
        return self.container / REVIEW_FILENAME

    def sidecar_path(self):
        return self.container / SIDECAR_FILENAME

    def assert_no_outputs(self):
        self.assertFalse(self.review_path().exists(), "frame review must not be created")
        self.assertFalse(self.sidecar_path().exists(), "quality sidecar must not be created")
        leftovers = [p for p in self.container.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "no partial temporary files may remain")

    def test_commit_happy_path_returns_raw_canonical_receipt_and_is_idempotent(self):
        first = self.call(
            "commit_reference_frame_review",
            **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": self.interpretations_json()},
        )
        self.assertTrue(first["ok"], first)
        receipt = first["result"]
        self.assertEqual(
            set(receipt),
            {
                "schema_version",
                "commit_version",
                "status",
                "understanding_status",
                "next_action",
                "audio_status",
                "reviewer",
                "mechanical_analysis_path",
                "mechanical_analysis_sha256",
                "reference_file_sha256",
                "quality_sidecar_path",
                "quality_sidecar_sha256",
                "reference_frame_review_path",
                "reference_frame_review_sha256",
                "shot_count",
                "frame_count",
                "idempotent",
            },
        )
        self.assertEqual(receipt["status"], "verified")
        self.assertEqual(receipt["understanding_status"], "visual_reviewed_strict")
        self.assertEqual(receipt["next_action"], "reference_run_ready")
        self.assertEqual(receipt["audio_status"], "audio_not_reviewed")
        self.assertEqual(receipt["reviewer"], "agent_visual_review")
        self.assertIs(receipt["idempotent"], False)
        self.assertEqual(receipt["shot_count"], 2)
        self.assertEqual(receipt["frame_count"], 2)
        self.assertEqual(receipt["mechanical_analysis_sha256"], self.mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(receipt["reference_file_sha256"], self.mechanical["reference_file"]["bytes_sha256"])
        self.assertEqual(Path(receipt["mechanical_analysis_path"]).resolve(), self.mechanical_path.resolve())
        self.assertEqual(Path(receipt["quality_sidecar_path"]).resolve(), self.sidecar_path().resolve())
        self.assertEqual(Path(receipt["reference_frame_review_path"]).resolve(), self.review_path().resolve())
        self.assertTrue(self.sidecar_path().is_file())
        self.assertTrue(self.review_path().is_file())
        review = json.loads(self.review_path().read_text(encoding="utf-8"))
        validate_reference_frame_review(review, self.mechanical)
        self.assertEqual(receipt["reference_frame_review_sha256"], review["reference_frame_review_sha256"])
        self.assertEqual(receipt["quality_sidecar_sha256"], hashlib.sha256(self.sidecar_path().read_bytes()).hexdigest())
        for forbidden in ("run_id", "timeline", "delivery"):
            self.assertNotIn(forbidden, json.dumps(receipt))

        second = self.call(
            "commit_reference_frame_review",
            **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": self.interpretations_json()},
        )
        self.assertTrue(second["ok"], second)
        self.assertIs(second["result"]["idempotent"], True)
        self.assertEqual(second["result"]["reference_frame_review_sha256"], receipt["reference_frame_review_sha256"])
        self.assertEqual(second["result"]["quality_sidecar_sha256"], receipt["quality_sidecar_sha256"])
        self.assertEqual(
            self.mechanical_path.read_bytes(),
            json.dumps(self.mechanical, ensure_ascii=False).encode("utf-8"),
            "mechanical analysis must never be rewritten",
        )
        self.assertEqual(self.source.read_bytes(), b"commit-source-bytes-v1")
        self.assertEqual(self.frame1.read_bytes(), b"commit-frame-bytes-1")
        self.assertEqual(self.frame2.read_bytes(), b"commit-frame-bytes-2")

    def test_commit_process_boundary_happy_and_no_traceback(self):
        response, stderr = self.call_process(
            "commit_reference_frame_review",
            **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": self.interpretations_json()},
        )
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"]["understanding_status"], "visual_reviewed_strict")
        self.assertNotIn("Traceback", stderr)
        self.assertTrue(self.review_path().is_file())
        self.assertTrue(self.sidecar_path().is_file())

    def test_commit_rejects_unknown_keys_and_override_attempts(self):
        base = {**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": self.interpretations_json()}
        for label, extra in (
            ("reviewer", {"reviewer": "forged_agent"}),
            ("output_path", {"output_path": str(self.workspace / "forged-output.json")}),
            ("frame_review_path", {"frame_review_path": str(self.workspace / "forged-review.json")}),
            ("review_path", {"review_path": str(self.workspace / "forged-review.json")}),
            ("run_id", {"run_id": "run-forged"}),
            ("analysis_id", {"analysis_id": "analysis-forged"}),
            ("arbitrary", {"extra": {"x": 1}}),
        ):
            response = self.call("commit_reference_frame_review", **{**base, **extra})
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)
            self.assertIn("accepts only", response["error"]["message"], label)
            self.assert_no_outputs()

    def test_commit_json_wire_validation_fail_closed(self):
        base = {**self.common(), "mechanical_analysis_path": str(self.mechanical_path)}
        oversize_json = "[" + " " * MAX_INTERPRETATION_BYTES + "]"
        cases = (
            ("missing", None),
            ("non-string int", 42),
            ("non-string object", {"a": 1}),
            ("malformed", "not json"),
            ("truncated", "[{\"shot_id\": "),
            ("object not list", "{\"a\": 1}"),
            ("string not list", "\"a string\""),
            ("number not list", "42"),
            ("NaN", "[{\"subject\": NaN}]"),
            ("Infinity", "[{\"subject\": Infinity}]"),
            ("NUL literal", "[\"a\x00b\"]"),
            ("NUL escaped", "\"[\\u0000]\""),
            ("oversize", oversize_json),
        )
        for label, bad in cases:
            response = self.call("commit_reference_frame_review", **{**base, "interpretations_json": bad})
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)
            self.assert_no_outputs()
        response = self.call("commit_reference_frame_review", **base)
        self.assertFalse(response["ok"])
        self.assertIn("required", response["error"]["message"])

    def test_commit_path_safety_fail_closed(self):
        valid = self.interpretations_json()
        tag = Path(self.tmp.name).name
        outside_workspace = self.workspace.parent / f"outside-mechanical-{tag}.json"
        outside_workspace.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(outside_workspace.unlink, missing_ok=True)
        inside_workspace = self.workspace / "other-mechanical.json"
        inside_workspace.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        mech_link = self.workspace / "mech-link.json"
        mech_link.symlink_to(self.mechanical_path)
        real_container = self.run_root / ".reference-analysis" / "real-container"
        real_container.mkdir()
        linked_mech = real_container / "reference_mechanical_analysis.json"
        linked_mech.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        container_link = self.run_root / ".reference-analysis" / "link-container"
        container_link.symlink_to(real_container, target_is_directory=True)
        outside_runs = Path(tempfile.mkdtemp(prefix="montage-outside-runs-"))
        self.addCleanup(shutil.rmtree, outside_runs, ignore_errors=True)
        other_run_root = self.workspace / "other-runs"
        other_mech = other_run_root / ".reference-analysis" / "analysis-x" / "reference_mechanical_analysis.json"
        other_mech.parent.mkdir(parents=True)
        other_mech.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        cases = (
            ("relative path", str(self.mechanical_path.relative_to(self.workspace)), self.common()),
            ("missing file", str(self.workspace / "nope.json"), self.common()),
            ("outside workspace", str(outside_workspace), self.common()),
            ("inside workspace outside run_root", str(inside_workspace), self.common()),
            ("symlinked mechanical", str(mech_link), self.common()),
            ("symlinked parent", str(self.run_root / ".reference-analysis" / "link-container" / "reference_mechanical_analysis.json"), self.common()),
            ("other run root", str(other_mech), self.common()),
            ("run_root outside workspace", str(self.mechanical_path), {"workspace_root": str(self.workspace), "run_root": str(outside_runs)}),
            ("run_root equals workspace", str(self.mechanical_path), {"workspace_root": str(self.workspace), "run_root": str(self.workspace)}),
        )
        for label, mech, common in cases:
            response = self.call(
                "commit_reference_frame_review",
                **{**common, "mechanical_analysis_path": mech, "interpretations_json": valid},
            )
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)
            self.assert_no_outputs()

    def test_commit_error_never_leaks_payload_or_traceback(self):
        secret = "SUPER_SECRET_FRAME_OBSERVATION_7f3a"
        wrong_length = self.interpretations()[:1]
        wrong_length[0]["frame_reads"][0]["observation"] = secret
        response, stderr = self.call_process(
            "commit_reference_frame_review",
            **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": json.dumps(wrong_length, ensure_ascii=False)},
        )
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertNotIn(secret, response["error"]["message"])
        self.assertNotIn(secret, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assert_no_outputs()

        wrong_identity = self.interpretations()
        wrong_identity[1]["shot_id"] = "shot-9"
        response = self.call(
            "commit_reference_frame_review",
            **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": json.dumps(wrong_identity, ensure_ascii=False)},
        )
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("shot identity", response["error"]["message"])
        self.assert_no_outputs()


class Phase21GInspectReferenceReviewBridgeTests(unittest.TestCase):
    """Phase 21G: bridge-internal canonical readback of a committed strict
    reference frame review (``inspect_reference_frame_review``).

    The command re-verifies committed artifacts strictly from disk instead of
    trusting tool previews, is strictly read-only, fails closed on any
    inconsistency, and is deliberately NOT exposed through the montage-engine
    MCP server.  Every test starts from a real commit so readback always sees
    the exact container layout the app produces.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="montage-inspect-")
        self.workspace = Path(self.tmp.name)
        self.run_root = self.workspace / "runs"
        self.container = self.run_root / getattr(self, "analysis_prefix", "") / ".reference-analysis" / "analysis-inspect-1"
        self.container.mkdir(parents=True)
        self.frames_dir = self.container / "frames"
        self.frames_dir.mkdir()
        self.source = self.workspace / "media" / "target.mov"
        self.source.parent.mkdir()
        self.source.write_bytes(b"inspect-source-bytes-v1")
        self.frame1 = self.frames_dir / "frame-1.jpg"
        self.frame2 = self.frames_dir / "frame-2.jpg"
        self.frame1.write_bytes(b"inspect-frame-bytes-1")
        self.frame2.write_bytes(b"inspect-frame-bytes-2")
        self.mechanical = build_reference_mechanical_analysis(
            self.source,
            detected_shots=[
                {"id": "shot-1", "in_seconds": 0.0, "out_seconds": 1.0, "frames": [{"time_seconds": 0.5, "absolute_path": str(self.frame1)}]},
                {"id": "shot-2", "in_seconds": 1.0, "out_seconds": 2.0, "frames": [{"time_seconds": 1.5, "absolute_path": str(self.frame2)}]},
            ],
            ffprobe_receipt={"tool": "synthetic", "version": "phase21g-inspect-test"},
        )
        self.mechanical_path = self.container / "reference_mechanical_analysis.json"
        self.mechanical_path.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        committed = self.call(
            "commit_reference_frame_review",
            **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path), "interpretations_json": self.interpretations_json()},
        )
        self.assertTrue(committed["ok"], committed)
        self.receipt = committed["result"]
        self.review = json.loads(self.review_path().read_text(encoding="utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, command: str, **params) -> dict:
        request = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        return json.loads(bridge_module.handle_line(request))

    def call_process(self, command: str, **params) -> tuple[dict, str]:
        request = json.dumps({"command": command, "params": params}, ensure_ascii=False) + "\n"
        completed = subprocess.run(
            [sys.executable, str(BRIDGE)],
            input=request,
            text=True,
            capture_output=True,
            cwd=ROOT,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("Traceback", completed.stdout)
        self.assertNotIn("Traceback", completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, completed.stdout)
        return json.loads(lines[0]), completed.stderr

    def common(self):
        return {"workspace_root": str(self.workspace), "run_root": str(self.run_root)}

    def params(self):
        return {
            **self.common(),
            "mechanical_analysis_path": str(self.mechanical_path),
            "reference_frame_review_path": str(self.review_path()),
        }

    def interpretations(self, seed_a="a-red-kite-lifts", seed_b="b-boat-banks"):
        return [
            {
                "shot_id": "shot-1",
                "frame_indices": [1],
                "frame_reads": [{"index": 1, "read": True, "observation": f"{seed_a} visible subject moving across frame 1"}],
                "subject": f"{seed_a} subject",
                "action": f"{seed_a} action",
                "timing": f"{seed_a} timing",
                "composition": f"{seed_a} composition",
                "movement": f"{seed_a} movement",
                "lighting": f"{seed_a} lighting",
                "quality_control": f"{seed_a} sharp stable",
                "editorial_use": f"{seed_a} opening beat",
            },
            {
                "shot_id": "shot-2",
                "frame_indices": [1],
                "frame_reads": [{"index": 1, "read": True, "observation": f"{seed_b} visible subject moving across frame 1"}],
                "subject": f"{seed_b} subject",
                "action": f"{seed_b} action",
                "timing": f"{seed_b} timing",
                "composition": f"{seed_b} composition",
                "movement": f"{seed_b} movement",
                "lighting": f"{seed_b} lighting",
                "quality_control": f"{seed_b} sharp stable",
                "editorial_use": f"{seed_b} closing beat",
            },
        ]

    def interpretations_json(self, **kwargs):
        return json.dumps(self.interpretations(**kwargs), ensure_ascii=False)

    def review_path(self):
        return self.container / REVIEW_FILENAME

    def sidecar_path(self):
        return self.container / SIDECAR_FILENAME

    def tree_snapshot(self):
        records = []
        for path in sorted(self.workspace.rglob("*")):
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                records.append((str(path.relative_to(self.workspace)), hashlib.sha256(path.read_bytes()).hexdigest(), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)))
        return records

    def write_analyzer_receipt(self):
        receipt = {
            "schema_version": 1,
            "kind": "reference_video_analyzer_receipt",
            "adapter": "local-ffmpeg",
            "toolchain": "local ffmpeg/ffprobe",
            "audio_status": "not_analyzed",
            "reference_mechanical_analysis_path": str(self.mechanical_path),
            "reference_mechanical_analysis_sha256": self.mechanical["reference_mechanical_analysis_sha256"],
        }
        receipt["receipt_sha256"] = bridge_module.canonical_sha256(receipt)
        (self.container / "reference_video_analyzer_receipt.json").write_text(json.dumps(receipt), encoding="utf-8")

    def test_find_reference_reuses_nested_canonical_artifacts_read_only(self):
        self.tearDown()
        self.analysis_prefix = "history/engine"
        self.setUp()
        self.write_analyzer_receipt()
        # Historical reference containers can be below a run's engine root.
        before = self.tree_snapshot()
        response = self.call("find_reference_analysis", **self.common(), source_path=str(self.source))
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"]["status"], "found")
        self.assertEqual(Path(response["result"]["analysis"]["mechanical_analysis_path"]).resolve(), self.mechanical_path.resolve())
        self.assertEqual(response["result"]["review"]["shot_count"], 2)
        self.assertEqual(before, self.tree_snapshot())

    def test_find_reference_not_found_does_not_create_or_infer(self):
        other = self.source.with_name("other.mov")
        other.write_bytes(b"unrelated source")
        before = self.tree_snapshot()
        response = self.call("find_reference_analysis", **self.common(), source_path=str(other))
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"], {"status": "not_found", "analysis": None, "review": None})
        self.assertEqual(before, self.tree_snapshot())

    def test_find_reference_rejects_damaged_review_and_unknown_parameters(self):
        self.write_analyzer_receipt()
        self.review_path().write_text("{}", encoding="utf-8")
        before = self.tree_snapshot()
        response = self.call("find_reference_analysis", **self.common(), source_path=str(self.source))
        self.assertFalse(response["ok"], response)
        self.assertEqual(before, self.tree_snapshot())
        response = self.call("find_reference_analysis", **self.common(), source_path=str(self.source), skip_validation=True)
        self.assertFalse(response["ok"], response)

    def test_inspect_happy_path_closed_projection_and_strict_read_only(self):
        before = self.tree_snapshot()
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertTrue(response["ok"], response)
        result = response["result"]
        self.assertEqual(
            set(result),
            {
                "schema_version",
                "status",
                "understanding_status",
                "next_action",
                "audio_status",
                "reviewer",
                "mechanical_analysis_path",
                "mechanical_analysis_sha256",
                "reference_frame_review_path",
                "reference_frame_review_sha256",
                "quality_sidecar_path",
                "quality_sidecar_sha256",
                "gate_scope",
                "reference_file_sha256",
                "reference_source_path",
                "shot_count",
                "frame_count",
                "shots",
            },
        )
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["understanding_status"], "visual_reviewed_strict")
        self.assertEqual(result["next_action"], "reference_run_ready")
        self.assertEqual(result["audio_status"], "audio_not_reviewed")
        self.assertEqual(result["reviewer"], "agent_visual_review")
        self.assertEqual(Path(result["mechanical_analysis_path"]).resolve(), self.mechanical_path.resolve())
        self.assertEqual(result["mechanical_analysis_sha256"], self.receipt["mechanical_analysis_sha256"])
        self.assertEqual(result["reference_file_sha256"], self.receipt["reference_file_sha256"])
        self.assertEqual(result["reference_source_path"], str(self.source.resolve()))
        self.assertEqual(Path(result["reference_frame_review_path"]).resolve(), self.review_path().resolve())
        self.assertEqual(result["reference_frame_review_sha256"], self.receipt["reference_frame_review_sha256"])
        self.assertEqual(Path(result["quality_sidecar_path"]).resolve(), self.sidecar_path().resolve())
        self.assertEqual(result["quality_sidecar_sha256"], self.receipt["quality_sidecar_sha256"])
        self.assertEqual(result["gate_scope"], SIDECAR_GATE_SCOPE)
        self.assertEqual(result["shot_count"], 2)
        self.assertEqual(result["frame_count"], 2)
        self.assertEqual(len(result["shots"]), 2)
        for shot, mechanical_shot, row in zip(result["shots"], self.mechanical["detected_shots"], self.review["shots"]):
            self.assertEqual(
                set(shot),
                {"id", "in_seconds", "out_seconds", "frame_indices", "frame_reads", "subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use"},
            )
            self.assertEqual(shot["id"], mechanical_shot["id"])
            self.assertEqual(shot["in_seconds"], mechanical_shot["in_seconds"])
            self.assertEqual(shot["out_seconds"], mechanical_shot["out_seconds"])
            self.assertEqual(shot["frame_indices"], [frame["index"] for frame in mechanical_shot["frames"]])
            self.assertEqual(shot["frame_reads"], row["frame_reads"])
            for field in ("subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use"):
                self.assertEqual(shot[field], row[field])
        serialized = json.dumps(result)
        for forbidden in ("run_id", "timeline", "delivery", "absolute_path"):
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(self.tree_snapshot(), before, "inspect must never create or mutate any file")

    def test_inspect_capabilities_bridge_only_never_engine_mcp(self):
        response = self.call("capabilities")
        self.assertTrue(response["ok"], response)
        self.assertIn("inspect_reference_frame_review", response["result"]["commands"])
        engine_source = (ROOT / "scripts" / "montage_engine_mcp.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "montage_inspect_reference_frame_review",
            engine_source,
            "readback command must never be registered as an engine tool",
        )
        self.assertIn(
            '"inspect_reference_frame_review"',
            engine_source,
            "bridge-internal readback must remain explicit in the engine deny set",
        )

    def test_inspect_tampered_mechanical_fails_closed(self):
        tampered = copy.deepcopy(self.mechanical)
        tampered["keyframe_count"] -= 1
        self.mechanical_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")

    def test_inspect_tampered_source_fails_closed(self):
        self.source.write_bytes(b"inspect-source-bytes-CHANGED")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")

    def test_inspect_rejects_resigned_source_through_parent_symlink(self):
        alias_parent = self.workspace / "source-parent-alias"
        alias_parent.symlink_to(self.source.parent, target_is_directory=True)
        alias_source = alias_parent / self.source.name

        forged_mechanical = copy.deepcopy(self.mechanical)
        forged_mechanical["reference_file"]["absolute_path"] = str(alias_source)
        forged_mechanical["reference_mechanical_analysis_sha256"] = canonical_sha256({
            key: value
            for key, value in forged_mechanical.items()
            if key != "reference_mechanical_analysis_sha256"
        })
        self.mechanical_path.write_text(json.dumps(forged_mechanical, ensure_ascii=False), encoding="utf-8")

        rows = self.review["shots"]
        sidecar = {
            "status": "verified",
            "passed": True,
            "mechanical_analysis_sha256": forged_mechanical["reference_mechanical_analysis_sha256"],
            "frame_count": sum(len(shot["frames"]) for shot in forged_mechanical["detected_shots"]),
            "shot_count": len(forged_mechanical["detected_shots"]),
            "reviewed_shots_sha256": canonical_sha256(rows),
            "gate_scope": SIDECAR_GATE_SCOPE,
        }
        self.sidecar_path().write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        quality = build_reference_quality_artifact(
            forged_mechanical,
            reviewed_shots=rows,
            sidecar_path=str(self.sidecar_path()),
        )
        forged_review = build_reference_frame_review(
            forged_mechanical,
            interpretations=rows,
            quality_artifact=quality,
            reviewer="agent_visual_review",
        )
        validate_reference_frame_review(forged_review, forged_mechanical)
        self.review_path().write_text(json.dumps(forged_review, ensure_ascii=False), encoding="utf-8")

        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("symlink components", response["error"]["message"])
        self.assertIsNone(response["result"])

    def test_inspect_tampered_frame_fails_closed(self):
        self.frame1.write_bytes(b"inspect-frame-bytes-CHANGED")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")

    def test_inspect_tampered_review_fails_closed(self):
        tampered = copy.deepcopy(self.review)
        tampered["reference_frame_review_sha256"] = "0" * 64
        self.review_path().write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")

    def test_inspect_tampered_sidecar_fails_closed(self):
        sidecar = json.loads(self.sidecar_path().read_text(encoding="utf-8"))
        sidecar["passed"] = False
        self.sidecar_path().write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")

    def test_inspect_missing_gate_scope_fails_closed(self):
        rows = self.review["shots"]
        sidecar = json.loads(self.sidecar_path().read_text(encoding="utf-8"))
        del sidecar["gate_scope"]
        self.sidecar_path().write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        quality = build_reference_quality_artifact(self.mechanical, reviewed_shots=rows, sidecar_path=str(self.sidecar_path()))
        forged = build_reference_frame_review(self.mechanical, interpretations=rows, quality_artifact=quality, reviewer="agent_visual_review")
        validate_reference_frame_review(forged, self.mechanical)
        original = self.review_path().read_bytes()
        self.review_path().write_text(json.dumps(forged, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("gate_scope", response["error"]["message"])
        self.assertIsNone(response["result"], "forged gate_scope must never project a result")
        self.review_path().write_bytes(original)

    def test_inspect_tampered_gate_scope_fails_closed(self):
        rows = self.review["shots"]
        sidecar = json.loads(self.sidecar_path().read_text(encoding="utf-8"))
        sidecar["gate_scope"] = "visual_evidence_gate_only"
        self.sidecar_path().write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        quality = build_reference_quality_artifact(self.mechanical, reviewed_shots=rows, sidecar_path=str(self.sidecar_path()))
        forged = build_reference_frame_review(self.mechanical, interpretations=rows, quality_artifact=quality, reviewer="agent_visual_review")
        validate_reference_frame_review(forged, self.mechanical)
        original = self.review_path().read_bytes()
        self.review_path().write_text(json.dumps(forged, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("gate_scope", response["error"]["message"])
        self.assertIsNone(response["result"], "forged gate_scope must never project a result")
        self.review_path().write_bytes(original)

    def test_inspect_rejects_unknown_keys_and_override_attempts(self):
        base = self.params()
        for label, extra in (
            ("reviewer", {"reviewer": "forged_agent"}),
            ("output_path", {"output_path": str(self.workspace / "forged-output.json")}),
            ("sidecar_path", {"sidecar_path": str(self.workspace / "forged-sidecar.json")}),
            ("frame_review_path", {"frame_review_path": str(self.workspace / "forged-review.json")}),
            ("review_path", {"review_path": str(self.workspace / "forged-review.json")}),
            ("run_id", {"run_id": "run-forged"}),
            ("analysis_id", {"analysis_id": "analysis-forged"}),
            ("arbitrary", {"extra": {"x": 1}}),
        ):
            response = self.call("inspect_reference_frame_review", **{**base, **extra})
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)
            self.assertIn("accepts only", response["error"]["message"], label)
        response = self.call("inspect_reference_frame_review", **{**self.common(), "reference_frame_review_path": str(self.review_path())})
        self.assertFalse(response["ok"])
        self.assertIn("required", response["error"]["message"])
        response = self.call("inspect_reference_frame_review", **{**self.common(), "mechanical_analysis_path": str(self.mechanical_path)})
        self.assertFalse(response["ok"])
        self.assertIn("required", response["error"]["message"])

    def test_inspect_path_safety_fail_closed(self):
        valid_review = str(self.review_path())
        tag = Path(self.tmp.name).name
        outside_workspace_mech = self.workspace.parent / f"outside-mech-{tag}.json"
        outside_workspace_mech.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(outside_workspace_mech.unlink, missing_ok=True)
        outside_workspace_review = self.workspace.parent / f"outside-review-{tag}.json"
        outside_workspace_review.write_text(json.dumps(self.review, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(outside_workspace_review.unlink, missing_ok=True)
        inside_workspace = self.workspace / "other-mechanical.json"
        inside_workspace.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        mech_link = self.workspace / "mech-link.json"
        mech_link.symlink_to(self.mechanical_path)
        review_link = self.workspace / "review-link.json"
        review_link.symlink_to(self.review_path())
        real_container = self.run_root / ".reference-analysis" / "real-container"
        real_container.mkdir()
        linked_mech = real_container / "reference_mechanical_analysis.json"
        linked_mech.write_text(json.dumps(self.mechanical, ensure_ascii=False), encoding="utf-8")
        container_link = self.run_root / ".reference-analysis" / "link-container"
        container_link.symlink_to(real_container, target_is_directory=True)
        mech_hard = self.workspace / "mech-hard.json"
        os.link(self.mechanical_path, mech_hard)
        other_container = self.run_root / ".reference-analysis" / "other-container"
        other_container.mkdir()
        wrong_sibling = other_container / REVIEW_FILENAME
        wrong_sibling.write_text(json.dumps(self.review, ensure_ascii=False), encoding="utf-8")
        wrong_name = self.container / "forged-review.json"
        wrong_name.write_text(json.dumps(self.review, ensure_ascii=False), encoding="utf-8")
        outside_runs = Path(tempfile.mkdtemp(prefix="montage-outside-runs-"))
        self.addCleanup(shutil.rmtree, outside_runs, ignore_errors=True)
        cases = (
            ("relative mech", str(self.mechanical_path.relative_to(self.workspace)), valid_review, self.common()),
            ("relative review", str(self.mechanical_path), str(self.review_path().relative_to(self.workspace)), self.common()),
            ("missing mech", str(self.workspace / "nope.json"), valid_review, self.common()),
            ("missing review", str(self.mechanical_path), str(self.container / "nope.json"), self.common()),
            ("symlinked mech leaf", str(mech_link), valid_review, self.common()),
            ("symlinked review leaf", str(self.mechanical_path), str(review_link), self.common()),
            ("symlinked parent", str(container_link / "reference_mechanical_analysis.json"), str(container_link / REVIEW_FILENAME), self.common()),
            ("hardlinked mech", str(mech_hard), valid_review, self.common()),
            ("wrong sibling review", str(self.mechanical_path), str(wrong_sibling), self.common()),
            ("wrong review filename", str(self.mechanical_path), str(wrong_name), self.common()),
            ("mech outside run_root", str(inside_workspace), valid_review, self.common()),
            ("mech outside workspace", str(outside_workspace_mech), valid_review, self.common()),
            ("review outside workspace", str(self.mechanical_path), str(outside_workspace_review), self.common()),
            ("run_root outside workspace", str(self.mechanical_path), valid_review, {"workspace_root": str(self.workspace), "run_root": str(outside_runs)}),
            ("run_root equals workspace", str(self.mechanical_path), valid_review, {"workspace_root": str(self.workspace), "run_root": str(self.workspace)}),
        )
        for label, mech, review, common in cases:
            response = self.call("inspect_reference_frame_review", **{**common, "mechanical_analysis_path": mech, "reference_frame_review_path": review})
            self.assertFalse(response["ok"], label)
            self.assertEqual(response["error"]["code"], "bridge_error", label)

    def test_inspect_missing_run_root_fails_without_creating_anything(self):
        before = self.tree_snapshot()
        missing = self.workspace / "no-such-runs"
        response = self.call("inspect_reference_frame_review", **{**self.params(), "run_root": str(missing)})
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertFalse(missing.exists())
        self.assertEqual(self.tree_snapshot(), before, "missing run_root must never be created")

    def test_inspect_mid_read_swap_seam_fails_closed(self):
        real = bridge_module._readback_snapshot
        state = {"calls": 0}

        def flaky(path, label, cap):
            result = real(path, label, cap)
            state["calls"] += 1
            if state["calls"] >= 4 and label == "mechanical analysis":
                raw = bytearray(result[0])
                raw[0] ^= 0x01
                return bytes(raw), result[1]
            return result

        with mock.patch.object(bridge_module, "_readback_snapshot", side_effect=flaky):
            response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("changed during the readback", response["error"]["message"])

    def test_inspect_rejects_relocated_sidecar_and_forged_reviewer(self):
        rows = self.review["shots"]
        other = self.run_root / ".reference-analysis" / "sidecar-elsewhere"
        other.mkdir()
        other_sidecar = other / SIDECAR_FILENAME
        other_sidecar.write_bytes(self.sidecar_path().read_bytes())
        relocated_quality = build_reference_quality_artifact(self.mechanical, reviewed_shots=rows, sidecar_path=str(other_sidecar))
        relocated = build_reference_frame_review(self.mechanical, interpretations=rows, quality_artifact=relocated_quality, reviewer="agent_visual_review")
        validate_reference_frame_review(relocated, self.mechanical)
        original = self.review_path().read_bytes()
        self.review_path().write_text(json.dumps(relocated, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("quality sidecar", response["error"]["message"])
        self.review_path().write_bytes(original)

        forged = build_reference_frame_review(self.mechanical, interpretations=rows, quality_artifact=self.review["quality_artifact"], reviewer="forged_agent")
        validate_reference_frame_review(forged, self.mechanical)
        self.review_path().write_text(json.dumps(forged, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("reviewer", response["error"]["message"])

    def test_inspect_rejects_sidecar_symlink_alias_even_after_resigning(self):
        alias = self.container / "alias-sidecar.json"
        alias.symlink_to(self.sidecar_path())
        rows = self.review["shots"]
        quality = build_reference_quality_artifact(self.mechanical, reviewed_shots=rows, sidecar_path=str(self.sidecar_path()))
        forged_quality = dict(quality)
        forged_quality["sidecar_path"] = str(alias)
        forged_quality["quality_artifact_sha256"] = canonical_sha256({key: value for key, value in forged_quality.items() if key != "quality_artifact_sha256"})
        forged_review = build_reference_frame_review(self.mechanical, interpretations=rows, quality_artifact=forged_quality, reviewer="agent_visual_review")
        validate_reference_frame_review(forged_review, self.mechanical)
        original = self.review_path().read_bytes()
        self.review_path().write_text(json.dumps(forged_review, ensure_ascii=False), encoding="utf-8")
        response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("quality sidecar", response["error"]["message"])
        self.review_path().write_bytes(original)

    def test_inspect_source_tampered_after_validation_fails_closed(self):
        real = bridge_module._streaming_media_snapshot
        state = {"reference source": 0}

        def flaky(path, label, cap):
            result = real(path, label, cap)
            state[label] = state.get(label, 0) + 1
            if label == "reference source" and state[label] >= 2:
                return "0" * 64, result[1]
            return result

        with mock.patch.object(bridge_module, "_streaming_media_snapshot", side_effect=flaky):
            response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("changed during the readback", response["error"]["message"])
        self.assertIsNone(response["result"], "tampered readback must never project a result")

    def test_inspect_frame_inode_swap_after_validation_fails_closed(self):
        real = bridge_module._streaming_media_snapshot
        state = {"frame": 0}

        def flaky(path, label, cap):
            result = real(path, label, cap)
            state[label] = state.get(label, 0) + 1
            if label == "frame" and state[label] >= 3:
                dev, ino, nlink, size, mtime = result[1]
                return result[0], (dev + 1, ino + 1, nlink, size, mtime)
            return result

        with mock.patch.object(bridge_module, "_streaming_media_snapshot", side_effect=flaky):
            response = self.call("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertIn("changed during the readback", response["error"]["message"])
        self.assertIsNone(response["result"], "swapped readback must never project a result")

    def test_inspect_error_never_leaks_observation_or_traceback(self):
        secret = "SUPER_SECRET_INSPECT_OBSERVATION_9d41"
        tampered = copy.deepcopy(self.review)
        tampered["shots"][0]["frame_reads"][0]["observation"] = secret
        tampered["reference_frame_review_sha256"] = "0" * 64
        self.review_path().write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        response, stderr = self.call_process("inspect_reference_frame_review", **self.params())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "bridge_error")
        self.assertNotIn(secret, response["error"]["message"])
        self.assertNotIn(secret, stderr)
        self.assertNotIn("Traceback", stderr)


class SourceColorExecutionDispatchTests(unittest.TestCase):
    def test_exact_fields_forward_to_backend_without_mutation_in_test(self):
        import types
        backend = types.ModuleType("scripts.openmontage_source_color_execution")
        backend.run_source_color_execution = mock.AsyncMock(return_value={"status": "native_readback_verified_pending_visual_review"})
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            args = {"workspace_root": directory, "plan_path": str(workspace / "plan.json"),
                    "plan_sha256": "a" * 64, "prepared_receipt_path": str(workspace / "prepared.json")}
            with mock.patch.dict(sys.modules, {backend.__name__: backend}):
                result = bridge_module._command({"command": "execute_openmontage_source_color", "params": args})
                self.assertEqual(result["status"], "native_readback_verified_pending_visual_review")
                backend.run_source_color_execution.assert_awaited_once_with(
                    workspace, args["plan_path"], args["plan_sha256"], args["prepared_receipt_path"])
                for extra in ("run_root", "drx_path", "profile", "target", "approved"):
                    with self.assertRaises(bridge_module.BlueprintError):
                        bridge_module._command({"command": "execute_openmontage_source_color", "params": dict(args, **{extra: "forbidden"})})
                for missing in ("plan_path", "plan_sha256", "prepared_receipt_path"):
                    invalid = dict(args)
                    invalid.pop(missing)
                    with self.assertRaises(bridge_module.BlueprintError):
                        bridge_module._command({"command": "execute_openmontage_source_color", "params": invalid})
                self.assertEqual(backend.run_source_color_execution.await_count, 1)

    def test_capabilities_exposes_execution(self):
        self.assertIn("execute_openmontage_source_color", bridge_module._command({"command": "capabilities"})["commands"])


if __name__ == "__main__":
    unittest.main()
