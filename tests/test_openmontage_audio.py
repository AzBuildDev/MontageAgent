import copy
import json
from pathlib import Path
import shutil
import struct
import tempfile
import unittest
from unittest.mock import patch
import wave

from scripts import openmontage_audio as audio
from scripts import macos_app_bridge as bridge


class OpenMontageAudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.job = self.root / "work/openmontage-app-test"
        self.job.mkdir(parents=True)
        self.source = self.root / "music.wav"
        with wave.open(str(self.source), "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(48000)
            out.writeframes(struct.pack("<hh", 1000, -1000) * 48000 * 3)
        self.before = self.source.read_bytes()
        self.receipt = {"timeline_fps": 24, "timeline_items": [{"start": 240, "end": 264}]}
        self.options = {"start_mode": "best_window", "offset_seconds": 0, "loop": False,
            "fade_in_seconds": 0.1, "fade_out_seconds": 0.2, "target_lufs": -18}

    def upstream(self, workspace, tool, inputs):
        if tool == "energy":
            return {"recommended_offset_seconds": 1, "energy_profile": []}
        shutil.copyfile(inputs["tracks"][0]["path"], inputs["output_path"])
        return {"normalized": inputs["normalize"]}

    def normalize_fixture(self, source, output, duration, target):
        # Existing orchestration cases isolate the normalizer; its real FFmpeg
        # behavior is covered separately with finite, varying audio below.
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-i", str(source),
            "-ar", "48000", "-ac", "2", "-t", str(duration), "-c:a", "pcm_s24le", str(output)])
        return {"method": "test_fixture", "target_lufs": target}

    def prepare(self, **options):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")
        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(audio, "upstream_audio", side_effect=self.upstream) as upstream,
              patch.object(audio, "normalize_soundtrack", side_effect=self.normalize_fixture),
              patch.object(audio, "measure_loudness", return_value={"integrated_lufs": -18, "true_peak_dbfs": -6, "loudness_range_lu": 1})):
            result = audio.prepare_music(self.root, str(self.job / "assembly-plan.json"), "sha",
                str(self.source), {**self.options, **options})
        return result, upstream

    def test_prepare_reuses_only_energy_and_mix_and_never_finishes_film(self):
        result, upstream = self.prepare()
        self.assertEqual([call.args[1] for call in upstream.call_args_list], ["energy", "mix"])
        inputs = upstream.call_args_list[-1].args[2]
        self.assertFalse(inputs["normalize"])
        self.assertEqual(inputs["loudnorm_target"], -18)
        self.assertEqual(inputs["tracks"][0]["fade_out_seconds"], 0.2)
        self.assertFalse(result["final_film"])
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertEqual(result["loudness_measurement"]["integrated_lufs"], -18)
        self.assertEqual(result["offset_seconds"], 1)
        self.assertEqual(result["technical_probe"]["sample_rate"], 48000)
        self.assertEqual(result["technical_probe"]["channels"], 2)
        self.assertAlmostEqual(result["technical_probe"]["duration_seconds"], 1, places=5)
        self.assertEqual(self.source.read_bytes(), self.before)
        self.assertEqual(audio.music_state(self.job, "sha")["soundtrack_path"], result["soundtrack_path"])
        self.assertFalse(audio.music_state(self.job, "sha")["music_loop"])
        self.assertEqual(audio.music_state(self.job, "sha")["music_source_kind"], "provided_music")
        self.assertIsNone(audio.music_state(self.job, "sha")["music_reference_audio_treatment"])
        self.assertFalse((self.job / "resolve-receipt.json").exists())
        self.assertIn("No attribution registered", Path(result["credits_path"]).read_text())

    def test_reference_permission_and_bound_source_are_required_before_writes(self):
        for confirmation in [False, None, "true", 1]:
            with patch.object(audio, "load_job") as read:
                with self.assertRaisesRegex(ValueError, "permission"):
                    audio.prepare_reference_music(self.root, "plan", "sha", confirmation, self.options)
                read.assert_not_called()
        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch("scripts.openmontage_style.reference_inputs", side_effect=ValueError("not bound"))):
            with self.assertRaisesRegex(ValueError, "not bound"):
                audio.prepare_reference_music(self.root, "plan", "sha", True, self.options)
        self.assertFalse((self.job / "music-current.json").exists())

    def test_reference_audio_uses_existing_high_quality_pipeline_and_preserves_video(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")
        video = self.root / "reference.mp4"
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-f", "lavfi", "-i", "color=size=64x64:rate=24",
            "-i", str(self.source), "-t", "3", "-c:v", "mpeg4", "-c:a", "aac", str(video)])
        before = video.read_bytes()
        mechanical = {"reference_file": {"absolute_path": str(video)}}
        with (patch.object(audio, "load_job", return_value=(self.job, {"reference_style_binding": {}}, self.receipt)),
              patch("scripts.openmontage_style.reference_inputs", return_value=(mechanical, {})),
              patch.object(audio, "upstream_audio", side_effect=self.upstream) as upstream,
              patch.object(audio, "normalize_soundtrack", side_effect=self.normalize_fixture),
              patch.object(audio, "measure_loudness", return_value={"integrated_lufs": -18, "true_peak_dbfs": -6})):
            result = audio.prepare_reference_music(self.root, "plan", "sha", True, {**self.options, "start_mode": "from_start"})
        self.assertEqual([call.args[1] for call in upstream.call_args_list], ["energy", "mix"])
        self.assertEqual(result["source_path"], str(video))
        self.assertEqual(result["source_kind"], "reference_audio")
        self.assertEqual(result["rights_basis"], "user_confirmed_reference_permission")
        self.assertIn("no stem separation", result["source_metadata"]["description"])
        self.assertEqual(result["technical_probe"]["sample_rate"], 48000)
        self.assertEqual(result["technical_probe"]["channels"], 2)
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertFalse(result["final_film"])
        self.assertEqual(video.read_bytes(), before)
        self.assertFalse((self.job / "resolve-receipt.json").exists())
        self.assertIn("No music stem separation", Path(result["credits_path"]).read_text())
        state = audio.music_state(self.job, "sha")
        self.assertEqual(state["music_source_kind"], "reference_audio")
        self.assertEqual(state["music_reference_audio_treatment"], "full_mix")

    def test_reference_bridge_does_not_accept_arbitrary_video_paths(self):
        params = {"workspace_root": str(self.root), "plan_path": "plan", "plan_sha256": "sha",
            "rights_confirmed": True, "options": self.options}
        with patch.object(audio, "prepare_reference_music", return_value={"status": "prepared"}) as prepare:
            self.assertEqual(bridge._command({"command": "prepare_openmontage_reference_music", "params": params}), {"status": "prepared"})
            prepare.assert_called_once_with(self.root, "plan", "sha", True, self.options)
            for field in ["reference_path", "music_path", "shell"]:
                with self.assertRaisesRegex(bridge.BlueprintError, "only"):
                    bridge._command({"command": "prepare_openmontage_reference_music", "params": {**params, field: "/tmp/other.mp4"}})

    def test_reference_vocal_reduction_is_optional_and_preserves_original_provenance(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")
        from scripts import openmontage_audio_separation as separation
        mechanical = {"reference_file": {"absolute_path": str(self.source)}}
        stages = []

        def split(workspace, excerpt, output):
            stages.append("separate")
            output.mkdir()
            accompaniment = output / "accompaniment.wav"
            shutil.copyfile(excerpt, accompaniment)
            return {"status": "separated_candidates_not_reviewed", "audio_review": "audio_not_reviewed",
                    "receipt_path": str(output / "operation.json"),
                    "stems": {"accompaniment": {"path": str(accompaniment)}}}

        def upstream(workspace, tool, inputs):
            stages.append(tool)
            if tool == "mix":
                self.assertTrue(inputs["tracks"][0]["path"].endswith("separation/accompaniment.wav"))
            return self.upstream(workspace, tool, inputs)

        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch("scripts.openmontage_style.reference_inputs", return_value=(mechanical, {})),
              patch.object(separation, "runtime", return_value={}),
              patch.object(separation, "separate_audio", side_effect=split),
              patch.object(audio, "upstream_audio", side_effect=upstream),
              patch.object(audio, "normalize_soundtrack", side_effect=self.normalize_fixture),
              patch.object(audio, "measure_loudness", return_value={"integrated_lufs": -18, "true_peak_dbfs": -6})):
            result = audio.prepare_reference_music(self.root, "plan", "sha", True, self.options, remove_vocals=True)
        self.assertEqual(stages, ["energy", "separate", "mix"])
        self.assertEqual(result["source_path"], str(self.source))
        self.assertEqual(result["source_kind"], "reference_audio")
        self.assertEqual(result["reference_audio_treatment"], "reduce_vocals")
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertFalse(result["final_film"])
        self.assertEqual(self.source.read_bytes(), self.before)
        credits = Path(result["credits_path"]).read_text()
        self.assertIn("accompaniment candidate", credits)
        self.assertNotIn("No music stem separation", credits)
        state = audio.music_state(self.job, "sha")
        self.assertEqual(state["music_source_kind"], "reference_audio")
        self.assertEqual(state["music_reference_audio_treatment"], "reduce_vocals")

    def test_old_music_receipts_remain_readable_without_claiming_a_source(self):
        result, _ = self.prepare()
        result.pop("source_kind")
        for path in (Path(result["receipt_path"]), self.job / "music-current.json"):
            path.write_text(json.dumps(result))
        state = audio.music_state(self.job, "sha")
        self.assertIsNone(state["music_source_kind"])
        self.assertIsNone(state["music_reference_audio_treatment"])
        self.assertEqual(state["soundtrack_path"], result["soundtrack_path"])

    def test_missing_separator_does_not_mix_or_replace_previous_music_pointer(self):
        from scripts import openmontage_audio_separation as separation
        pointer = self.job / "music-current.json"
        pointer.write_text('{"keep":"original"}')
        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(audio, "audio_probe", return_value={}),
              patch.object(separation, "runtime", side_effect=ValueError("separator missing")),
              patch.object(audio, "upstream_audio") as upstream):
            with self.assertRaisesRegex(ValueError, "separator missing"):
                audio.prepare_music(self.root, "plan", "sha", str(self.source), self.options,
                                    reference_audio=True, remove_vocals=True)
            upstream.assert_not_called()
        self.assertEqual(pointer.read_text(), '{"keep":"original"}')
        attempts = list(self.job.glob("music-*/operation.json"))
        self.assertEqual(len(attempts), 1)
        self.assertEqual(json.loads(attempts[0].read_text())["status"], "failed_requires_inspection")

    def test_reference_bridge_explicit_vocal_choice_cannot_override_worker_or_path(self):
        params = {"workspace_root": str(self.root), "plan_path": "plan", "plan_sha256": "sha",
                  "rights_confirmed": True, "options": self.options, "remove_vocals": True}
        with patch.object(audio, "prepare_reference_music", return_value={}) as prepare:
            bridge._command({"command": "prepare_openmontage_reference_music", "params": params})
            prepare.assert_called_once_with(self.root, "plan", "sha", True, self.options, remove_vocals=True)
            for field in ("runtime_root", "model", "reference_path", "worker"):
                with self.assertRaises(bridge.BlueprintError):
                    bridge._command({"command": "prepare_openmontage_reference_music", "params": {**params, field: "bad"}})

    def test_manual_music_still_rejects_video_and_reference_without_audio(self):
        video = self.root / "reference.mp4"
        video.write_bytes(b"not audio")
        with patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)):
            with self.assertRaisesRegex(ValueError, "local music"):
                audio.prepare_music(self.root, "plan", "sha", str(video), self.options)
        with patch.object(audio, "run_command") as run:
            run.return_value.stdout = json.dumps({"streams": [{"codec_type": "video"}], "format": {"duration": "3"}})
            with self.assertRaises(ValueError):
                audio.audio_probe(video, allow_video=True)

    def test_library_reuses_fixed_upstream_discovery_without_preparation_or_approval(self):
        library = self.root / "music_library"
        library.mkdir()
        track = library / "winter.wav"
        track.write_bytes(self.before)
        (library / "catalog.json").write_text(json.dumps({"winter.wav": {
            "title": "Winter", "description": "Artist describes slow piano", "credit": "Artist CC BY",
            "license_url": "https://creativecommons.org/licenses/by/4.0/", "shell": "forbidden"}}))
        with patch.object(audio, "upstream_audio", return_value={"library_dir": str(library), "exists": True,
            "track_count": 3, "tracks": [{"name": "winter.wav", "path": str(track), "duration_seconds": 45},
                {"name": "outside.wav", "path": str(self.source), "duration_seconds": 3},
                {"name": "partial.mp3.download", "path": str(library / "partial.mp3.download"), "duration_seconds": None}]}) as upstream:
            result = audio.list_music_library(self.root)
        upstream.assert_called_once_with(self.root, "library", {"library_dir": str(library)})
        self.assertEqual(result["track_count"], 1)
        self.assertEqual(result["total_duration_seconds"], 45)
        self.assertEqual(result["tracks"][0]["metadata"]["title"], "Winter")
        self.assertNotIn("shell", result["tracks"][0]["metadata"])
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertEqual(track.read_bytes(), self.before)
        self.assertFalse((self.job / "music-current.json").exists())

    def test_library_missing_rights_and_unknown_duration_remain_unknown(self):
        track = self.root / "music_library/unknown.wav"
        with patch.object(audio, "upstream_audio", return_value={"tracks": [{"name": track.name,
            "path": str(track), "duration_seconds": None}], "exists": False}):
            result = audio.list_music_library(self.root)
        self.assertEqual(result["tracks"][0]["metadata"], {})
        self.assertIsNone(result["total_duration_seconds"])
        self.assertEqual(audio.music_metadata(self.root, self.source), {})

    def test_library_bridge_rejects_directory_shell_and_run_override(self):
        params = {"workspace_root": str(self.root)}
        with patch.object(audio, "list_music_library", return_value={"tracks": []}) as read:
            self.assertEqual(bridge._command({"command": "list_openmontage_music_library", "params": params}), {"tracks": []})
            for key in ("library_dir", "shell", "run_root"):
                with self.assertRaisesRegex(bridge.BlueprintError, "only"):
                    bridge._command({"command": "list_openmontage_music_library", "params": {**params, key: "/tmp"}})
        read.assert_called_once_with(self.root)

    def test_library_cannot_redirect_fixed_root_outside_workspace(self):
        (self.root / "music_library").symlink_to(self.root.parent, target_is_directory=True)
        with patch.object(audio, "upstream_audio") as upstream:
            with self.assertRaisesRegex(ValueError, "selected workspace"):
                audio.list_music_library(self.root)
        upstream.assert_not_called()

    def test_registered_credit_is_snapshotted_and_written_to_new_preparation(self):
        library = self.root / "music_library"
        library.mkdir()
        self.source = library / "winter.wav"
        self.source.write_bytes(self.before)
        metadata = {"credit": "Winter by Composer, CC BY 4.0", "source_url": "https://example.test/winter",
            "license_url": "https://creativecommons.org/licenses/by/4.0/", "modifications": "Local excerpt"}
        catalog = library / "catalog.json"
        catalog.write_text(json.dumps({"winter.wav": metadata}))
        result, _ = self.prepare()
        self.assertEqual(result["source_metadata"], metadata)
        credits = Path(result["credits_path"]).read_text()
        self.assertIn(metadata["credit"], credits)
        self.assertIn("Excerpt starts at 1 seconds", credits)
        catalog.write_text("{}")
        self.assertEqual(json.loads((self.job / "music-current.json").read_text())["source_metadata"], metadata)
        self.assertEqual(self.source.read_bytes(), self.before)

    def test_manual_offset_and_explicit_loop(self):
        result, _ = self.prepare(start_mode="manual", offset_seconds=2.5, loop=True)
        self.assertEqual(result["offset_seconds"], 2.5)
        self.assertTrue(audio.music_state(self.job, "sha")["music_loop"])
        self.assertAlmostEqual(result["technical_probe"]["duration_seconds"], 1, places=5)
        self.assertEqual(self.source.read_bytes(), self.before)

    def test_any_export_attempt_blocks_music_preparation_without_touching_parent_or_source(self):
        pointer = self.job / "final-current.json"
        pointer.write_text('{"status":"failed_requires_inspection"}')
        before = pointer.read_bytes()
        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(audio, "upstream_audio") as upstream,
              patch.object(audio, "audio_probe") as probe):
            with self.assertRaisesRegex(ValueError, "new music version"):
                audio.prepare_music(self.root, str(self.job / "assembly-plan.json"), "sha", str(self.source), self.options)
        upstream.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(pointer.read_bytes(), before)
        self.assertEqual(self.source.read_bytes(), self.before)
        self.assertFalse((self.job / "music-current.json").exists())

    def test_legacy_music_without_options_stays_visible_with_unknown_loop_state(self):
        result, _ = self.prepare()
        result.pop("options")
        (self.job / "music-current.json").write_text(json.dumps(result))
        Path(result["receipt_path"]).write_text(json.dumps(result))
        state = audio.music_state(self.job, "sha")
        self.assertEqual(state["music_status"], "soundtrack_ready_for_listening")
        self.assertIsNone(state["music_loop"])

    def test_short_music_failure_preserves_previous_soundtrack(self):
        result, _ = self.prepare()
        before = (self.job / "music-current.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "too short"):
            self.prepare(start_mode="manual", offset_seconds=2.5)
        self.assertEqual((self.job / "music-current.json").read_bytes(), before)
        self.assertTrue(Path(result["soundtrack_path"]).is_file())
        statuses = [json.loads(path.read_text())["status"] for path in self.job.glob("music-*/operation.json")]
        self.assertIn("failed_requires_inspection", statuses)

    def test_failed_upstream_does_not_publish_or_modify_music(self):
        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(audio, "upstream_audio", side_effect=ValueError("energy failed"))):
            with self.assertRaisesRegex(ValueError, "energy failed"):
                audio.prepare_music(self.root, str(self.job / "assembly-plan.json"), "sha", str(self.source), self.options)
        self.assertFalse((self.job / "music-current.json").exists())
        self.assertEqual(self.source.read_bytes(), self.before)

    def test_options_require_finite_explicit_values(self):
        for changes in ({"loop": 1}, {"start_mode": "shell"}, {"offset_seconds": -1}, {"fade_out_seconds": 5},
            {"target_lufs": -70}, {"target_lufs": float("nan")}, {"fade_in_seconds": True}, {"command": "anything"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                audio.validate_options({**self.options, **changes}, 1)
        missing = copy.deepcopy(self.options)
        missing.pop("target_lufs")
        with self.assertRaises(ValueError):
            audio.validate_options(missing, 1)

    def test_ntsc_duration_uses_actual_rendered_frame_rate(self):
        duration, rate = audio.timeline_duration({"timeline_fps": 59.94,
            "timeline_items": [{"start": 216000, "end": 216900}]})
        self.assertEqual(duration, 15.015)
        self.assertEqual(rate, {"numerator": 60000, "denominator": 1001, "frames": 900})

    def test_real_ffmpeg_loudness_output_accepts_trailing_progress(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg unavailable")
        tone = self.root / "tone.wav"
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=3", str(tone)])
        measured = audio.measure_loudness(tone, -18)
        self.assertGreater(measured["integrated_lufs"], -40)
        self.assertLess(measured["true_peak_dbfs"], 0)
        with patch.object(audio, "run_command", return_value=type("Result", (), {"stderr":
            'prefix\n{"input_i":"-18","input_tp":"-5","input_lra":"1"}\nfinal progress'})()):
            self.assertEqual(audio.measure_loudness(tone, -18)["integrated_lufs"], -18)

    def test_failed_two_pass_keeps_previous_music_pointer_and_failure_receipt(self):
        pointer = self.job / "music-current.json"
        pointer.write_text('{"existing":"soundtrack"}')
        before = pointer.read_bytes()
        with (patch.object(audio, "load_job", return_value=(self.job, {}, self.receipt)),
              patch.object(audio, "upstream_audio", side_effect=self.upstream),
              patch.object(audio, "normalize_soundtrack", side_effect=ValueError("normalization failed"))):
            with self.assertRaisesRegex(ValueError, "normalization failed"):
                audio.prepare_music(self.root, "plan", "sha", str(self.source), self.options)
        self.assertEqual(pointer.read_bytes(), before)
        attempted = json.loads(next(self.job.glob("music-*/operation.json")).read_text())
        self.assertEqual(attempted["status"], "failed_requires_inspection")
        self.assertFalse(attempted["final_film"])
        self.assertEqual(self.source.read_bytes(), self.before)

    def test_real_two_pass_preserves_duration_and_meets_requested_loudness(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg unavailable")
        source = self.root / "varying.wav"
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=12.037", "-af", "volume='if(lt(t,4),0.2,if(lt(t,8),2,0.6))':eval=frame",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(source)])
        before = source.read_bytes()
        for target in (-18, -26):
            output = self.root / f"normalized-{target}.wav"
            report = audio.normalize_soundtrack(source, output, 12.037, target)
            measured = audio.measure_loudness(output, target)
            probe = audio.audio_probe(output)
            self.assertEqual(report["method"], "ffmpeg_measured_two_pass_loudnorm")
            self.assertEqual(report["requested_mode"], "linear")
            self.assertEqual(report["applied_offset_db"], 0)
            self.assertLess(abs(measured["integrated_lufs"] - target), 0.25)
            self.assertLessEqual(measured["true_peak_dbfs"], -1)
            self.assertLessEqual(abs(probe["duration_seconds"] - 12.037), 2 / 48000)
            self.assertEqual((probe["sample_rate"], probe["channels"]), (48000, 2))
            previous = output.read_bytes()
            with self.assertRaisesRegex(ValueError, "output already exists"):
                audio.normalize_soundtrack(source, output, 12.037, target)
            self.assertEqual(output.read_bytes(), previous)
            self.assertEqual(source.read_bytes(), before)

    def test_nonfinite_normalization_does_not_write_an_output(self):
        output = self.root / "never.wav"
        with patch.object(audio, "_loudness_analysis", return_value={"input_i": "-inf", "input_lra": 0,
                "input_tp": "-inf", "input_thresh": "-inf", "target_offset": "inf"}):
            with self.assertRaisesRegex(ValueError, "finite loudness"):
                audio.normalize_soundtrack(self.source, output, 1, -18)
        self.assertFalse(output.exists())

    def test_peak_limited_two_pass_requests_dynamic_mode_and_measured_offset(self):
        raw = {"input_i": -32, "input_lra": 15, "input_tp": -3,
            "input_thresh": -42, "target_offset": 0.7}
        with (patch.object(audio, "_loudness_analysis", return_value=raw),
              patch.object(audio, "run_command") as run):
            report = audio.normalize_soundtrack(self.source, self.root / "normalized.wav", 1, -18)
        self.assertEqual(report["requested_mode"], "dynamic_peak_limited")
        argv = run.call_args.args[0]
        filters = argv[argv.index("-af") + 1]
        self.assertIn("linear=false", filters)
        self.assertIn("offset=0.7", filters)
        self.assertIn("TP=-1.5", filters)
        self.assertIn("-n", argv)
        self.assertNotIn("apad", filters)
        self.assertTrue(filters.endswith("aresample=48000,asetpts=N/SR/TB"))

    def test_dynamic_normalization_preserves_fractional_tail_samples(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg unavailable")
        source = self.root / "dynamic.wav"
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-f", "lavfi", "-i",
            "sine=frequency=440:duration=12.037", "-af",
            "volume='if(lt(t,0.1),7,0.2)':eval=frame", "-ar", "48000", "-ac", "2",
            "-c:a", "pcm_s24le", str(source)])
        before = source.read_bytes()
        output = self.root / "dynamic-normalized.wav"
        report = audio.normalize_soundtrack(source, output, 12.037, -18)
        self.assertEqual(report["requested_mode"], "dynamic_peak_limited")
        probe = audio.audio_probe(output)
        self.assertLessEqual(abs(probe["duration_seconds"] - 12.037), 2 / 48000)
        # A pad after loudnorm would restore duration but erase the actual tail.
        tail = self.root / "tail.wav"
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-i", str(output), "-ss", "12.02",
            "-acodec", "pcm_s16le", str(tail)])
        with wave.open(str(tail)) as stream:
            self.assertTrue(any(stream.readframes(stream.getnframes())))
        self.assertEqual(source.read_bytes(), before)

    def test_dynamic_flush_does_not_hide_a_short_input(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg unavailable")
        raw = {"input_i": -32, "input_lra": 15, "input_tp": -3,
            "input_thresh": -42, "target_offset": 0.7}
        output = self.root / "still-short.wav"
        before = self.source.read_bytes()
        with patch.object(audio, "_loudness_analysis", return_value=raw):
            audio.normalize_soundtrack(self.source, output, 3.05, -18)
        self.assertAlmostEqual(audio.audio_probe(output)["duration_seconds"], 3, places=5)
        self.assertEqual(self.source.read_bytes(), before)

    def test_readback_rejects_cross_job_changed_size_or_missing_output(self):
        result, _ = self.prepare()
        with self.assertRaisesRegex(ValueError, "readback"):
            audio.music_state(self.job, "different")
        path = Path(result["soundtrack_path"])
        original = path.read_bytes()
        path.write_bytes(original + b"different")
        with self.assertRaisesRegex(ValueError, "readback"):
            audio.music_state(self.job, "sha")
        path.unlink()
        with self.assertRaisesRegex(ValueError, "readback"):
            audio.music_state(self.job, "sha")

    def test_bridge_music_is_fixed_app_command_not_arbitrary_tool(self):
        params = {"workspace_root": str(self.root), "plan_path": str(self.job / "assembly-plan.json"),
            "plan_sha256": "sha", "music_path": str(self.source), "options": self.options}
        with patch.object(audio, "prepare_music", return_value={"status": "prepared"}) as prepare:
            self.assertEqual(bridge._command({"command": "prepare_openmontage_music", "params": params}), {"status": "prepared"})
            with self.assertRaisesRegex(bridge.BlueprintError, "only"):
                bridge._command({"command": "prepare_openmontage_music", "params": {**params, "shell": "no"}})
        prepare.assert_called_once()

    def test_unknown_upstream_tool_is_never_executed(self):
        with patch.object(audio.subprocess, "run") as run:
            with self.assertRaises(KeyError):
                audio.upstream_audio(self.root, "download", {})
        run.assert_not_called()
