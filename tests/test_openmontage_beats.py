import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

from scripts import openmontage_beats as beats
from scripts import openmontage_rhythm as rhythm
from scripts import macos_app_bridge as bridge
from scripts.openmontage_resolve import _canonical_sha256
from tests.test_openmontage_rhythm import documents


def analysis(times=(2.0, 4.5, 6.5)):
    return {"method": beats.METHOD, "estimated_bpm": 120,
        "accuracy": "estimated_events_not_verified_audible_beats",
        "events": [{"time_seconds": time, "onset_strength": 1} for time in times]}


class BeatTimingTests(unittest.TestCase):
    def test_real_events_are_distinct_from_energy_and_original_evidence_is_preserved(self):
        original = documents()
        before = copy.deepcopy(original)
        revised, changed = rhythm.retime_beat_documents(original, analysis(), 25)
        self.assertEqual((revised, changed), rhythm.retime_beat_documents(original, analysis(), 25))
        self.assertEqual(original, before)
        self.assertEqual(revised["asset_manifest"], original["asset_manifest"])
        self.assertTrue(changed)
        self.assertNotIn("energy_rhythm", revised["edit_decisions"]["metadata"])
        metadata = revised["edit_decisions"]["metadata"]["beat_rhythm"]
        self.assertEqual(metadata["frame_alignment"], "planned_grid_requires_native_readback")
        for row in changed:
            self.assertNotIn("energy_step_lufs", row)
            self.assertGreater(row["beat_onset_strength"], 0)
            self.assertAlmostEqual(row["new_seconds"] * 25, round(row["new_seconds"] * 25))
        self.assertEqual(revised["scene_plan"]["scenes"][-1]["end_seconds"], 7.2)
        for cut in revised["edit_decisions"]["cuts"]:
            self.assertEqual(cut["in_seconds"], 10)
            self.assertLessEqual(cut["out_seconds"], 15)

    def test_ntsc_grid_nearest_event_and_subframe_duplicates(self):
        revised, changed = rhythm.retime_beat_documents(documents(), analysis((2.111, 2.112, 4.777, 6.5)), 59.94)
        self.assertTrue(changed)
        for row in changed:
            self.assertAlmostEqual(row["new_seconds"] * 59.94, round(row["new_seconds"] * 59.94), places=7)
        self.assertEqual(revised["brief"]["target_duration_seconds"], 7.2)

    def test_minimums_and_source_ranges_are_not_relaxed_to_force_alignment(self):
        original = documents((2.5, 5, 7.5))
        original["scene_plan"]["metadata"] = {"slots": [{"id": f"s{i}", "min_duration": 2.5} for i in range(3)]}
        with self.assertRaisesRegex(ValueError, "original pacing"):
            rhythm.retime_beat_documents(original, analysis(), 25)
        original = documents()
        original["asset_manifest"]["assets"][0]["source_out_seconds"] = 12.4
        _, changed = rhythm.retime_beat_documents(original, analysis((2.7, 4.5, 6.5)), 25)
        self.assertNotIn(1, [row["boundary_index"] for row in changed])

    def test_empty_distant_or_zero_strength_points_do_not_create_fake_variant(self):
        for data in [analysis(()), analysis((0.1, 0.2, 6.5)),
                     {**analysis(), "events": [{"time_seconds": 2, "onset_strength": 0}]}]:
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "original pacing"):
                rhythm.retime_beat_documents(documents(), data, 25)

    def test_malformed_events_and_frame_rates_are_rejected(self):
        for rate in [True, 0, float("nan"), float("inf")]:
            with self.assertRaisesRegex(ValueError, "frame rate"):
                rhythm.retime_beat_documents(documents(), analysis(), rate)
        for rows in [[{"time_seconds": -1, "onset_strength": 1}],
                     [{"time_seconds": 2, "onset_strength": float("nan")}],
                     [{"time_seconds": True, "onset_strength": 1}],
                     [{"time_seconds": 2, "onset_strength": 2}],
                     list(reversed(analysis()["events"])), analysis()["events"] * 2]:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "ordered finite"):
                rhythm.retime_beat_documents(documents(), {**analysis(), "events": rows}, 25)

    def test_reference_remains_unretimed_and_unmodified(self):
        original = documents()
        original["brief"]["reference_material"] = "reference.mp4"
        before = copy.deepcopy(original)
        with self.assertRaisesRegex(ValueError, "reference pacing"):
            rhythm.retime_beat_documents(original, analysis(), 25)
        self.assertEqual(original, before)


class BeatPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.job = self.root / "work/openmontage-app-original"
        self.job.mkdir(parents=True)
        self.new = self.root / "work/openmontage-app-new"
        self.new.mkdir()
        self.documents = documents()
        for name, value in self.documents.items():
            (self.job / (name + ".json")).write_text(json.dumps(value))
        self.plan = {"edit_decisions_sha256": _canonical_sha256(self.documents["edit_decisions"])}
        self.music = self.job / "music-test/operation.json"
        self.music.parent.mkdir()
        self.soundtrack = self.music.parent / "Soundtrack.wav"
        self.music.write_text(json.dumps({"source_path": str(self.root / "owned.wav"), "offset_seconds": 1.25,
            "options": {"loop": False, "fade_in_seconds": 0.1, "fade_out_seconds": 0.2, "target_lufs": -18}}))
        self.prepare = Mock(return_value={"plan_path": str(self.new / "assembly-plan.json"),
            "plan_sha256": "newsha", "status": "assembly_plan_ready"})

    def call(self, **kwargs):
        with (patch.object(rhythm, "load_job", return_value=(self.job, self.plan, {"timeline_fps": 25, **kwargs.get("receipt", {})})),
              patch.object(rhythm, "checked_picture", return_value=kwargs.get("picture", {})),
              patch.object(rhythm, "music_state", return_value={"music_receipt_path": kwargs.get("music_path", str(self.music)),
                  "soundtrack_path": str(self.soundtrack)}),
              patch.object(rhythm, "detect_beats", return_value=analysis()) as detect,
              patch.object(rhythm, "validate_documents") as validate):
            if kwargs.get("detect_error"):
                detect.side_effect = ValueError("no useful detected beats")
            value = rhythm.prepare_beat_rhythm(self.root, "plan", "originalsha", str(self.music), self.prepare)
        return value, detect, validate

    def test_bound_prepared_soundtrack_is_analyzed_once_and_new_job_copies_no_approval(self):
        before = {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()}
        value, detect, validate = self.call()
        detect.assert_called_once_with(self.soundtrack)
        self.assertEqual(validate.call_count, 2)
        self.assertEqual({p.name for p in self.new.iterdir()}, {"beat-analysis.json", "beat-rhythm.json"})
        marker = value["rhythm_variant"]
        self.assertEqual(marker["music_request"]["offset_seconds"], 1.25)
        self.assertEqual(marker["audio_review"], "audio_not_reviewed")
        self.assertFalse(marker["final_film"])
        state = rhythm.rhythm_state(self.new, "newsha")
        self.assertEqual(state["rhythm_method"], "estimated_beat_events_on_nominal_frame_grid")
        self.assertNotIn("picture_check_status", state)
        self.assertEqual(before, {p: p.read_bytes() for p in self.job.rglob("*") if p.is_file()})

    def test_failed_detection_and_existing_gates_stop_before_preparation(self):
        for kwargs in [{"picture": None}, {"music_path": "stale"}, {"receipt": {"style_variant": True}}, {"detect_error": True}]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.call(**kwargs)
        (self.job / "music-apply-attempt.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "before music import"):
            self.call()
        self.prepare.assert_not_called()
        self.assertEqual(list(self.new.iterdir()), [])

    def test_both_marker_types_are_not_silently_combined(self):
        self.call()
        (self.new / "energy-rhythm.json").write_text((self.new / "beat-rhythm.json").read_text())
        with self.assertRaisesRegex(ValueError, "conflicting"):
            rhythm.rhythm_state(self.new, "newsha")

    def test_closed_app_command_reuses_full_prepare_gate_and_never_execute(self):
        params = {"workspace_root": str(self.root), "plan_path": "plan", "plan_sha256": "sha", "music_receipt_path": "music"}
        with patch.object(rhythm, "prepare_beat_rhythm", return_value={"status": "prepared"}) as prepare:
            self.assertEqual(bridge._command({"command": "prepare_openmontage_beat_rhythm", "params": params}), {"status": "prepared"})
            for invalid in [{**params, "execute": True}, {k: v for k, v in params.items() if k != "music_receipt_path"}]:
                with self.assertRaises(bridge.BlueprintError):
                    bridge._command({"command": "prepare_openmontage_beat_rhythm", "params": invalid})
            prepare.assert_called_once()


@unittest.skipUnless(importlib.util.find_spec("librosa"), "optional librosa beat runtime is not installed")
class ActualBeatDetectorTests(unittest.TestCase):
    def wav(self, root, samples):
        import numpy as np
        path = root / "test.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1); output.setsampwidth(2); output.setframerate(22050)
            output.writeframes((np.asarray(samples) * 30000).astype("<i2").tobytes())
        return path

    def test_actual_ffmpeg_and_librosa_detect_click_train_without_writing_source(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            samples = np.zeros(22050 * 12)
            expected = np.arange(0.5, 11.6, 0.5)
            pulse = np.random.default_rng(7).normal(0, 0.3, 441) * np.exp(-np.arange(441) / 80)
            for time in expected:
                start = int(time * 22050)
                samples[start:start + len(pulse)] = pulse
            source = self.wav(root, samples)
            before = source.read_bytes()
            result = beats.detect_beats(source)
            self.assertEqual(source.read_bytes(), before)
            self.assertGreaterEqual(len(result["events"]), 18)
            self.assertTrue(100 < result["estimated_bpm"] < 140, result["estimated_bpm"])
            errors = [min(abs(time - row["time_seconds"]) for time in expected) for row in result["events"]]
            self.assertLess(max(errors), 0.05)
            self.assertEqual(result["audio_review"], "audio_not_reviewed")
            revised, changed = rhythm.retime_beat_documents(documents(), result, 25)
            self.assertTrue(changed)
            self.assertEqual(revised["asset_manifest"], documents()["asset_manifest"])

    def test_silence_and_decode_error_are_not_beats(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as temp:
            source = self.wav(Path(temp), np.zeros(22050 * 5))
            with self.assertRaisesRegex(ValueError, "足够节拍"):
                beats.detect_beats(source)
            with patch.object(beats.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"bad audio")):
                with self.assertRaisesRegex(ValueError, "decoding failed"):
                    beats.detect_beats(source)

    def test_missing_optional_runtime_has_actionable_error(self):
        import sys
        with patch.dict(sys.modules, {"librosa": None}), self.assertRaisesRegex(ValueError, "requirements-macos-beats"):
            beats.detect_beats(Path("/not-used.wav"))
