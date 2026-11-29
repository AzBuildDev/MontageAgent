"""History recovery preserves decisions, not live approvals or old evidence."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import montage_history as history
from scripts import macos_app_bridge as bridge
from scripts.openmontage_resolve import _canonical_sha256, plan_sha256
from tests import test_openmontage_resolve as fixture


class MontageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.OpenMontageResolveTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.workspace = (self.fixture.root / "new workspace").resolve()
        self.archive = self.workspace / "migration-history/migration-test"
        self.job_id = "openmontage-app-original"
        self.project = self.archive / "work" / self.job_id
        self.plan = self.fixture.build()
        self.manifest = deepcopy(self.fixture.manifest)
        self.manifest["assets"][0].update(generation_summary="Original story choice", license="user_owned")
        self.edit = deepcopy(self.fixture.edit)
        self.write(self.project / "assembly-plan.json", self.plan)
        self.write(self.project / "asset_manifest.json", self.manifest)
        self.write(self.project / "edit_decisions.json", self.edit)
        self.write(self.project / "final-review-current.json", {"status": "completed", "final_film": True})
        self.write(self.workspace / "semantic_databases/native-video-retrieval-v2-active.json",
                   json.loads(self.fixture.pointer.read_text()))
        self.policy = {"format": "mac-semantic-acceptance-1", "mode": "accept_existing_prefer_qwen4b",
                       "authorization_note": "Existing user development decision"}
        self.write(self.workspace / "config/semantic-acceptance.json", self.policy)
        self.current = deepcopy(self.manifest["assets"][0])
        for key in ("id", "scene_id", "generation_summary", "license"):
            self.current.pop(key)
        new_source = self.fixture.root / "relocated media/clip.mp4"
        new_source.parent.mkdir()
        new_source.write_bytes(self.fixture.source.read_bytes())
        self.current["path"] = str(new_source)
        self.selection = {"status": "accepted_qwen4b", "selected_model": "Qwen/4B", "new_inference": False}
        self.current["retrieval_evidence"] = {"database_sha256": self.fixture.database_sha,
            "editing_authorized": False, "conflicts": self.manifest["assets"][0]["retrieval_evidence"]["conflicts"],
            "semantic_selection": self.selection}
        self.status = {"source_workspace": str(self.fixture.root / "old workspace")}
        self.addCleanup(patch.stopall)
        patch.object(history, "archive_root", return_value=(self.archive, self.status)).start()
        self.choices = patch.object(history, "reference_choice_candidates",
            return_value={self.current["retrieval_candidate_id"]: self.current}).start()

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def row(self):
        return history.list_history(self.workspace)["projects"][0]

    def recover(self):
        return history.recovery_packet(self.workspace, self.job_id, self.row()["revision"])

    def build_patches(self):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch("scripts.openmontage_resolve.validate_retrieval_v2_database_readonly", return_value=self.fixture.validation))
        stack.enter_context(patch("scripts.openmontage_resolve.build_material_inventory", return_value=self.fixture.inventory))
        stack.enter_context(patch("scripts.openmontage_resolve._current_conflicts", return_value=self.current["retrieval_evidence"]["conflicts"]))
        stack.enter_context(patch("scripts.openmontage_resolve.segment_semantics", return_value=self.selection))
        return stack

    def test_nonmigration_has_no_history(self):
        with patch.object(history, "archive_root", return_value=None):
            self.assertEqual(history.list_history(self.workspace)["projects"], [])
            with self.assertRaisesRegex(ValueError, "没有迁移历史"):
                history.recovery_packet(self.workspace, self.job_id, "unused")

    def test_history_approval_is_only_displayed_and_actual_variant_keys_detected(self):
        self.write(self.project / "resolve-receipt.json", {"effects_variant": {"effects": [1]}, "style_variant": {"framing_policy": "uniform_16_9"}})
        self.write(self.project / "music-current.json", {})
        row = self.row()
        self.assertTrue(row["historical_final_approved"])
        self.assertEqual(row["pending_components"], ["native_project", "effects", "style", "music"])
        self.assertTrue(row["can_prepare"])
        self.assertFalse((self.workspace / "work").exists())

    def test_plan_only_stays_visible_but_cannot_recover(self):
        (self.project / "asset_manifest.json").unlink()
        row = self.row()
        self.assertFalse(row["can_prepare"])
        self.assertIn("asset_manifest", row["blocker"])
        with self.assertRaisesRegex(ValueError, "缺少原创作文件"):
            self.recover()

    def test_old_derivative_recovers_exact_archived_parent_packet_without_mutating_it(self):
        child = self.archive / "work/openmontage-app-child"
        self.write(child / "assembly-plan.json", self.plan)
        self.write(child / "resolve-receipt.json", {"openmontage_plan_sha256": self.plan["plan_sha256"],
            "effects_variant": {"parent_job_id": self.job_id}})
        before = {path: path.read_bytes() for path in self.archive.rglob("*.json")}
        _, plan, documents = history.read_project(self.archive, child.name)
        self.assertEqual(plan, self.plan)
        self.assertEqual(documents["asset_manifest"], self.manifest)
        self.assertEqual(documents["edit_decisions"], self.edit)
        self.assertEqual(before, {path: path.read_bytes() for path in self.archive.rglob("*.json")})
        packet, _, _, _ = history.recovery_packet(self.workspace, child.name, history.project_revision(plan, documents))
        self.assertFalse(packet[2]["human_approved"])

    def test_derivative_cannot_inherit_partial_missing_cyclic_or_different_parent(self):
        child = self.archive / "work/openmontage-app-child"
        self.write(child / "assembly-plan.json", self.plan)
        receipt = {"openmontage_plan_sha256": self.plan["plan_sha256"], "style_variant": {"parent_job_id": self.job_id}}
        self.write(child / "resolve-receipt.json", receipt)
        self.write(child / "brief.json", {"title": "partial"})
        _, _, documents = history.read_project(self.archive, child.name)
        self.assertEqual(documents, {"brief": {"title": "partial"}})
        (child / "brief.json").unlink()
        for parent in ("openmontage-app-missing", child.name, "../../outside"):
            with self.subTest(parent=parent):
                self.write(child / "resolve-receipt.json", {**receipt, "style_variant": {"parent_job_id": parent}})
                with self.assertRaises((ValueError, OSError)):
                    history.read_project(self.archive, child.name)
        changed = {**self.plan, "duration_seconds": self.plan["duration_seconds"] + 1}
        changed["plan_sha256"] = plan_sha256(changed)
        self.write(child / "assembly-plan.json", changed)
        self.write(child / "resolve-receipt.json", {**receipt, "openmontage_plan_sha256": changed["plan_sha256"]})
        with self.assertRaisesRegex(ValueError, "完整计划不同"):
            history.read_project(self.archive, child.name)

    def test_speed_history_recovers_parent_choices_but_not_speed_or_approvals(self):
        child = self.archive / "work/openmontage-app-speed-child"
        self.write(child / "assembly-plan.json", self.plan)
        self.write(child / "resolve-receipt.json", {
            "openmontage_plan_sha256": self.plan["plan_sha256"],
            "retime_variant": {"parent_job_id": self.job_id}})
        before = {p: p.read_bytes() for p in self.archive.rglob("*.json")}
        _, plan, documents = history.read_project(self.archive, child.name)
        self.assertEqual(documents["asset_manifest"], self.manifest)
        self.assertEqual(documents["edit_decisions"], self.edit)
        rows = {row["job_id"]: row for row in history.list_history(self.workspace)["projects"]}
        row = rows[child.name]
        self.assertTrue(row["can_prepare"])
        self.assertIn("retime", row["pending_components"])
        self.assertFalse(row["can_prepare_native"])
        packet, _, _, provenance = history.recovery_packet(
            self.workspace, child.name, history.project_revision(plan, documents))
        self.assertEqual(packet[1], self.edit)
        self.assertFalse(packet[2]["human_approved"])
        self.assertFalse(provenance["native_state_restored"])
        self.assertFalse(provenance["approvals_transferred"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.archive.rglob("*.json")})

    def test_speed_parent_chain_rejects_cycles_plan_changes_and_partial_packets(self):
        child = self.archive / "work/openmontage-app-speed-child"
        intermediate = self.archive / "work/openmontage-app-speed-parent"
        for target, parent in ((child, intermediate.name), (intermediate, self.job_id)):
            self.write(target / "assembly-plan.json", self.plan)
            self.write(target / "resolve-receipt.json", {
                "openmontage_plan_sha256": self.plan["plan_sha256"],
                "retime_variant": {"parent_job_id": parent}})
        self.assertEqual(history.read_project(self.archive, child.name)[2]["edit_decisions"], self.edit)
        self.write(intermediate / "resolve-receipt.json", {
            "openmontage_plan_sha256": self.plan["plan_sha256"],
            "retime_variant": {"parent_job_id": child.name}})
        with self.assertRaisesRegex(ValueError, "循环"):
            history.read_project(self.archive, child.name)
        self.write(intermediate / "brief.json", {"title": "partial original"})
        self.assertEqual(history.read_project(self.archive, child.name)[2], {"brief": {"title": "partial original"}})
        (intermediate / "brief.json").unlink()
        changed = {**self.plan, "duration_seconds": self.plan["duration_seconds"] + 1}
        changed["plan_sha256"] = plan_sha256(changed)
        self.write(intermediate / "assembly-plan.json", changed)
        self.write(intermediate / "resolve-receipt.json", {
            "openmontage_plan_sha256": changed["plan_sha256"],
            "retime_variant": {"parent_job_id": self.job_id}})
        with self.assertRaisesRegex(ValueError, "完整计划不同"):
            history.read_project(self.archive, child.name)

    def test_verified_speed_snapshot_offers_separate_native_restore(self):
        from scripts import openmontage_native_history as native
        self.write(self.project / "resolve-receipt.json", {"retime_variant": {"curves": ["synthetic"]}})
        self.write(self.project / "final-current.json", {"native_checkpoint_path": "synthetic path"})
        with patch.object(native, "archived_checkpoint", return_value=({
                "resolve_receipt": {"retime_variant": {"curves": ["synthetic"]}}}, Path("synthetic"))) as verify:
            row = self.row()
        verify.assert_called_once_with(self.archive, Path(self.status["source_workspace"]), self.project,
            self.plan, codec_workspace=self.workspace)
        self.assertTrue(row["can_prepare"])
        self.assertTrue(row["can_prepare_native"])
        self.assertIsNone(row["native_blocker"])

    def test_ordinary_verified_snapshot_still_allows_native_restore(self):
        from scripts import openmontage_native_history as native
        self.write(self.project / "final-current.json", {"native_checkpoint_path": "synthetic path"})
        with patch.object(native, "archived_checkpoint", return_value=({"resolve_receipt": {}}, Path("synthetic"))):
            row = self.row()
        self.assertTrue(row["can_prepare_native"])
        self.assertIsNone(row["native_blocker"])

    def test_partial_creative_packet_is_not_silently_discarded(self):
        self.write(self.project / "brief.json", {"title": "Kept story"})
        self.assertFalse(self.row()["can_prepare"])
        with self.assertRaisesRegex(ValueError, "不完整"):
            self.recover()

    def test_changed_confirmation_revision_refused(self):
        revision = self.row()["revision"]
        self.manifest["assets"][0]["generation_summary"] = "Changed after confirmation"
        self.write(self.project / "asset_manifest.json", self.manifest)
        with self.assertRaisesRegex(ValueError, "确认后改变"):
            history.recovery_packet(self.workspace, self.job_id, revision)

    def test_changed_edit_even_new_revision_cannot_change_original_plan(self):
        self.edit["cuts"][0]["out_seconds"] = 4
        self.write(self.project / "edit_decisions.json", self.edit)
        with self.assertRaisesRegex(ValueError, "edit_decisions"):
            self.recover()

    def test_original_source_and_range_binding_checked(self):
        for key, value in [("candidate_id", "other:attempt:0"), ("source_sha256", "changed"), ("source_out_seconds", 4)]:
            with self.subTest(key=key):
                plan = deepcopy(self.plan)
                plan["shots"][0][key] = value
                plan["plan_sha256"] = plan_sha256(plan)
                self.write(self.project / "assembly-plan.json", plan)
                with self.assertRaisesRegex(ValueError, "源范围与计划不一致"):
                    self.recover()

    def test_current_policy_required_not_archived_approval(self):
        (self.workspace / "config/semantic-acceptance.json").unlink()
        with self.assertRaisesRegex(ValueError, "不复用旧审批"):
            self.recover()

    def test_current_missing_or_changed_candidate_refused(self):
        for candidates in [{}, {self.current["retrieval_candidate_id"]: {**self.current, "source_sha256": "changed"}}]:
            with self.subTest(candidates=candidates), patch.object(history, "reference_choice_candidates", return_value=candidates):
                with self.assertRaisesRegex(ValueError, "不在当前索引中或版本已变"):
                    self.recover()

    def test_fresh_packet_keeps_story_and_replaces_old_approval_evidence(self):
        before = {p: p.read_bytes() for p in self.project.rglob("*.json")}
        packet, documents, binding, provenance = self.recover()
        asset = packet[0]["assets"][0]
        self.assertEqual(asset["path"], self.current["path"])
        self.assertEqual(asset["generation_summary"], "Original story choice")
        self.assertEqual(asset["license"], "user_owned")
        self.assertEqual(asset["retrieval_evidence"], self.current["retrieval_evidence"])
        self.assertNotIn("human_resolution_note", asset["retrieval_evidence"])
        self.assertEqual(packet[1], self.edit)
        self.assertIsNone(documents)
        self.assertIsNone(binding)
        self.assertFalse(provenance["approvals_transferred"])
        self.assertFalse(provenance["native_state_restored"])
        for checkpoint in packet[2:]:
            self.assertEqual(checkpoint["status"], "awaiting_human")
            self.assertFalse(checkpoint["human_approved"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.project.rglob("*.json")})

    def test_unused_personal_video_requested_and_deferred_music_not_imported(self):
        extra = {**deepcopy(self.manifest["assets"][0]), "id": "unused", "retrieval_candidate_id": "other:attempt:1"}
        music = {"id": "music", "scene_id": "scene-1", "type": "audio", "path": "/old/music.mp3"}
        self.manifest["assets"].extend([extra, music])
        self.write(self.project / "asset_manifest.json", self.manifest)
        with patch.object(history, "reference_choice_candidates", return_value={
            self.current["retrieval_candidate_id"]: self.current,
            extra["retrieval_candidate_id"]: {**self.current, "retrieval_candidate_id": extra["retrieval_candidate_id"]}}) as selected:
            packet, _, _, _ = self.recover()
        self.assertIn({"candidate_id": extra["retrieval_candidate_id"]}, selected.call_args.args[1]["choices"])
        self.assertEqual(packet[0]["assets"][-1], music)

    def test_reference_cannot_be_dropped_or_changed_by_new_brief(self):
        self.plan["reference_style_binding"] = {"original": True}
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.write(self.project / "assembly-plan.json", self.plan)
        self.assertFalse(self.row()["can_prepare"])
        with self.assertRaisesRegex(ValueError, "参考绑定"):
            self.recover()

    def test_reference_uses_typed_evidence_recovery_and_existing_project_validators(self):
        binding = {"mechanical_analysis_path": str(Path(self.status["source_workspace"]) / "work/reference/mechanical.json"),
            "reference_frame_review_path": str(Path(self.status["source_workspace"]) / "work/reference/review.json"),
            "mode": "remake", "profile": "default", "target_duration_seconds": 3, "idea": "original intent"}
        self.plan["reference_style_binding"] = binding
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.write(self.project / "assembly-plan.json", self.plan)
        self.write(self.project / "brief.json", {"metadata": {"mac_reference": binding}, "reference_material": ["/external/reference.mp4"]})
        self.write(self.project / "scene_plan.json", {"scenes": []})
        rebuilt = {**binding, "mechanical_analysis_path": str(self.archive / "work/reference/mechanical.json"),
                   "reference_frame_review_path": str(self.archive / "work/reference/review.json")}
        with (patch.object(history, "restore_reference_evidence", return_value=({"reference_binding": rebuilt,
                  "brief_template": {"reference_material": ["/new/reference.mp4"]}}, {"new_visual_review": False})) as restored,
              patch("scripts.openmontage_reference.validate_reference_project") as reference_validated,
              patch.object(history, "validate_documents") as documents_validated):
            _, documents, new_binding, provenance = self.recover()
        self.assertEqual(new_binding, rebuilt)
        restored.assert_called_once_with(self.workspace, self.archive, Path(self.status["source_workspace"]),
                                        binding, ["/external/reference.mp4"])
        self.assertEqual(documents["brief"]["metadata"]["mac_reference"], rebuilt)
        self.assertEqual(documents["brief"]["reference_material"], ["/new/reference.mp4"])
        self.assertFalse(provenance["reference_evidence_recovery"]["new_visual_review"])
        reference_validated.assert_called_once()
        documents_validated.assert_called_once()

    def test_reference_validator_failure_is_not_hidden_or_downgraded(self):
        binding = {"mechanical_analysis_path": str(Path(self.status["source_workspace"]) / "work/reference/missing.json"),
                   "reference_frame_review_path": "/outside/review.json"}
        self.plan["reference_style_binding"] = binding
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.write(self.project / "assembly-plan.json", self.plan)
        self.write(self.project / "brief.json", {"metadata": {"mac_reference": binding}})
        self.write(self.project / "scene_plan.json", {"scenes": []})
        with self.assertRaisesRegex(ValueError, "不属于原工作区"):
            self.recover()
        self.assertFalse((self.workspace / "work").exists())
        self.write(self.project / "brief.json", {"metadata": {"mac_reference": {"other": True}}})
        self.write(self.project / "scene_plan.json", {"scenes": []})
        with self.assertRaisesRegex(ValueError, "参考绑定"):
            self.recover()

    def test_symlink_record_and_parent_escape_refused(self):
        path = self.project / "edit_decisions.json"
        path.unlink()
        outside = self.fixture.root / "outside.json"
        self.write(outside, self.edit)
        path.symlink_to(outside)
        self.assertFalse(self.row()["can_prepare"])
        with self.assertRaisesRegex(ValueError, "归档外"):
            self.recover()

    def test_invalid_job_path_never_read(self):
        for name in ["openmontage-app-../outside", "openmontage-app-\\outside", "unrelated"]:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "请选择"):
                history.recovery_packet(self.workspace, name, "unknown")

    def test_corrupt_project_does_not_hide_other_project(self):
        other = self.archive / "work/openmontage-app-broken/assembly-plan.json"
        self.write(other, {"format": "wrong"})
        rows = history.list_history(self.workspace)["projects"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(next(r for r in rows if r["job_id"] == self.job_id)["can_prepare"])
        self.assertFalse(next(r for r in rows if r["job_id"] != self.job_id)["can_prepare"])

    def test_nonfinite_record_and_invalid_plan_duration_not_listed_as_ready(self):
        for duration in [float("nan"), 0, -1, True]:
            with self.subTest(duration=duration):
                plan = deepcopy(self.plan)
                plan["duration_seconds"] = duration
                plan["plan_sha256"] = "invalid" if duration != duration else plan_sha256(plan)
                self.write(self.project / "assembly-plan.json", plan)
                self.assertFalse(self.row()["can_prepare"])

    def test_bridge_builds_new_task_without_old_live_receipts(self):
        with self.build_patches():
            result = bridge._recover_openmontage_history({"workspace_root": str(self.workspace),
                "job_id": self.job_id, "revision": self.row()["revision"]}, self.workspace)
        output = Path(result["plan_path"]).parent
        plan = json.loads(Path(result["plan_path"]).read_text())
        self.assertNotEqual(output, self.project)
        self.assertTrue(output.is_relative_to(self.workspace / "work"))
        self.assertTrue(result["human_confirmation_required"])
        self.assertFalse(result["semantic_confirmation_required"])
        self.assertFalse(result["editing_authorized"])
        self.assertEqual(plan["shots"][0]["source_path"], self.current["path"])
        self.assertEqual(plan["edit_decisions_sha256"], _canonical_sha256(self.edit))
        self.assertFalse((output / "final-review-current.json").exists())
        self.assertFalse((output / "resolve-receipt.json").exists())
        provenance = json.loads((output / "history-recovery.json").read_text())
        self.assertEqual(provenance["plan_sha256"], result["plan_sha256"])
        self.assertFalse(provenance["native_state_restored"])

    def test_real_plan_builder_still_rejects_changed_source_and_out_of_range(self):
        for mutate in [lambda: Path(self.current["path"]).write_bytes(b"changed media"),
                       lambda: self.current.update(source_out_seconds=3)]:
            with self.subTest(mutate=mutate), self.build_patches():
                mutate()
                with self.assertRaises(ValueError):
                    bridge._recover_openmontage_history({"workspace_root": str(self.workspace),
                        "job_id": self.job_id, "revision": self.row()["revision"]}, self.workspace)
                self.assertFalse((self.workspace / "work").exists())
            Path(self.current["path"]).write_bytes(self.fixture.source.read_bytes())

    def test_bridge_rejects_extra_parameter_before_reading_history(self):
        with patch.object(history, "recovery_packet") as recovered:
            with self.assertRaises(ValueError):
                bridge._recover_openmontage_history({"workspace_root": str(self.workspace),
                    "job_id": self.job_id, "revision": "revision", "approved": True}, self.workspace)
        recovered.assert_not_called()
