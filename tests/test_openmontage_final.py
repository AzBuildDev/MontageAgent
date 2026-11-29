import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from scripts import openmontage_audio as audio
from scripts import openmontage_preview as preview
from scripts import openmontage_native_history as native_history
from scripts import macos_app_bridge as bridge
from tests import test_openmontage_music_apply as fixtures


class OpenMontageFinalTests(unittest.IsolatedAsyncioTestCase):
    async def test_rhythm_qc_is_part_of_final_inspection_not_an_approval_and_failed_retry_discards_it(self):
        from scripts import openmontage_rhythm_qc as qc
        with patch.object(qc, "check_final", return_value={"status": "verified_sampled_timing"}) as check:
            prior = await self.render()
        self.assertEqual(check.call_count, 1)
        self.assertEqual(prior["rhythm_alignment"]["status"], "verified_sampled_timing")
        self.assertFalse(prior["final_film"])
        prior_bytes = Path(prior["receipt_path"]).read_bytes()
        with patch.object(qc, "check_final", side_effect=ValueError("timing decoder failed")):
            with self.assertRaisesRegex(ValueError, "timing decoder failed"):
                await self.reinspect(prior["receipt_path"])
        failed = preview.load_final_receipt(self.job, "sha")
        self.assertNotIn("rhythm_alignment", failed)
        self.assertEqual(failed["status"], "failed_requires_inspection")
        self.assertEqual(Path(prior["receipt_path"]).read_bytes(), prior_bytes)
        self.assertFalse((self.job / "final-review-current.json").exists())

    async def test_registered_music_credit_follows_export_without_approval(self):
        pointer = self.job / "music-current.json"
        music = json.loads(pointer.read_text())
        music["source_metadata"] = {"credit": "Winter by Composer, CC BY 4.0", "source_url": "https://example.test/winter"}
        pointer.write_text(json.dumps(music))
        Path(music["receipt_path"]).write_text(json.dumps(music))
        result = await self.render()
        credits = Path(result["credits_path"])
        self.assertEqual(credits.parent, Path(result["output_path"]).parent)
        self.assertIn("Winter by Composer, CC BY 4.0", credits.read_text())
        self.assertEqual(result["status"], "rendered_pending_review")
        self.assertFalse(result["final_film"])
        self.assertFalse((self.job / "final-review-current.json").exists())

    async def asyncSetUp(self):
        fixtures.OpenMontageMusicApplyTests.setUp(self)
        await fixtures.OpenMontageMusicApplyTests.apply(self)
        self.calls.clear()
        self.picture_probe = {"checks": {"technical_probe": {"valid_container": True, "resolution": "1920x1080",
            "codec": "h264", "has_audio": True, "fps": 59.94005994, "duration_seconds": 15.02}}}
        self.render_change = None
        self.streams = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
            "avg_frame_rate": "60000/1001", "nb_frames": "900", "duration": "15.015", "start_time": "0"},
            {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2,
             "duration": "15.082667", "start_time": "0"}]}

    async def call(self, tool, action, params=None):
        if action == "safe_execute_delivery":
            self.calls.append((tool, action, params))
            if self.render_change:
                self.render_change()
            output = Path(params["output_path"])
            output.write_bytes(b"fixture movie")
            return {"output_path": str(output), "output_size": output.stat().st_size, "upload_enabled": False}
        return await fixtures.OpenMontageMusicApplyTests.call(self, tool, action, params)

    async def render(self, mode="prepared_music", *, checked=True, geometry=None, snapshots=None, decode_error=None, probe_error=None, checkpoint_error=None):
        with (patch.object(preview, "checked_picture", return_value=self.checked if checked else None),
              patch.object(preview, "inspect_live", new=AsyncMock(return_value=(self.current, ["candidate"], geometry or self.geometry))),
              patch.object(preview, "probe_preview", return_value=self.picture_probe, side_effect=probe_error),
              patch.object(preview, "probe_delivery_streams", side_effect=lambda out, rec, cur, has_audio:
                  preview.validate_delivery_streams(self.streams if has_audio else {"streams": self.streams["streams"][:1]}, rec, cur, has_audio)),
              patch.object(audio, "source_snapshot", new=AsyncMock(side_effect=snapshots or [{"original": 1}] * 2)),
              patch.object(native_history, "capture_native_checkpoint", new=AsyncMock(
                  return_value={"receipt_path": "synthetic-native-checkpoint"}, side_effect=checkpoint_error)) as checkpoint,
              patch.object(audio, "run_command", side_effect=decode_error),
              patch.object(audio, "measure_loudness", return_value={"integrated_lufs": -18, "true_peak_dbfs": -2})):
            result = await preview.render_final(self.call, self.workspace, self.job, self.receipt, "sha", mode)
            self.assertEqual(checkpoint.await_count, 1)
            self.assertEqual(result["native_checkpoint_path"], "synthetic-native-checkpoint")
            return result

    async def test_failed_native_checkpoint_stops_render_and_retains_failure(self):
        with self.assertRaisesRegex(ValueError, "native checkpoint failed"):
            await self.render(checkpoint_error=ValueError("native checkpoint failed"))
        result = preview.load_final_receipt(self.job, "sha")
        self.assertEqual(result["status"], "failed_requires_inspection")
        self.assertFalse(any(action == "safe_execute_delivery" for _, action, _ in self.calls))
        self.assertFalse(result["final_film"])
        self.assertNotIn("native_checkpoint_path", result)

    async def reinspect(self, path, *, geometry=None, snapshots=None, decode_error=None):
        with (patch.object(preview, "inspect_live", new=AsyncMock(return_value=(self.current, ["candidate"], geometry or self.geometry))),
              patch.object(preview, "probe_preview", return_value=self.picture_probe),
              patch.object(preview, "probe_delivery_streams", side_effect=lambda out, rec, cur, has_audio:
                  preview.validate_delivery_streams(self.streams, rec, cur, has_audio)),
              patch.object(audio, "source_snapshot", new=AsyncMock(side_effect=snapshots or [{"original": 1}] * 2)),
              patch.object(audio, "run_command", side_effect=decode_error),
              patch.object(audio, "measure_loudness", return_value={"integrated_lufs": -18, "true_peak_dbfs": -2})):
            return await preview.reinspect_final(self.call, self.workspace, self.job, self.receipt, "sha", path)

    async def test_inspector_timeout_rechecks_same_file_without_render_or_timeline_writes(self):
        with self.assertRaisesRegex(TimeoutError, "inspector timeout"):
            await self.render(probe_error=TimeoutError("inspector timeout"))
        prior = preview.load_final_receipt(self.job, "sha")
        failed_bytes = Path(prior["receipt_path"]).read_bytes()
        movie = Path(prior["output_path"])
        movie_bytes, movie_stat = movie.read_bytes(), movie.stat()
        self.assertTrue(preview.final_state(self.job, "sha")["final_can_reinspect"])
        self.assertEqual(prior["render_basis"]["original"], {"original": 1})
        self.calls.clear()
        result = await self.reinspect(prior["receipt_path"])
        self.assertEqual(result["output_path"], str(movie))
        self.assertNotEqual(result["receipt_path"], prior["receipt_path"])
        self.assertEqual(result["reinspection_of"], prior["receipt_path"])
        self.assertEqual(Path(prior["receipt_path"]).read_bytes(), failed_bytes)
        self.assertEqual((movie.read_bytes(), movie.stat().st_size, movie.stat().st_mtime_ns),
                         (movie_bytes, movie_stat.st_size, movie_stat.st_mtime_ns))
        self.assertFalse(any(action in {"safe_execute_delivery", "append_to_timeline", "duplicate", "add_track"}
                             for _, action, _ in self.calls))
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "rendered_pending_review")
        self.assertFalse(result["final_film"])
        with self.assertRaisesRegex(ValueError, "current"):
            self.commit(prior["receipt_path"])
        self.commit(result["receipt_path"])
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "completed")
        self.assertFalse(preview.final_state(self.job, "sha")["final_can_reinspect"])
        with self.assertRaisesRegex(ValueError, "current"):
            await self.reinspect(str(self.job / "final-review-current.json"))

    async def test_failed_reinspection_keeps_failed_history_and_can_be_checked_again(self):
        prior = await self.render()
        prior_bytes = Path(prior["receipt_path"]).read_bytes()
        upstream_bytes = Path(prior["upstream_review_path"]).read_bytes()
        with self.assertRaisesRegex(ValueError, "corrupt"):
            await self.reinspect(prior["receipt_path"], decode_error=ValueError("corrupt output"))
        failed = preview.load_final_receipt(self.job, "sha")
        self.assertEqual(failed["status"], "failed_requires_inspection")
        self.assertNotIn("decode_status", failed)
        self.assertEqual(Path(prior["receipt_path"]).read_bytes(), prior_bytes)
        self.assertEqual(Path(prior["upstream_review_path"]).read_bytes(), upstream_bytes)
        recovered = await self.reinspect(failed["receipt_path"])
        self.assertEqual(recovered["status"], "rendered_pending_review")
        self.assertEqual(json.loads(Path(failed["receipt_path"]).read_text())["status"], "failed_requires_inspection")
        self.assertNotEqual(recovered["upstream_review_path"], prior["upstream_review_path"])

    async def test_reinspection_rejects_stale_receipt_and_missing_before_snapshot(self):
        prior = await self.render()
        with self.assertRaisesRegex(ValueError, "current"):
            await self.reinspect("/tmp/other-operation.json")
        prior.pop("render_basis")
        prior["status"] = "failed_requires_inspection"
        preview.write_json(Path(prior["receipt_path"]), prior)
        preview.write_json(self.job / "final-current.json", prior)
        self.assertFalse(preview.final_state(self.job, "sha")["final_can_reinspect"])
        with self.assertRaisesRegex(ValueError, "before snapshots"):
            await self.reinspect(prior["receipt_path"])

    async def test_reinspection_rejects_changed_output_native_render_or_original(self):
        prior = await self.render()
        with self.assertRaisesRegex(ValueError, "original timeline changed"):
            await self.reinspect(prior["receipt_path"], snapshots=[{"original": 2}])
        with self.assertRaisesRegex(ValueError, "picture, audio"):
            await self.reinspect(prior["receipt_path"], geometry=[{"transform": {"RotationAngle": 180}, "crop": {}}])
        render_path = Path(prior["output_path"]).parent / "render.json"
        native = json.loads(render_path.read_text())
        native["upload_enabled"] = True
        preview.write_json(render_path, native)
        with self.assertRaisesRegex(ValueError, "completed local render receipt"):
            await self.reinspect(prior["receipt_path"])
        Path(prior["output_path"]).write_bytes(b"changed movie")
        with self.assertRaisesRegex(ValueError, "changed or is missing"):
            await self.reinspect(prior["receipt_path"])

    async def test_reinspection_in_progress_or_uncertain_render_cannot_be_replayed(self):
        prior = await self.render()
        self.calls.clear()
        for status in ["started", "reinspecting"]:
            prior["status"] = status
            preview.write_json(Path(prior["receipt_path"]), prior)
            preview.write_json(self.job / "final-current.json", prior)
            with self.assertRaisesRegex(ValueError, "current"):
                await self.reinspect(prior["receipt_path"])
            with self.assertRaisesRegex(ValueError, "already started"):
                await self.render()
        self.assertFalse(any(action == "safe_execute_delivery" for _, action, _ in self.calls))

    async def test_reinspection_midcheck_original_change_and_picture_failure_still_fail(self):
        prior = await self.render()
        with self.assertRaisesRegex(ValueError, "original timeline changed"):
            await self.reinspect(prior["receipt_path"], snapshots=[{"original": 1}, {"original": 2}])
        failed = preview.load_final_receipt(self.job, "sha")
        self.streams["streams"][0]["nb_frames"] = "901"
        with self.assertRaisesRegex(ValueError, "exact planned frames"):
            await self.reinspect(failed["receipt_path"])
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "failed_requires_inspection")

    def commit(self, path, review=None):
        with patch.object(preview, "load_job", return_value=(self.job, {}, self.receipt)):
            return preview.commit_final_review(self.workspace, "plan", "sha", path,
                review or {"watched_full": True, "audio_heard": True, "observation": "Full playback observed; test-only fixture."})

    async def test_rendered_movie_is_not_complete_until_explicit_review(self):
        result = await self.render()
        self.assertEqual(result["status"], "rendered_pending_review")
        self.assertFalse(result["final_film"])
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertEqual(result["decode_status"], "passed")
        settings = next(p["settings"] for _, action, p in self.calls if action == "safe_execute_delivery")
        self.assertTrue(settings["ExportAudio"])
        self.assertEqual(preview.final_state(self.job, "sha")["final_output"], result["output_path"])
        self.commit(result["receipt_path"])
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "completed")
        self.assertFalse(any(action in {"append_to_timeline", "delete_clips", "add_track"} for _, action, _ in self.calls))

    async def test_re_render_keeps_old_movie_but_needs_new_playback_review(self):
        first = await self.render()
        self.commit(first["receipt_path"])
        second = await self.render()
        self.assertNotEqual(first["output_path"], second["output_path"])
        self.assertTrue(Path(first["output_path"]).is_file())
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "rendered_pending_review")
        with self.assertRaisesRegex(ValueError, "current"):
            self.commit(first["receipt_path"])

    async def test_offline_re_render_preserves_existing_film_for_local_playback(self):
        rendered = await self.render()
        pointer = (self.job / "final-current.json").read_bytes()
        movie = Path(rendered["output_path"])
        original = movie.read_bytes()
        self.calls.clear()
        with (patch.object(preview, "checked_picture", return_value=self.checked),
              patch.object(preview, "inspect_live", new=AsyncMock(side_effect=ValueError("画面素材离线"))),
              self.assertRaisesRegex(ValueError, "素材离线")):
            await preview.render_final(self.call, self.workspace, self.job, self.receipt, "sha", "prepared_music")
        self.assertEqual((self.job / "final-current.json").read_bytes(), pointer)
        self.assertEqual(movie.read_bytes(), original)
        state = preview.final_state(self.job, "sha")
        self.assertEqual(state["final_output"], str(movie))
        self.assertEqual(state["final_status"], "rendered_pending_review")
        self.assertFalse(self.calls)

    async def test_unreviewed_or_changed_geometry_never_renders(self):
        with self.assertRaisesRegex(ValueError, "picture checks"):
            await self.render(checked=False)
        with self.assertRaisesRegex(ValueError, "geometry changed"):
            await self.render(geometry=[{"transform": {"RotationAngle": 180}, "crop": {}}])
        self.assertFalse(any(action == "safe_execute_delivery" for _, action, _ in self.calls))

    async def test_failed_audio_attempt_cannot_be_exported_or_silently_ignored(self):
        p = self.job / "music-apply-attempt.json"
        value = json.loads(p.read_text())
        value["status"] = "failed_requires_inspection"
        p.write_text(json.dumps(value))
        Path(value["receipt_path"]).write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "verified one-shot"):
            await self.render()
        with self.assertRaisesRegex(ValueError, "empty, unmodified"):
            await self.render("picture_only")

    async def test_muted_changed_relinked_or_wrong_range_soundtrack_stops(self):
        self.overrides["get_track_enabled"] = {"enabled": False}
        with self.assertRaisesRegex(ValueError, "disabled|muted"):
            await self.render()
        self.overrides.clear()
        self.tracks[-1]["items"][0]["end"] += 1
        with self.assertRaisesRegex(ValueError, "changed since import"):
            await self.render()
        self.tracks[-1]["items"][0]["end"] -= 1
        self.properties["File Path"] = "/other.wav"
        with self.assertRaisesRegex(ValueError, "relinked"):
            await self.render()
        self.properties["File Path"] = str(self.wav)
        self.overrides["get_source_end_frame"] = {"frame": 898}
        with self.assertRaisesRegex(ValueError, "actual source"):
            await self.render()

    async def test_one_sample_audio_trim_blocks_final_render_before_writes(self):
        self.overrides["get_source_end_time"] = {"time": 15.015 - 1 / 48000}
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.render()
        self.assertFalse(any(action == "safe_execute_delivery" for _, action, _ in self.calls))

    async def test_empty_audio_can_only_export_explicit_silent_mode(self):
        (self.job / "music-apply-attempt.json").unlink()
        self.tracks = [{"index": 1, "items": []}]
        with self.assertRaisesRegex(ValueError, "one-shot"):
            await self.render()
        self.picture_probe["checks"]["technical_probe"]["has_audio"] = False
        result = await self.render("picture_only")
        with self.assertRaisesRegex(ValueError, "hear its audio"):
            self.commit(result["receipt_path"])
        self.commit(result["receipt_path"], {"watched_full": True, "audio_heard": False, "observation": "Silent fixture output checked."})
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "completed")

    async def test_wrong_audio_probe_and_failed_full_decode_stay_failed(self):
        self.picture_probe["checks"]["technical_probe"]["has_audio"] = False
        with self.assertRaisesRegex(ValueError, "duration contract"):
            await self.render()
        self.assertEqual(preview.final_state(self.job, "sha")["final_status"], "failed_requires_inspection")
        self.picture_probe["checks"]["technical_probe"]["has_audio"] = True
        with self.assertRaisesRegex(ValueError, "corrupt"):
            await self.render(decode_error=ValueError("corrupt output"))
        self.assertIsNone(preview.final_state(self.job, "sha")["final_output"])

    async def test_after_render_audio_or_original_changes_cannot_pass(self):
        self.render_change = lambda: self.tracks[-1]["items"][0].update(end=216899)
        with self.assertRaisesRegex(ValueError, "changed since import"):
            await self.render()
        self.render_change = None
        self.tracks[-1]["items"][0]["end"] = 216900
        with self.assertRaisesRegex(ValueError, "original timeline changed"):
            await self.render(snapshots=[{"original": 1}, {"original": 2}])

    async def test_missing_changed_or_cross_job_output_cannot_be_confirmed(self):
        result = await self.render()
        with self.assertRaisesRegex(ValueError, "another job"):
            preview.final_state(self.job, "other-sha")
        Path(result["output_path"]).write_bytes(b"changed output fixture")
        with self.assertRaisesRegex(ValueError, "changed or is missing"):
            self.commit(result["receipt_path"])

    async def test_incomplete_playback_or_blank_observation_is_rejected(self):
        result = await self.render()
        for review in [{"watched_full": False, "audio_heard": True, "observation": "test"},
                       {"watched_full": True, "audio_heard": False, "observation": "test"},
                       {"watched_full": True, "audio_heard": True, "observation": "  "}]:
            with self.assertRaisesRegex(ValueError, "watch the full"):
                self.commit(result["receipt_path"], review)

    async def test_uncertain_started_render_is_not_replayed(self):
        result = await self.render()
        result["status"] = "started"
        (self.job / "final-current.json").write_text(json.dumps(result))
        Path(result["receipt_path"]).write_text(json.dumps(result))
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "already started"):
            await self.render()
        self.assertFalse(any(action == "safe_execute_delivery" for _, action, _ in self.calls))

    async def test_changed_completion_receipt_or_disabled_video_is_rejected(self):
        result = await self.render()
        self.commit(result["receipt_path"])
        path = self.job / "final-review-current.json"
        review = json.loads(path.read_text())
        review["final_film"] = False
        path.write_text(json.dumps(review))
        with self.assertRaisesRegex(ValueError, "confirmation changed"):
            preview.final_state(self.job, "sha")
        path.unlink()  # disposable fixture, not a production review
        self.render_change = lambda: self.overrides.update(get_track_enabled={"enabled": False})
        with self.assertRaisesRegex(ValueError, "changed during render"):
            await self.render()

    async def test_bridge_uses_only_job_bound_final_inputs(self):
        for command in ["render_openmontage_final", "reinspect_openmontage_final", "commit_openmontage_final_review"]:
            with self.assertRaises(bridge.BlueprintError):
                bridge._command({"command": command, "params": {"workspace_root": str(self.workspace), "output_path": "/tmp/film.mp4"}})

    async def test_aac_container_padding_does_not_relax_exact_picture_frames(self):
        self.picture_probe["checks"]["technical_probe"]["duration_seconds"] = 15.083
        result = await self.render()
        self.assertEqual(result["technical_probe"]["native_streams"]["video_frames"], 900)
        for key, value in [("nb_frames", "901"), ("duration", "15.031683"), ("avg_frame_rate", "60/1")]:
            original = self.streams["streams"][0][key]
            self.streams["streams"][0][key] = value
            with self.assertRaisesRegex(ValueError, "exact planned frames"):
                await self.render()
            self.streams["streams"][0][key] = original
        self.streams["streams"][1]["duration"] = "15.5"
        with self.assertRaisesRegex(ValueError, "AAC stream"):
            await self.render()
