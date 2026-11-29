import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import macos_app_bridge as bridge
from scripts import openmontage_rhythm as rhythm
from scripts.openmontage_resolve import _canonical_sha256, plan_sha256


def documents(boundaries=(2.4, 4.8, 7.2)):
    scenes, assets, cuts = [], [], []
    start = 0
    for index, end in enumerate(boundaries):
        scene, asset = f"s{index}", f"a{index}"
        scenes.append({"id": scene, "start_seconds": start, "end_seconds": end})
        assets.append({"id": asset, "scene_id": scene, "source_in_seconds": 10,
            "source_out_seconds": 15, "retrieval_evidence": {"conflicts": [{"detail": "retained"}]}})
        cuts.append({"source": asset, "in_seconds": 10, "out_seconds": 10 + end - start,
            "reason": "original reason", "transition_in": "cut", "transition_out": "cut"})
        start = end
    return {"brief": {"title": "Original", "target_duration_seconds": boundaries[-1]},
        "scene_plan": {"scenes": scenes}, "asset_manifest": {"assets": assets},
        "edit_decisions": {"cuts": cuts}}


def profile(values=(-30, -30, -18, -18, -18, -30, -30, -30, -30)):
    return [{"time_seconds": index, "loudness_lufs": value} for index, value in enumerate(values)]


class EnergyTimingTests(unittest.TestCase):
    def test_retime_is_deterministic_separate_and_keeps_source_evidence(self):
        original = documents()
        before = copy.deepcopy(original)
        revised, changes = rhythm.retime_documents(original, profile(), 0)
        self.assertEqual((revised, changes), rhythm.retime_documents(original, profile(), 0))
        self.assertEqual(original, before)
        self.assertEqual(revised["asset_manifest"], before["asset_manifest"])
        self.assertEqual([c["source"] for c in revised["edit_decisions"]["cuts"]], ["a0", "a1", "a2"])
        self.assertTrue(changes)
        cursor = 0
        for scene, cut, old in zip(revised["scene_plan"]["scenes"], revised["edit_decisions"]["cuts"],
                                   original["scene_plan"]["scenes"]):
            self.assertEqual(scene["start_seconds"], cursor)
            self.assertAlmostEqual(cut["out_seconds"] - cut["in_seconds"], scene["end_seconds"] - cursor)
            self.assertEqual(cut["in_seconds"], 10)
            self.assertLessEqual(cut["out_seconds"], 15)
            self.assertGreaterEqual(scene["end_seconds"] - cursor, rhythm.MIN_HOLD)
            self.assertLessEqual(abs(scene["end_seconds"] - old["end_seconds"]), rhythm.MAX_SHIFT)
            cursor = scene["end_seconds"]
        self.assertEqual(cursor, 7.2)
        self.assertEqual(revised["edit_decisions"]["metadata"]["energy_rhythm"]["audio_review"], "audio_not_reviewed")

    def test_declared_minimum_is_preserved_not_rewritten_to_half_second(self):
        original = documents()
        original["scene_plan"]["metadata"] = {"slots": [
            {"id": "s0", "min_duration": 2.2, "target_hold_seconds": 2.4},
            {"id": "s1", "min_duration": 2, "target_hold_seconds": 2.4}]}
        revised, changes = rhythm.retime_documents(original, profile(), 0)
        self.assertEqual(revised["scene_plan"]["scenes"][0]["end_seconds"], 2.4)
        self.assertEqual(changes[0]["boundary_index"], 2)
        slots = revised["scene_plan"]["metadata"]["slots"]
        self.assertEqual([s["min_duration"] for s in slots], [2.2, 2])
        self.assertAlmostEqual(slots[1]["target_hold_seconds"], 2.6)

    def test_locked_minimums_do_not_create_a_fake_variant(self):
        original = documents((2.5, 5, 7.5))
        original["scene_plan"]["metadata"] = {"slots": [
            {"id": f"s{i}", "min_duration": 2.5} for i in range(3)]}
        with self.assertRaisesRegex(ValueError, "original pacing"):
            rhythm.retime_documents(original, profile(), 0)

    def test_source_extension_and_adjacent_hold_limit_are_solved_together(self):
        original = documents((2.4, 3.4, 5))
        original["asset_manifest"]["assets"][1]["source_out_seconds"] = 11
        revised, _ = rhythm.retime_documents(original, profile((-30, -30, -26, -14, -14, -14)), 0)
        holds = [s["end_seconds"] - s["start_seconds"] for s in revised["scene_plan"]["scenes"]]
        self.assertGreaterEqual(min(holds), 0.5)
        self.assertLessEqual(holds[1], 1)
        self.assertAlmostEqual(sum(holds), 5)

    def test_decimal_source_edge_does_not_round_out_of_reviewed_range(self):
        original = documents((0.9, 1.5))
        original["asset_manifest"]["assets"][0]["source_out_seconds"] = 11
        revised, _ = rhythm.retime_documents(original, profile((-30, -18, -18)), 0)
        self.assertEqual(revised["edit_decisions"]["cuts"][0]["out_seconds"], 11)
        self.assertEqual(revised["edit_decisions"]["cuts"][1]["out_seconds"], 10.5)

    def test_manual_offset_maps_source_energy_to_picture_seconds(self):
        self.assertEqual(rhythm.energy_changes(profile(), 1.25, 5), {0.75: 12, 3.75: 12})
        for offset, duration in [(float("nan"), 5), (-1, 5), (0, float("inf")), (0, 0)]:
            with self.subTest(offset=offset, duration=duration), self.assertRaises(ValueError):
                rhythm.energy_changes(profile(), offset, duration)

    def test_sparse_silence_or_flat_energy_is_not_a_beat(self):
        self.assertEqual(rhythm.energy_changes([
            {"time_seconds": 0, "loudness_lufs": -30},
            {"time_seconds": 5, "loudness_lufs": -18}], 0, 10), {})
        self.assertEqual(rhythm.energy_changes(profile((-120, -18, -18)), 0, 3), {})
        with self.assertRaisesRegex(ValueError, "original pacing"):
            rhythm.retime_documents(documents(), profile((-30,) * 9), 0)
        with self.assertRaisesRegex(ValueError, "original pacing"):
            rhythm.retime_documents(documents(), profile((-30, -18, -18, -18)), 0)

    def test_malformed_energy_is_rejected(self):
        for rows in [profile((float("nan"), -20)), profile((-30, float("inf"))),
                     [{"time_seconds": True, "loudness_lufs": -20}],
                     [{"time_seconds": -1, "loudness_lufs": -20}],
                     list(reversed(profile())), profile() + [profile()[0]]]:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "finite and time ordered"):
                rhythm.energy_changes(rows, 0, 10)

    def test_reference_speed_transition_and_noncontiguous_cuts_are_not_retimed(self):
        for mutation in [lambda d: d["brief"].update(reference_material="reference.mp4"),
                         lambda d: d["brief"].update(metadata={"mac_reference": {"id": "ref"}}),
                         lambda d: d["edit_decisions"]["cuts"][0].update(speed=2),
                         lambda d: d["edit_decisions"]["cuts"][0].update(transition_out="dissolve"),
                         lambda d: d["scene_plan"]["scenes"][1].update(start_seconds=2.5),
                         lambda d: d["brief"].update(target_duration_seconds=8),
                         lambda d: d["scene_plan"].update(metadata={"slots": [{"id": "s0", "min_duration": float("nan")}]})]:
            original = documents()
            mutation(original)
            before = copy.deepcopy(original)
            with self.assertRaises(ValueError):
                rhythm.retime_documents(original, profile(), 0)
            self.assertEqual(original, before)

    def test_current_idea_documents_pass_real_upstream_schemas_after_retime(self):
        workspace = Path(__file__).resolve().parents[1]
        source = workspace / "work/openmontage-app-381d0a3eff864900b5d0d5d41d59278c"
        if not source.is_dir():
            self.skipTest("local accepted idea fixture unavailable")
        original = {name: json.loads((source / (name + ".json")).read_text()) for name in rhythm.ARTIFACTS}
        rhythm.validate_documents(workspace, original)
        revised, changes = rhythm.retime_documents(original,
            profile((-30, -30, -30, -30, -16, -16, -16, -24, -24, -24, -24, -12, -12, -12, -12, -12)), 0)
        rhythm.validate_documents(workspace, revised)
        self.assertEqual(changes, [{"boundary_index": 1, "old_seconds": 4.5, "new_seconds": 4,
            "energy_step_lufs": 14}])
        self.assertEqual(revised["asset_manifest"], original["asset_manifest"])


class RhythmPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.job = self.root / "work/openmontage-app-original"
        self.job.mkdir(parents=True)
        self.new_job = self.root / "work/openmontage-app-new"
        self.new_job.mkdir()
        self.documents = documents()
        for name, value in self.documents.items():
            (self.job / (name + ".json")).write_text(json.dumps(value))
        self.plan = {"edit_decisions_sha256": _canonical_sha256(self.documents["edit_decisions"])}
        self.music_path = self.job / "music-test/operation.json"
        self.music_path.parent.mkdir()
        self.music = {"source_path": str(self.root / "owned.wav"), "offset_seconds": 1,
            "options": {"loop": False, "start_mode": "best_window", "offset_seconds": 0,
                "fade_in_seconds": 0.1, "fade_out_seconds": 0.2, "target_lufs": -18}}
        self.save_music()
        (self.music_path.parent / "upstream-energy.json").write_text(json.dumps({
            "energy_profile": profile((-30, -30, -30, -18, -18, -18, -30, -30, -30, -30))}))
        self.prepare = Mock(return_value={"plan_path": str(self.new_job / "assembly-plan.json"),
            "plan_sha256": "newsha", "status": "assembly_plan_ready"})

    def save_music(self):
        self.music_path.write_text(json.dumps(self.music))

    def call(self, **kwargs):
        with (patch.object(rhythm, "load_job", return_value=(self.job, self.plan, kwargs.get("receipt", {}))),
              patch.object(rhythm, "checked_picture", return_value=kwargs.get("picture", {})),
              patch.object(rhythm, "music_state", return_value={"music_receipt_path": kwargs.get("music_path", str(self.music_path))}),
              patch.object(rhythm, "validate_documents") as validate):
            result = rhythm.prepare_energy_rhythm(self.root, str(self.job / "assembly-plan.json"),
                "originalsha", str(self.music_path), self.prepare)
        return result, validate

    def test_preparation_uses_full_existing_gate_and_no_approval_audio_or_frames_are_copied(self):
        before = {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()}
        result, validate = self.call()
        self.assertEqual(validate.call_count, 2)
        params = self.prepare.call_args.args[0]
        self.assertEqual(set(params), {"workspace_root", "project_json"})
        proposed = json.loads(params["project_json"])
        self.assertEqual(set(proposed), set(rhythm.ARTIFACTS))
        self.assertEqual(proposed["asset_manifest"], self.documents["asset_manifest"])
        marker = json.loads((self.new_job / "energy-rhythm.json").read_text())
        self.assertEqual(result["status"], "assembly_plan_ready")
        self.assertEqual(marker["source_plan_sha256"], "originalsha")
        self.assertEqual(marker["music_request"]["offset_seconds"], 1)
        self.assertFalse(marker["final_film"])
        self.assertEqual(marker["audio_review"], "audio_not_reviewed")
        self.assertEqual(list(self.new_job.iterdir()), [self.new_job / "energy-rhythm.json"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()})
        self.assertEqual(rhythm.rhythm_state(self.new_job, "newsha")["rhythm_music_request"], marker["music_request"])

    def test_reference_variant_missing_picture_existing_import_and_stale_music_stop_before_prepare(self):
        for kwargs in [{"receipt": {"style_variant": True}}, {"picture": None}, {"music_path": "stale"}]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.call(**kwargs)
        self.plan["reference_style_binding"] = {"id": "reference"}
        with self.assertRaises(ValueError):
            self.call()
        self.plan.pop("reference_style_binding")
        (self.job / "music-apply-attempt.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "before music import"):
            self.call()
        self.prepare.assert_not_called()
        self.assertEqual(list(self.new_job.iterdir()), [])

    def test_effect_rhythm_rejects_before_reading_missing_documents_or_creating_job(self):
        for method in (rhythm.prepare_energy_rhythm, rhythm.prepare_beat_rhythm):
            with self.subTest(method=method.__name__), patch.object(rhythm, "load_job",
                    return_value=(self.job, self.plan, {"effects_variant": {"effects": [{"after_cut": 1}]}})), \
                    patch.object(rhythm, "checked_picture") as checked:
                with self.assertRaisesRegex(ValueError, "retiming effects.*parent"):
                    method(self.root, str(self.job / "assembly-plan.json"), "sha", "missing-music", self.prepare)
                checked.assert_not_called()
        self.prepare.assert_not_called()
        self.assertEqual(list(self.new_job.iterdir()), [])

    def test_loop_and_changed_original_cuts_stop_before_prepare(self):
        self.music["options"]["loop"] = True
        self.save_music()
        with self.assertRaisesRegex(ValueError, "looped"):
            self.call()
        self.music["options"]["loop"] = False
        self.save_music()
        self.plan["edit_decisions_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "decisions changed"):
            self.call()
        self.prepare.assert_not_called()

    def test_full_preparation_failure_does_not_publish_rhythm_or_touch_original(self):
        self.prepare.side_effect = ValueError("current database/source gate failed")
        before = {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()}
        with self.assertRaisesRegex(ValueError, "database/source gate"):
            self.call()
        self.assertFalse((self.new_job / "energy-rhythm.json").exists())
        self.assertEqual(before, {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()})

    def test_canonical_job_load_failure_is_not_bypassed(self):
        with patch.object(rhythm, "load_job", side_effect=ValueError("stale approved plan")):
            with self.assertRaisesRegex(ValueError, "stale approved plan"):
                rhythm.prepare_energy_rhythm(self.root, "plan", "sha", "music", self.prepare)
        self.prepare.assert_not_called()

    def test_marker_readback_is_optional_but_cross_job_plan_or_link_is_rejected(self):
        self.assertEqual(rhythm.rhythm_state(self.new_job, "newsha"), {})
        self.call()
        with self.assertRaisesRegex(ValueError, "another prepared job"):
            rhythm.rhythm_state(self.new_job, "oldsha")
        marker_path = self.new_job / "energy-rhythm.json"
        marker = json.loads(marker_path.read_text())
        marker["job_id"] = "other"
        marker_path.write_text(json.dumps(marker))
        with self.assertRaises(ValueError):
            rhythm.rhythm_state(self.new_job, "newsha")
        real = self.root / "marker.json"
        marker_path.rename(real)
        marker_path.symlink_to(real)
        with self.assertRaises(ValueError):
            rhythm.rhythm_state(self.new_job, "newsha")

    def test_closed_app_command_reuses_existing_prepare_not_live_execution(self):
        params = {"workspace_root": str(self.root), "plan_path": "plan", "plan_sha256": "sha", "music_receipt_path": "music"}
        def prepare(workspace, path, sha, music, callback):
            self.assertEqual((workspace, path, sha, music), (self.root, "plan", "sha", "music"))
            return callback({"workspace_root": str(workspace), "project_json": "full documents"})
        with (patch.object(rhythm, "prepare_energy_rhythm", side_effect=prepare) as call,
              patch.object(bridge, "_prepare_openmontage_edit_command", return_value={"status": "prepared"}) as original_gate):
            self.assertEqual(bridge._command({"command": "prepare_openmontage_energy_rhythm", "params": params}), {"status": "prepared"})
            for invalid in [{**params, "execute": True}, {k: v for k, v in params.items() if k != "music_receipt_path"}]:
                with self.assertRaises(bridge.BlueprintError):
                    bridge._command({"command": "prepare_openmontage_energy_rhythm", "params": invalid})
            call.assert_called_once()
            original_gate.assert_called_once_with({"workspace_root": str(self.root), "project_json": "full documents"}, self.root)

    def test_listing_new_variant_keeps_execution_and_picture_pending(self):
        result, _ = self.call()
        plan = {"format": "openmontage-resolve-assembly-1", "shots": [{"source": "local"}],
            "duration_seconds": 7.2, "deferred_components": [], "semantic_confirmation_required": False}
        plan["plan_sha256"] = plan_sha256(plan)
        (self.new_job / "assembly-plan.json").write_text(json.dumps(plan))
        marker_path = self.new_job / "energy-rhythm.json"
        marker = result["rhythm_variant"]
        marker["plan_sha256"] = plan["plan_sha256"]
        marker_path.write_text(json.dumps(marker))
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.root)}, self.root)["jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["status"], "assembly_plan_ready")
        self.assertIn("rhythm_music_request", jobs[0])
        for key in ["picture_check_status", "music_status", "final_status", "resolve_receipt"]:
            self.assertNotIn(key, jobs[0])
