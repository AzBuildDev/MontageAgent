import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np

from scripts import openmontage_rhythm_qc as qc
from scripts import openmontage_preview as preview


class BeatQCTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.job = Path(temporary.name).resolve() / "openmontage-app-test"
        self.job.mkdir()
        self.request = {"source_path": "/original.wav", "offset_seconds": 1.25,
            "fade_in_seconds": 0.5, "fade_out_seconds": 1, "target_lufs": -18}
        self.marker = {"job_id": self.job.name, "plan_sha256": "sha", "method": qc.METHOD,
            "music_request": self.request, "changes": [{"boundary_index": 1, "new_seconds": 2.0}]}
        self.write("beat-rhythm.json", self.marker)
        self.shots = [{"record_in_seconds": 0}, {"record_in_seconds": 2.0}]
        self.write("assembly-plan.json", {"plan_sha256": "sha", "shots": self.shots})
        self.write("beat-analysis.json", {"events": [{"time_seconds": 2.002}]})
        self.receipt = {"timeline_fps": 59.94, "timeline_items": [{"start": 216000, "end": 216240}], "shots": self.shots}
        self.basis = {"current": {"start_frame": 216000}, "candidates": [
            {"record_start_frame": 216000}, {"record_start_frame": 216120}]}
        directory = self.job / "music-test"
        directory.mkdir()
        self.wav = directory / "Soundtrack.wav"
        self.wav.write_bytes(b"fixture")
        self.music = {"job_id": self.job.name, "plan_sha256": "sha", "status": "soundtrack_ready_for_listening",
            "receipt_path": str(directory / "operation.json"), "soundtrack_path": str(self.wav),
            "technical_probe": {"size_bytes": 7}, "source_path": "/original.wav", "offset_seconds": 1.25,
            "options": {"fade_in_seconds": 0.5, "fade_out_seconds": 1, "target_lufs": -18, "loop": False}}
        self.save_music()

    def write(self, name, value):
        (self.job / name).write_text(json.dumps(value))

    def save_music(self):
        self.write("music-current.json", self.music)
        Path(self.music["receipt_path"]).write_text(json.dumps(self.music))

    def final(self):
        directory = self.job / "final-test"
        directory.mkdir()
        movie = directory / "Film.mp4"
        movie.write_bytes(b"fixture film")
        return {"job_id": self.job.name, "plan_sha256": "sha", "receipt_path": str(directory / "operation.json"),
            "status": "rendered_pending_review", "audio_mode": "prepared_music", "output_path": str(movie),
            "output_size": movie.stat().st_size, "output_mtime_ns": movie.stat().st_mtime_ns,
            "render_basis": self.basis, "final_film": False, "audio_review": "audio_not_reviewed"}

    def save_final(self, value):
        self.write("final-current.json", value)
        Path(value["receipt_path"]).write_text(json.dumps(value))

    def test_native_all_boundaries_use_actual_ntsc_rate_and_detect_one_frame_error(self):
        result = qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["boundary_count"], 1)
        self.assertEqual(result["boundaries"][0]["planned_frame"], 120)
        self.basis["candidates"][1]["record_start_frame"] += 1
        result = qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)
        self.assertEqual(result["status"], "cut_mismatch")
        self.assertEqual(result["maximum_error_frames"], 1)

    def test_missing_candidates_changed_marker_or_empty_events_never_pass(self):
        with self.assertRaisesRegex(ValueError, "every cut"):
            qc.native_cut_check(self.job, self.receipt, {**self.basis, "candidates": []}, self.marker)
        marker = copy.deepcopy(self.marker)
        marker["changes"][0]["new_seconds"] = 2.5
        with self.assertRaisesRegex(ValueError, "boundary"):
            qc.native_cut_check(self.job, self.receipt, self.basis, marker)
        self.write("beat-analysis.json", {"events": []})
        with self.assertRaisesRegex(ValueError, "events"):
            qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)

    def dissolve(self):
        return {"after_cut": 1, "kind": "cross_dissolve", "at_frame": 216120,
            "start_frame": 216114, "end_frame": 216126, "duration_frames": 12}

    def test_dissolve_midpoint_is_distinct_from_hard_cut_and_keeps_exact_timing(self):
        self.receipt["effects_variant"] = {"effects": [self.dissolve()]}
        result = qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["transition_boundary_count"], 1)
        self.assertEqual(result["boundaries"][0]["boundary_kind"], "cross_dissolve_midpoint")
        self.assertEqual(result["boundaries"][0]["transition_start_frame"], 114)
        self.assertEqual(result["boundaries"][0]["transition_end_frame"], 126)
        self.assertEqual(result["boundaries"][0]["error_frames"], 0)
        self.receipt.pop("effects_variant")
        hard = qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)
        self.assertEqual(hard["transition_boundary_count"], 0)
        self.assertEqual(hard["boundaries"][0]["boundary_kind"], "hard_cut")

    def test_changed_duplicate_and_out_of_scope_dissolves_do_not_pass(self):
        for key, value in (("at_frame", 216121), ("start_frame", 216113),
                           ("end_frame", 216127), ("kind", "wipe"), ("after_cut", 2)):
            self.receipt["effects_variant"] = {"effects": [{**self.dissolve(), key: value}]}
            with self.subTest(key=key), self.assertRaises(ValueError):
                qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)
        self.receipt["effects_variant"] = {"effects": [self.dissolve(), self.dissolve()]}
        with self.assertRaisesRegex(ValueError, "duplicate"):
            qc.native_cut_check(self.job, self.receipt, self.basis, self.marker)

    def test_every_music_parameter_and_loop_invalidates_original_beat_binding(self):
        self.assertEqual(qc.music_binding(self.job, "sha", self.marker)["status"], "bound")
        for key, changed in [("source_path", "/new.wav"), ("offset_seconds", 2.0),
                             ("fade_in_seconds", 1), ("fade_out_seconds", 2), ("target_lufs", -20), ("loop", True)]:
            original = copy.deepcopy(self.music)
            target = self.music if key in {"source_path", "offset_seconds"} else self.music["options"]
            target[key] = changed
            self.save_music()
            self.assertEqual(qc.alignment_state(self.job, "sha")["rhythm_alignment"]["status"], "music_changed")
            self.music = original
            self.save_music()

    def test_old_outputs_remain_unverified_and_nonbeat_tasks_do_not_decode_audio(self):
        self.save_final(self.final())
        self.assertEqual(qc.alignment_state(self.job, "sha")["rhythm_alignment"]["status"], "pending_final_check")
        (self.job / "beat-rhythm.json").unlink()
        with patch.object(qc, "audio_window", side_effect=AssertionError("no beat decoding")):
            self.assertIsNone(qc.check_final(self.job, "sha", {}, {}))
            self.assertEqual(qc.alignment_state(self.job, "sha"), {})

    def test_saved_check_is_bound_to_music_receipt_output_and_pending_status(self):
        final = self.final()
        samples = np.random.default_rng(1).normal(size=32000)
        with patch.object(qc, "audio_window", return_value=samples):
            final["rhythm_alignment"] = qc.check_final(self.job, "sha", self.receipt, final)
        self.save_final(final)
        self.assertEqual(qc.alignment_state(self.job, "sha")["rhythm_alignment"]["status"], "verified_sampled_timing")
        self.assertFalse(final["final_film"])
        self.assertEqual(final["audio_review"], "audio_not_reviewed")
        self.assertFalse((self.job / "final-review-current.json").exists())
        final["status"] = "failed_requires_inspection"
        self.save_final(final)
        self.assertEqual(qc.alignment_state(self.job, "sha")["rhythm_alignment"]["status"], "pending_inspection")
        final["status"] = "rendered_pending_review"
        final["rhythm_alignment"]["music_binding"]["music_receipt_path"] = "/old/operation.json"
        self.save_final(final)
        self.assertEqual(qc.alignment_state(self.job, "sha")["rhythm_alignment"]["status"], "pending_final_check")
        Path(final["output_path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            qc.alignment_state(self.job, "sha")

    def test_one_job_refresh_reuses_only_its_freshly_verified_receipt(self):
        final = self.final(); self.save_final(final)
        verified = []
        with patch.object(preview, 'load_final_receipt', wraps=preview.load_final_receipt) as load:
            state = preview.final_state(self.job, 'sha', _verified_receipt_sink=verified)
            self.assertEqual(state['final_status'], 'rendered_pending_review')
            self.assertEqual(qc.alignment_state(self.job, 'sha', _verified_final=verified[0])['rhythm_alignment']['status'],
                             'pending_final_check')
            self.assertEqual(load.call_count, 1)
            qc.alignment_state(self.job, 'sha')
            self.assertEqual(load.call_count, 2)
        Path(final['output_path']).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            preview.final_state(self.job, 'sha', _verified_receipt_sink=[])

    def test_silent_export_and_changed_music_are_honest_nonblocking_outcomes(self):
        final = self.final()
        final["audio_mode"] = "picture_only"
        with patch.object(qc, "audio_window", side_effect=AssertionError("no decode")):
            self.assertEqual(qc.check_final(self.job, "sha", self.receipt, final)["status"], "picture_only")
            final["audio_mode"] = "prepared_music"
            self.music["offset_seconds"] = 3
            self.save_music()
            self.assertEqual(qc.check_final(self.job, "sha", self.receipt, final)["status"], "music_changed")

    def test_three_windows_cover_beginning_middle_end_and_silence_is_not_success(self):
        self.receipt["timeline_items"][0]["end"] = 216000 + 6000
        final = self.final()
        samples = np.random.default_rng(2).normal(size=96000)
        with patch.object(qc, "audio_window", return_value=samples) as decoder:
            result = qc.check_final(self.job, "sha", self.receipt, final)
        self.assertEqual(result["status"], "verified_sampled_timing")
        self.assertEqual(decoder.call_count, 6)
        self.assertEqual([row["start_seconds"] for row in result["encoded_audio_windows"]], [0, 44.05, 88.1])
        with patch.object(qc, "audio_window", return_value=np.zeros(96000)):
            self.assertEqual(qc.check_final(self.job, "sha", self.receipt, final)["status"], "audio_unverifiable")

    def test_sample_comparison_rejects_shift_wrong_music_silence_and_nonfinite(self):
        samples = np.random.default_rng(3).normal(size=32000)
        self.assertEqual(qc.compare_samples(samples, samples * 0.7, 60)["status"], "matched")
        for lag in (400, -400):
            moved = np.r_[np.zeros(lag), samples[:-lag]] if lag > 0 else np.r_[samples[-lag:], np.zeros(-lag)]
            result = qc.compare_samples(samples, moved, 60)
            self.assertEqual(result["lag_samples"], lag)
            self.assertEqual(result["status"], "audio_mismatch")
        self.assertEqual(qc.compare_samples(samples, np.random.default_rng(4).normal(size=32000), 60)["status"], "audio_mismatch")
        for data in (np.zeros(32000), np.full(32000, np.nan), samples[:100]):
            self.assertEqual(qc.compare_samples(data, data, 60)["status"], "audio_unverifiable")

    def test_real_ffmpeg_aac_decode_preserves_sample_alignment(self):
        source = self.job / "real.wav"
        encoded = self.job / "real.m4a"
        t = np.arange(16000) / 8000
        signal = (0.2 * np.sin(2 * np.pi * (220 * t + 75 * t * t)) +
                  0.05 * np.random.default_rng(6).normal(size=len(t)))
        with wave.open(str(source), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(8000)
            output.writeframes((signal * 32767).astype("<i2").tobytes())
        subprocess.run(["ffmpeg", "-v", "error", "-n", "-i", str(source), "-ar", "48000", "-c:a", "aac", "-b:a", "192k", str(encoded)], check=True, capture_output=True)
        result = qc.compare_samples(qc.audio_window(source, 0, 2), qc.audio_window(encoded, 0, 2), 60)
        self.assertEqual(result["status"], "matched")
        self.assertLessEqual(abs(result["lag_samples"]), 1)


if __name__ == "__main__":
    unittest.main()
