import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import macos_app_bridge as bridge
from scripts import openmontage_audio as audio


class OpenMontageMusicApplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        self.job = self.workspace / "work/openmontage-app-test"
        music = self.job / "music-test"
        music.mkdir(parents=True)
        self.wav = music / "Soundtrack.wav"
        self.wav.write_bytes(b"fixture")
        self.music_path = music / "operation.json"
        self.music = {"job_id": self.job.name, "plan_sha256": "sha", "status": "soundtrack_ready_for_listening",
            "receipt_path": str(self.music_path), "soundtrack_path": str(self.wav),
            "technical_probe": {"size_bytes": 7, "sample_rate": 48000, "channels": 2, "duration_seconds": 15.015},
            "duration_seconds": 15.015,
            "timeline_rate": {"numerator": 60000, "denominator": 1001, "frames": 900}}
        self.music_path.write_text(json.dumps(self.music))
        (self.job / "music-current.json").write_text(json.dumps(self.music))
        self.receipt = {"project": {"id": "project", "name": "Test"},
            "source_timeline": {"id": "source", "name": "Original"},
            "working_timeline": {"id": "working", "name": "Duplicate"}, "timeline_fps": 59.94,
            "timeline_items": [{"start": 216000, "end": 216900}]}
        self.current = {"id": "working", "start_frame": 216000, "end_frame": 216900}
        self.geometry = [{"transform": {"RotationAngle": 0}, "crop": {}}]
        self.checked = {"candidates": [{"picture_repair": {
            "transform_after": {"RotationAngle": 0}, "crop_after": {}}}]}
        self.tracks = [{"index": 1, "items": []}]
        self.item = {"id": "audio-item", "name": "Soundtrack.wav", "start": 216000, "end": 216900, "duration": 900}
        self.properties = {"File Path": str(self.wav), "FPS": "59.94", "Frames": "900"}
        self.calls = []
        self.overrides = {}
        self.make_backup = True

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action in self.overrides:
            value = self.overrides[action]
            if isinstance(value, Exception):
                raise value
            return copy.deepcopy(value)
        if action == "get_track_count":
            return {"count": len(self.tracks)}
        if action == "get_items":
            return {"items": copy.deepcopy(self.tracks[params["index"] - 1]["items"])}
        if action == "export_project" and self.make_backup:
            Path(params["path"]).write_bytes(b"recoverable fixture")
        if action == "safe_import_media":
            return {"success": True, "imported": 1, "clips": [{"id": "audio-media"}]}
        if action == "get_clip_property":
            return {"properties": self.properties}
        if action == "add_track":
            self.tracks.append({"index": params["options"]["index"], "items": []})
        if action == "get_track_sub_type":
            return {"sub_type": "stereo"}
        if action == "get_track_enabled":
            return {"enabled": True}
        if action == "get_track_locked":
            return {"locked": False}
        if action == "append_to_timeline":
            self.tracks[-1]["items"] = [copy.deepcopy(self.item)]
            return {"success": True, "count": 1, "items": [{"timeline_item_id": "audio-item"}],
                "verified_operation": {"verification_status": "readback_verified"}}
        if action == "get_unique_id":
            return {"id": "audio-item"}
        if action in {"get_source_start_frame", "get_source_end_frame"}:
            return {"frame": 0 if action == "get_source_start_frame" else 899}
        if action in {"get_source_start_time", "get_source_end_time"}:
            return {"time": 0.0 if action == "get_source_start_time" else self.music["technical_probe"]["duration_seconds"]}
        if action == "probe_timeline_structure":
            return {"tracks": {"audio": {"tracks": [{"items": []}, {"items": [{"media_pool_item_id": "audio-media",
                "timeline_item_id": "audio-item", "source_start": 0, "source_end": 900}]}]}}}
        return {"success": True}

    async def apply(self, *, geometry=None, snapshots=None):
        with (patch.object(audio, "checked_picture", return_value=self.checked),
              patch.object(audio, "inspect_live", new=AsyncMock(return_value=(self.current, ["candidate"], geometry or self.geometry))),
              patch.object(audio, "source_snapshot", new=AsyncMock(side_effect=snapshots or [{"source": "unchanged"}] * 2))):
            return await audio.apply_prepared_music(self.call, self.job, self.receipt, "sha", str(self.music_path))

    def action_count(self, action):
        return sum(row[1] == action for row in self.calls)

    async def test_exact_prepared_audio_appended_once_without_finishing_film(self):
        result = await self.apply()
        self.assertEqual(result["status"], "soundtrack_applied_pending_listening_render")
        self.assertFalse(result["final_film"])
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertTrue(result["original_unchanged"])
        self.assertTrue(Path(result["project_backup"]).is_file())
        request = next(row[2] for row in self.calls if row[1] == "append_to_timeline")["clip_infos"][0]
        self.assertEqual(request, {"media_pool_item_id": "audio-media", "start_frame": 0, "end_frame": 900,
            "record_frame": 0, "track_index": 2, "media_type": 2})
        self.assertEqual(self.wav.read_bytes(), b"fixture")
        self.assertEqual(audio.applied_music_state(self.job, "sha")["music_apply_status"], result["status"])
        with self.assertRaisesRegex(ValueError, "already attempted"):
            await self.apply()
        self.assertEqual(self.action_count("append_to_timeline"), 1)

    async def test_existing_audio_is_preserved_before_any_import(self):
        self.tracks[0]["items"] = [{"id": "source-audio"}]
        with self.assertRaisesRegex(ValueError, "existing timeline audio"):
            await self.apply()
        self.assertEqual(self.action_count("safe_import_media"), 0)
        self.assertFalse((self.job / "music-apply-attempt.json").exists())

    async def test_technical_color_child_rejects_parent_music_before_live_access(self):
        self.receipt["source_color_variant"] = {
            "parent_job_id": "openmontage-app-parent",
            "operation_receipt_path": str(self.job / "source-color-operation.json"),
        }
        parent_music = {**self.music, "job_id": "openmontage-app-parent"}
        self.music_path.write_text(json.dumps(parent_music))
        (self.job / "music-current.json").write_text(json.dumps(parent_music))
        with self.assertRaises(ValueError):
            await self.apply()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.job / "music-apply-attempt.json").exists())

    async def test_technical_color_child_rejects_old_selected_receipt_before_live_access(self):
        self.receipt["source_color_variant"] = {
            "parent_job_id": "openmontage-app-parent",
            "operation_receipt_path": str(self.job / "source-color-operation.json"),
        }
        old = self.job.parent / "openmontage-app-parent/music/operation.json"
        with self.assertRaisesRegex(ValueError, "selected soundtrack changed"):
            await audio.apply_prepared_music(self.call, self.job, self.receipt, "sha", str(old))
        self.assertEqual(self.calls, [])
        self.assertFalse((self.job / "music-apply-attempt.json").exists())

    async def test_exported_picture_rejects_stale_prepared_music_before_any_live_call(self):
        pointer = self.job / "final-current.json"
        pointer.write_text('{"status":"completed"}')
        before = {path: path.read_bytes() for path in (pointer, self.music_path, self.wav)}
        with self.assertRaisesRegex(ValueError, "new music version"):
            await self.apply()
        self.assertEqual(self.calls, [])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertFalse((self.job / "music-apply-attempt.json").exists())

    async def test_resolve21_audio_only_wav_can_have_empty_video_frame_count(self):
        self.properties["Frames"] = ""
        result = await self.apply()
        self.assertEqual(result["source_end_frame"], 900)
        self.assertEqual(result["timeline_item"]["duration"], 900)
        self.assertEqual(result["media_properties"]["Frames"], "")

    async def test_changed_geometry_or_stale_music_never_mutates(self):
        with self.assertRaisesRegex(ValueError, "geometry changed"):
            await self.apply(geometry=[{"transform": {}, "crop": {}}])
        with self.assertRaisesRegex(ValueError, "soundtrack changed"):
            await audio.apply_prepared_music(self.call, self.job, self.receipt, "sha", "/old/operation.json")
        self.assertEqual(self.action_count("export_project"), 0)
        self.assertFalse((self.job / "music-apply-attempt.json").exists())

    async def test_missing_backup_stops_before_media_import_and_is_nonrepeatable(self):
        self.make_backup = False
        with self.assertRaisesRegex(ValueError, "backup|export is missing"):
            await self.apply()
        self.assertEqual(self.action_count("safe_import_media"), 0)
        state = audio.applied_music_state(self.job, "sha")
        self.assertEqual(state["music_apply_status"], "failed_requires_inspection")

    async def test_wrong_imported_source_frame_units_never_appends(self):
        self.properties["FPS"] = "24"
        with self.assertRaisesRegex(ValueError, "source-frame"):
            await self.apply()
        self.assertEqual(self.action_count("add_track"), 0)
        self.assertEqual(self.action_count("append_to_timeline"), 0)

    async def test_uncertain_append_is_not_retried_or_rolled_back(self):
        self.overrides["append_to_timeline"] = ValueError("response lost")
        with self.assertRaisesRegex(ValueError, "response lost"):
            await self.apply()
        with self.assertRaisesRegex(ValueError, "already attempted"):
            await self.apply()
        self.assertEqual(self.action_count("append_to_timeline"), 1)
        self.assertEqual(self.action_count("delete_clips"), 0)

    async def test_wrong_actual_range_is_not_success(self):
        self.overrides["get_source_end_time"] = {"time": 15.015 - 1 / 48000}
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.apply()
        self.assertEqual(audio.applied_music_state(self.job, "sha")["music_apply_status"], "failed_requires_inspection")

    async def test_one_extra_audio_sample_is_also_rejected(self):
        self.overrides["get_source_end_time"] = {"time": 15.015 + 1 / 48000}
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.apply()
        value = json.loads((self.job / "music-apply-attempt.json").read_text())
        self.assertEqual(value["native_audio_readback"]["source_end_seconds"], 15.015 + 1 / 48000)
        self.assertEqual(value["status"], "failed_requires_inspection")

    async def test_real_899_frame_wav_uses_sample_time_not_native_frame_plus_one(self):
        self.music["timeline_rate"]["frames"] = 899
        self.music["duration_seconds"] = 899 * 1001 / 60000
        self.music["technical_probe"]["duration_seconds"] = 14.998313
        self.music_path.write_text(json.dumps(self.music))
        (self.job / "music-current.json").write_text(json.dumps(self.music))
        self.receipt["timeline_items"][0]["end"] = 216899
        self.current["end_frame"] = 216899
        self.item.update(end=216899, duration=899)
        self.properties["Frames"] = ""
        self.overrides["get_source_end_frame"] = {"frame": 897}
        self.overrides["get_source_end_time"] = {"time": 14.9983125}
        self.overrides["probe_timeline_structure"] = {"tracks": {"audio": {"tracks": [{"items": []}, {
            "items": [{"media_pool_item_id": "audio-media", "timeline_item_id": "audio-item",
                       "source_start": 0, "source_end": 899}]}]}}}
        result = await self.apply()
        self.assertEqual(result["source_end_frame"], 899)
        self.assertEqual(result["source_end_native"], 897)
        self.assertEqual(result["source_range_verification"], "native_audio_sample_time")
        self.assertEqual(self.action_count("append_to_timeline"), 1)

    async def test_wrong_record_range_is_rejected(self):
        self.item["end"] -= 1
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.apply()
        self.assertEqual(self.action_count("append_to_timeline"), 1)

    async def test_nonzero_audio_sample_start_is_not_success(self):
        self.overrides["get_source_start_time"] = {"time": 1 / 48000}
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.apply()

    async def test_nonfinite_audio_source_time_is_not_success(self):
        self.overrides["get_source_end_time"] = {"time": float("nan")}
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.apply()
        self.assertEqual(audio.applied_music_state(self.job, "sha")["music_apply_status"], "failed_requires_inspection")
        self.assertIn("nan", json.loads((self.job / "music-apply-attempt.json").read_text())["invalid_audio_source_times"])

    async def test_unverified_append_cannot_become_applied(self):
        self.overrides["append_to_timeline"] = {"count": 1, "verified_operation": {"verification_status": "api_success_unverified"}}
        with self.assertRaisesRegex(ValueError, "did not verify"):
            await self.apply()
        self.assertEqual(audio.applied_music_state(self.job, "sha")["music_apply_status"], "failed_requires_inspection")

    async def test_disabled_or_mono_track_never_appends(self):
        self.overrides["get_track_sub_type"] = {"sub_type": "mono"}
        with self.assertRaisesRegex(ValueError, "stereo track"):
            await self.apply()
        self.assertEqual(self.action_count("append_to_timeline"), 0)

    async def test_changed_original_and_cross_job_readback_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "original timeline changed"):
            await self.apply(snapshots=[{"original": 1}, {"original": 2}])
        with self.assertRaisesRegex(ValueError, "another job"):
            audio.applied_music_state(self.job, "different")
        pointer = self.job / "music-apply-attempt.json"
        value = json.loads(pointer.read_text())
        value["status"] = "soundtrack_applied_pending_listening_render"
        pointer.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            audio.applied_music_state(self.job, "sha")

    async def test_original_snapshot_uses_actual_ids_and_restores_duplicate(self):
        selected = "working"
        async def read(tool, action, params=None):
            nonlocal selected
            if action == "list":
                return {"timelines": [{"id": "source", "name": "Original", "index": 4},
                    {"id": "working", "name": "Duplicate", "index": 7}]}
            if action == "set_current":
                selected = {4: "source", 7: "working"}[params["index"]]
            if action == "get_current":
                return {"id": selected}
            if action == "probe_timeline_structure":
                self.assertEqual(selected, "source")
                return {"source": "snapshot"}
            return {"success": True}
        self.assertEqual(await audio.source_snapshot(read, self.receipt), {"source": "snapshot"})
        self.assertEqual(selected, "working")

    async def test_fixed_bridge_command_rejects_arbitrary_audio_mutations(self):
        params = {"workspace_root": str(self.workspace), "plan_path": str(self.job / "assembly-plan.json"),
            "plan_sha256": "sha", "music_receipt_path": str(self.music_path)}
        with patch.object(audio, "apply_music", new=AsyncMock(return_value={"status": "applied"})) as apply:
            self.assertEqual(bridge._command({"command": "apply_openmontage_music", "params": params}), {"status": "applied"})
            with self.assertRaisesRegex(bridge.BlueprintError, "only"):
                bridge._command({"command": "apply_openmontage_music", "params": {**params, "audio_properties": {}}})
            self.assertEqual(apply.await_count, 1)
