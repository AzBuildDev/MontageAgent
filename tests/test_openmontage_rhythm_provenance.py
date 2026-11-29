import copy
import json
from pathlib import Path
import tempfile
import unittest

from scripts import openmontage_rhythm as rhythm


def seed_rhythm(job, sha, method="beat"):
    marker = {"job_id": job.name, "plan_sha256": sha,
        "source_job_id": "original-timing-source", "source_plan_sha256": "original-sha",
        "method": "estimated_beat_events_on_nominal_frame_grid" if method == "beat"
            else "upstream_one_second_loudness_changes_not_beats",
        "changes": [{"boundary_index": 1, "old_seconds": 2.4, "new_seconds": 2.0}],
        "music_request": {"source_path": "/original.wav", "offset_seconds": 1.25,
            "fade_in_seconds": 0.5, "fade_out_seconds": 1, "target_lufs": -18},
        "status": "prepared_pending_execution", "audio_review": "audio_not_reviewed", "final_film": False}
    (job / (method + "-rhythm.json")).write_text(json.dumps(marker))
    if method == "beat":
        (job / "beat-analysis.json").write_text(json.dumps({"events": [{"time_seconds": 2.002,
            "onset_strength": 0.7}], "method": "librosa_0_11_onset_tempo_dp"}))
    return marker


class RhythmProvenanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.parent, self.child = self.root / "parent", self.root / "child"
        self.parent.mkdir()
        self.child.mkdir()

    def test_unretimed_job_does_not_acquire_timing_evidence(self):
        self.assertEqual(rhythm.rhythm_artifacts(self.parent, "sha"), {})
        rhythm.copy_rhythm_artifacts(self.parent, self.child, "sha", {})
        self.assertEqual(list(self.child.iterdir()), [])

    def test_beat_and_energy_keep_original_timing_but_require_new_child_checks(self):
        for method in ("beat", "energy"):
            with self.subTest(method=method):
                parent, child = self.root / (method + "-parent"), self.root / (method + "-child")
                parent.mkdir()
                child.mkdir()
                marker = seed_rhythm(parent, "sha", method)
                for name in ("final-current.json", "picture-check-current.json", "music-current.json"):
                    (parent / name).write_text('{"status":"verified"}')
                before = {path: path.read_bytes() for path in parent.iterdir()}
                artifacts = rhythm.rhythm_artifacts(parent, "sha")
                rhythm.copy_rhythm_artifacts(parent, child, "sha", artifacts)
                result = json.loads((child / (method + "-rhythm.json")).read_text())
                self.assertEqual(result["job_id"], child.name)
                self.assertEqual(result["variant_parent_job_id"], parent.name)
                self.assertEqual(result["source_job_id"], marker["source_job_id"])
                self.assertEqual(result["changes"], marker["changes"])
                self.assertEqual(result["music_request"], marker["music_request"])
                self.assertEqual(result["status"], "preserved_pending_fresh_check")
                self.assertFalse(result["final_film"])
                self.assertEqual(result["audio_review"], "audio_not_reviewed")
                self.assertEqual(rhythm.rhythm_state(child, "sha")["rhythm_source_job_id"], marker["source_job_id"])
                expected = {method + "-rhythm.json"} | ({"beat-analysis.json"} if method == "beat" else set())
                self.assertEqual({path.name for path in child.iterdir()}, expected)
                if method == "beat":
                    self.assertEqual(json.loads((child / "beat-analysis.json").read_text()),
                        json.loads((parent / "beat-analysis.json").read_text()))
                self.assertEqual(before, {path: path.read_bytes() for path in parent.iterdir()})
                self.assertEqual(artifacts, rhythm.rhythm_artifacts(parent, "sha"))

    def test_wrong_plan_job_method_conflicting_markers_and_missing_events_are_rejected(self):
        marker = seed_rhythm(self.parent, "sha")
        path = self.parent / "beat-rhythm.json"
        for key, value in (("plan_sha256", "other"), ("job_id", "other"),
                           ("method", "upstream_one_second_loudness_changes_not_beats")):
            path.write_text(json.dumps({**marker, key: value}))
            with self.subTest(key=key), self.assertRaises(ValueError):
                rhythm.rhythm_artifacts(self.parent, "sha")
        path.write_text(json.dumps(marker))
        (self.parent / "energy-rhythm.json").write_text(json.dumps(marker))
        with self.assertRaisesRegex(ValueError, "conflicting"):
            rhythm.rhythm_artifacts(self.parent, "sha")
        (self.parent / "energy-rhythm.json").unlink()
        (self.parent / "beat-analysis.json").write_text('{"events":[]}')
        with self.assertRaisesRegex(ValueError, "events"):
            rhythm.rhythm_artifacts(self.parent, "sha")
        (self.parent / "beat-analysis.json").unlink()
        with self.assertRaises(FileNotFoundError):
            rhythm.rhythm_artifacts(self.parent, "sha")
        self.assertFalse(list(self.child.iterdir()))

    def test_linked_analysis_or_marker_is_not_parent_owned_evidence(self):
        seed_rhythm(self.parent, "sha")
        for name in ("beat-analysis.json", "beat-rhythm.json"):
            path = self.parent / name
            owned = path.read_bytes()
            outside = self.root / name
            outside.write_bytes(owned)
            path.unlink()
            path.symlink_to(outside)
            with self.subTest(name=name), self.assertRaises(ValueError):
                rhythm.rhythm_artifacts(self.parent, "sha")
            path.unlink()
            path.write_bytes(owned)

    def test_late_marker_or_analysis_change_never_copies_stale_timing(self):
        seed_rhythm(self.parent, "sha")
        original = rhythm.rhythm_artifacts(self.parent, "sha")
        for name in original:
            changed = copy.deepcopy(original[name])
            changed["late_change"] = True
            (self.parent / name).write_text(json.dumps(changed))
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "changed"):
                rhythm.copy_rhythm_artifacts(self.parent, self.child, "sha", original)
            self.assertFalse(list(self.child.iterdir()))
            (self.parent / name).write_text(json.dumps(original[name]))


if __name__ == "__main__":
    unittest.main()
