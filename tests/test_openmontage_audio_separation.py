import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import openmontage_audio as audio
from scripts import openmontage_audio_separation as separator


class AudioSeparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def binding(self):
        root = self.root / ".montage-release/runtimes/audio-separation/test"
        (root / "bin").mkdir(parents=True)
        (root / "bin/python").write_text("fixture")
        (root / "pyvenv.cfg").write_text("fixture")
        (root / "models").mkdir()
        (root / "models" / separator.MODEL_FILE).write_bytes(b"fixture checkpoint, never executed")
        lock, _, artifact = separator.runtime_inputs(self.root)
        resolved = {name: item["version"] for name, item in separator.locked_packages(lock).items()}
        record = {"format": separator.RUNTIME_FORMAT, "runtime_root": str(root),
                  "packages": separator.PACKAGES, "model_file": separator.MODEL_FILE,
                  "lock_sha256": separator.hashlib.sha256(lock.read_bytes()).hexdigest(),
                  "resolved_packages": resolved,
                  "demucs_wheel_sha256": artifact["demucs_wheel"]["sha256"]}
        separator.write_json(root / "RUNTIME.json", record)
        (self.root / "audio_separation").mkdir()
        separator.write_json(self.root / "audio_separation/runtime-current.json", record)
        return root, record

    def wav(self, path, *, frames=4410, rate=44100, codec="pcm_f32le", channels=2):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe unavailable")
        audio.run_command(["ffmpeg", "-v", "error", "-n", "-f", "lavfi", "-i",
                           f"sine=frequency=330:sample_rate={rate}:duration={frames / rate}",
                           "-ac", str(channels), "-c:a", codec, str(path)])

    def test_fixed_requirements_match_adapter(self):
        path = Path(__file__).resolve().parents[1] / "requirements-macos-separation.txt"
        actual = dict(line.split("==") for line in path.read_text().splitlines()
                      if line and not line.startswith("#"))
        self.assertEqual(actual, separator.PACKAGES)
        lock, _, artifact = separator.runtime_inputs(self.root)
        selected = separator.locked_packages(lock)
        self.assertEqual({name: selected[name]["version"] for name in separator.PACKAGES},
                         separator.PACKAGES)
        self.assertEqual(len(selected), 28)
        self.assertEqual(separator.hashlib.sha256(lock.read_bytes()).hexdigest(),
                         artifact["transitive_lock"]["sha256"])

    def test_lock_rejects_unhashed_or_conflicting_packages(self):
        path = self.root / "bad.lock"
        path.write_text("demucs==4.0.1\n")
        with self.assertRaisesRegex(ValueError, "fixed version and SHA"):
            separator.locked_packages(path)

    def test_absent_runtime_requires_setup_without_writing(self):
        with self.assertRaisesRegex(ValueError, "prepare"):
            separator.runtime(self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_setup_requires_exact_confirmation_before_creating_environment(self):
        for value in (False, None, 1, "true"):
            with self.assertRaisesRegex(ValueError, "confirmation"):
                separator.setup_runtime(self.root, Path("/not/python"), allow_downloads=value)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_valid_runtime_is_owned_and_not_hashed(self):
        _, record = self.binding()
        real = separator.hashlib.sha256
        def guarded(value=b""):
            if value == b"fixture checkpoint, never executed":
                raise AssertionError("inference must not hash models")
            return real(value)
        with patch.object(separator.hashlib, "sha256", side_effect=guarded):
            self.assertEqual(separator.runtime(self.root), record)

    def test_legacy_runtime_remains_readable_without_claiming_new_lock(self):
        root, record = self.binding()
        legacy = {key: value for key, value in record.items()
                  if key not in {"lock_sha256", "resolved_packages", "demucs_wheel_sha256"}}
        legacy["format"] = separator.LEGACY_RUNTIME_FORMAT
        separator.write_json(root / "RUNTIME.json", legacy)
        separator.write_json(self.root / "audio_separation/runtime-current.json", legacy)
        self.assertEqual(separator.runtime(self.root), legacy)

    def test_missing_model_rejects_runtime(self):
        root, _ = self.binding()
        (root / "models" / separator.MODEL_FILE).unlink()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            separator.runtime(self.root)

    def test_redirected_checkpoint_rejected(self):
        root, _ = self.binding()
        path = root / "models" / separator.MODEL_FILE
        path.unlink()
        other = self.root / "other-model"
        other.write_bytes(b"fixture")
        path.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            separator.runtime(self.root)

    def test_changed_pointer_and_runtime_receipt_rejected(self):
        root, record = self.binding()
        for key, value in (("packages", {"demucs": "wrong"}), ("runtime_root", str(self.root)),
                           ("model_file", "other.th"), ("format", "wrong")):
            altered = {**record, key: value}
            separator.write_json(self.root / "audio_separation/runtime-current.json", altered)
            with self.assertRaises(ValueError):
                separator.runtime(self.root)
        separator.write_json(self.root / "audio_separation/runtime-current.json", record)
        separator.write_json(root / "RUNTIME.json", {**record, "extra": True})
        with self.assertRaises(ValueError):
            separator.runtime(self.root)

    def test_failed_setup_retains_old_pointer_and_failed_attempt(self):
        _, _ = self.binding()
        pointer = self.root / "audio_separation/runtime-current.json"
        before = pointer.read_bytes()
        with patch.object(separator.subprocess, "run", return_value=subprocess.CompletedProcess([], 2)):
            with self.assertRaisesRegex(ValueError, "setup exited 2"):
                separator.setup_runtime(self.root, Path("/not/python"), allow_downloads=True)
        self.assertEqual(pointer.read_bytes(), before)
        failures = list((self.root / ".montage-release/runtimes/audio-separation").glob("*/SETUP_FAILED.json"))
        self.assertEqual(len(failures), 1)

    def test_setup_refuses_redirected_output_before_subprocess(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "audio_separation").symlink_to(outside, target_is_directory=True)
        with patch.object(separator.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "storage"):
                separator.setup_runtime(self.root, Path("/python"), allow_downloads=True)
            run.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

    def test_runtime_inspection_absent_has_no_installation_side_effect(self):
        result = separator.inspect_runtime(self.root)
        self.assertFalse(result["available"])
        self.assertEqual(list(self.root.iterdir()), [])
        self.binding()
        self.assertTrue(separator.inspect_runtime(self.root)["available"])

    def test_bridge_runtime_setup_requires_closed_parameters_and_permission(self):
        from scripts import macos_app_bridge as bridge
        with patch.object(separator, "setup_runtime", return_value={}) as setup:
            params = {"workspace_root": str(self.root), "base_python": "/selected/python", "allow_downloads": True}
            bridge._command({"command": "prepare_openmontage_audio_separation_runtime", "params": params})
            setup.assert_called_once_with(self.root, Path("/selected/python"), allow_downloads=True)
            with self.assertRaises(bridge.BlueprintError):
                bridge._command({"command": "prepare_openmontage_audio_separation_runtime",
                                 "params": {**params, "model_url": "https://bad.invalid"}})

    def test_successful_worker_cannot_forge_a_shorter_range(self):
        self.binding()
        source = self.root / "source.wav"
        self.wav(source)
        output = self.root / "short"

        def run_worker(*args, **kwargs):
            separator.write_json(output / "worker-result.json", {"sources": separator.SOURCE_NAMES,
                                 "sample_rate": 44100, "frames": 2205})
            return subprocess.CompletedProcess([], 0)

        with (patch.object(audio, "audio_probe", return_value={"duration_seconds": 0.1}),
              patch.object(audio, "run_command"), patch.object(separator.subprocess, "run", side_effect=run_worker)):
            with self.assertRaisesRegex(ValueError, "unexpected"):
                separator.separate_audio(self.root, source, output)
        self.assertNotIn("stems", json.loads((output / "operation.json").read_text()))

    def test_environment_does_not_disable_safe_loading_or_modify_parent(self):
        with patch.dict(separator.os.environ, {"TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD": "1", "PYTHONPATH": "bad",
                                              "PIP_INDEX_URL": "bad", "PATH": "/bin"}):
            env = separator.clean_environment()
            self.assertNotIn("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD", env)
            self.assertNotIn("PYTHONPATH", env)
            self.assertNotIn("PIP_INDEX_URL", env)
            self.assertEqual(env["PATH"], "/bin")
            self.assertEqual(separator.os.environ["TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD"], "1")

    def test_both_stems_have_exact_sample_range(self):
        output = self.root / "stems"
        output.mkdir()
        for name in ("vocals", "accompaniment"):
            self.wav(output / (name + ".wav"))
        result = separator.validate_outputs(output, 4410)
        self.assertEqual(set(result), {"vocals", "accompaniment"})
        self.assertEqual(result["accompaniment"]["probe"]["sample_rate"], 44100)
        with self.assertRaisesRegex(ValueError, "sample range"):
            separator.validate_outputs(output, 10000)

    def test_missing_or_wrong_stem_not_accepted(self):
        output = self.root / "stems"
        output.mkdir()
        self.wav(output / "vocals.wav")
        with self.assertRaisesRegex(ValueError, "both"):
            separator.validate_outputs(output, 4410)
        self.wav(output / "accompaniment.wav", codec="pcm_s16le")
        with self.assertRaisesRegex(ValueError, "sample range"):
            separator.validate_outputs(output, 4410)

    def test_separation_refuses_old_output_before_worker(self):
        self.binding()
        source = self.root / "source.wav"
        self.wav(source)
        output = self.root / "existing"
        output.mkdir()
        (output / "old.txt").write_text("preserve")
        with patch.object(separator.subprocess, "run") as run:
            with patch.object(audio, "audio_probe", return_value={}):
                with self.assertRaises(FileExistsError):
                    separator.separate_audio(self.root, source, output)
            run.assert_not_called()
        self.assertEqual((output / "old.txt").read_text(), "preserve")

    def test_worker_failure_has_no_fullmix_fallback_or_source_write(self):
        self.binding()
        source = self.root / "source.wav"
        self.wav(source)
        before = source.read_bytes()
        output = self.root / "failed"
        with (patch.object(audio, "audio_probe", return_value={"duration_seconds": 0.1}),
              patch.object(audio, "run_command") as decode,
              patch.object(separator.subprocess, "run", return_value=subprocess.CompletedProcess([], 3))):
            with self.assertRaisesRegex(ValueError, "separator exited 3"):
                separator.separate_audio(self.root, source, output)
        self.assertEqual(source.read_bytes(), before)
        value = json.loads((output / "operation.json").read_text())
        self.assertEqual(value["status"], "failed_requires_inspection")
        self.assertEqual(value["audio_review"], "audio_not_reviewed")
        self.assertNotIn("stems", value)
        self.assertFalse((output / "accompaniment.wav").exists())
        self.assertIn("-n", decode.call_args.args[0])

    def test_non_reference_separation_and_non_boolean_refused(self):
        for options in ({"remove_vocals": True}, {"reference_audio": True, "remove_vocals": "yes"}):
            with patch.object(audio, "load_job") as load:
                with self.assertRaisesRegex(ValueError, "explicit reference"):
                    audio.prepare_music(self.root, "plan", "sha", "source", {}, **options)
                load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
