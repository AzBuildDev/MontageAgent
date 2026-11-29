from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.editing_blueprint import canonical_sha256
from scripts.phase17_contracts import build_reference_mechanical_analysis, validate_reference_frame_review
import scripts.reference_frame_review_commit as commit_module
from scripts.reference_frame_review_commit import (
    AUDIO_STATUS,
    DEFAULT_REVIEWER,
    NEXT_ACTION,
    REVIEW_FILENAME,
    SIDECAR_FILENAME,
    UNDERSTANDING_STATUS,
    ReferenceReviewCommitError,
    commit_reference_frame_review,
)


def _interp(shot_id: str, frame_index: int, seed: str) -> dict:
    return {
        "shot_id": shot_id,
        "frame_indices": [frame_index],
        "frame_reads": [{"index": frame_index, "read": True, "observation": f"{seed} visible subject moving across frame {frame_index}"}],
        "subject": f"{seed} subject",
        "action": f"{seed} action",
        "timing": f"{seed} timing",
        "composition": f"{seed} composition",
        "movement": f"{seed} movement",
        "lighting": f"{seed} lighting",
        "quality_control": f"{seed} sharp stable",
        "editorial_use": f"{seed} opening beat",
    }


def _interpretations(seed_a: str = "a-park-walk", seed_b: str = "b-station-arrival") -> list[dict]:
    return [_interp("shot-1", 1, seed_a), _interp("shot-2", 1, seed_b)]


def _dump(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


class _Env:
    def __init__(self, root: Path):
        self.tmp = Path(root)
        self.workspace = self.tmp / "workspace"
        self.run_root = self.workspace / ".runs"
        self.media_dir = self.workspace / "media"
        self.container = self.run_root / "ref-1"
        self.frames_dir = self.container / "frames"
        self.media_dir.mkdir(parents=True)
        self.container.mkdir(parents=True)
        self.frames_dir.mkdir()
        self.source = self.media_dir / "target-reference.mov"
        self.source.write_bytes(b"target-reference-bytes-v1")
        self.frame1 = self.frames_dir / "shot-0001-frame.png"
        self.frame1.write_bytes(b"frame-bytes-1")
        self.frame2 = self.frames_dir / "shot-0002-frame.png"
        self.frame2.write_bytes(b"frame-bytes-2")
        self.mechanical = build_reference_mechanical_analysis(
            self.source,
            detected_shots=[
                {"id": "shot-1", "in_seconds": 0.0, "out_seconds": 1.0, "frames": [{"time_seconds": 0.5, "absolute_path": str(self.frame1)}]},
                {"id": "shot-2", "in_seconds": 1.0, "out_seconds": 2.0, "frames": [{"time_seconds": 1.5, "absolute_path": str(self.frame2)}]},
            ],
            ffprobe_receipt={"tool": "synthetic", "version": "fixture"},
        )
        self.mechanical_path = self.container / "reference_mechanical_analysis.json"
        self.mechanical_path.write_bytes(_dump(self.mechanical))


class ReferenceFrameReviewCommitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.env = _Env(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    _DEFAULT = object()

    def commit(self, interpretations=_DEFAULT, **kwargs):
        if interpretations is self._DEFAULT:
            interpretations = _interpretations()
        params = dict(
            workspace_root=self.env.workspace,
            run_root=self.env.run_root,
            mechanical_analysis_path=self.env.mechanical_path,
            interpretations=interpretations,
        )
        params.update(kwargs)
        return commit_reference_frame_review(**params)

    def review_path(self):
        return self.env.container / REVIEW_FILENAME

    def sidecar_path(self):
        return self.env.container / SIDECAR_FILENAME

    def assert_no_tmp(self):
        leftovers = [p for p in self.env.container.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "temporary files must not remain")

    def assert_review_valid(self):
        review = json.loads(self.review_path().read_bytes())
        validate_reference_frame_review(review, self.env.mechanical)
        return review

    # ------------------------------------------------------------- happy path

    def test_happy_path_creates_sidecar_and_review_with_closed_receipt(self):
        receipt = self.commit()
        self.assertTrue(self.review_path().is_file())
        self.assertTrue(self.sidecar_path().is_file())
        self.assert_no_tmp()
        self.assertEqual(receipt["status"], "verified")
        self.assertEqual(receipt["understanding_status"], UNDERSTANDING_STATUS)
        self.assertEqual(receipt["next_action"], NEXT_ACTION)
        self.assertEqual(receipt["audio_status"], AUDIO_STATUS)
        self.assertEqual(receipt["reviewer"], DEFAULT_REVIEWER)
        self.assertEqual(receipt["shot_count"], 2)
        self.assertEqual(receipt["frame_count"], 2)
        self.assertEqual(receipt["mechanical_analysis_sha256"], self.env.mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(receipt["reference_file_sha256"], self.env.mechanical["reference_file"]["bytes_sha256"])
        self.assertEqual(receipt["reference_frame_review_path"], str(self.review_path().resolve()))
        self.assertEqual(receipt["quality_sidecar_path"], str(self.sidecar_path().resolve()))
        review = json.loads(self.review_path().read_bytes())
        self.assertEqual(receipt["reference_frame_review_sha256"], review["reference_frame_review_sha256"])
        sidecar = json.loads(self.sidecar_path().read_bytes())
        self.assertEqual(receipt["quality_sidecar_sha256"], hashlib.sha256(self.sidecar_path().read_bytes()).hexdigest())
        self.assert_review_valid()

    def test_sidecar_is_structure_coverage_hash_gate_only(self):
        self.commit()
        sidecar = json.loads(self.sidecar_path().read_bytes())
        self.assertEqual(sidecar["gate_scope"], commit_module.SIDECAR_GATE_SCOPE)
        self.assertEqual(sidecar["status"], "verified")
        self.assertTrue(sidecar["passed"])
        self.assertEqual(sidecar["mechanical_analysis_sha256"], self.env.mechanical["reference_mechanical_analysis_sha256"])
        self.assertEqual(sidecar["frame_count"], 2)
        self.assertEqual(sidecar["shot_count"], 2)
        rows = [dict(_interp("shot-1", 1, "a-park-walk"), shot_id="shot-1"), dict(_interp("shot-2", 1, "b-station-arrival"), shot_id="shot-2")]
        self.assertEqual(sidecar["reviewed_shots_sha256"], canonical_sha256(rows))
        self.assertNotIn("reviewer", sidecar)
        self.assertNotIn("understanding_status", sidecar)

    def test_happy_path_does_not_modify_source_frames_or_mechanical(self):
        before = {
            "source": self.env.source.read_bytes(),
            "frame1": self.env.frame1.read_bytes(),
            "frame2": self.env.frame2.read_bytes(),
            "mechanical": self.env.mechanical_path.read_bytes(),
        }
        self.commit()
        self.assertEqual(self.env.source.read_bytes(), before["source"])
        self.assertEqual(self.env.frame1.read_bytes(), before["frame1"])
        self.assertEqual(self.env.frame2.read_bytes(), before["frame2"])
        self.assertEqual(self.env.mechanical_path.read_bytes(), before["mechanical"])

    def test_second_identical_commit_is_idempotent(self):
        first = self.commit()
        review_bytes = self.review_path().read_bytes()
        sidecar_bytes = self.sidecar_path().read_bytes()
        second = self.commit()
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["reference_frame_review_sha256"], first["reference_frame_review_sha256"])
        self.assertEqual(second["quality_sidecar_sha256"], first["quality_sidecar_sha256"])
        self.assertEqual(self.review_path().read_bytes(), review_bytes)
        self.assertEqual(self.sidecar_path().read_bytes(), sidecar_bytes)
        self.assert_no_tmp()
        self.assertFalse(first["idempotent"])

    def test_reviewer_is_restricted_to_default(self):
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(reviewer="other-agent")
        self.assertFalse(self.review_path().exists())
        self.assertFalse(self.sidecar_path().exists())
        receipt = self.commit(reviewer=None)
        self.assertEqual(receipt["reviewer"], DEFAULT_REVIEWER)
        self.assert_review_valid()

    # ------------------------------------------------- existing outputs

    def test_existing_different_review_fails_closed_and_preserves_file(self):
        self.commit()
        self.review_path().write_text("{}", encoding="utf-8")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertEqual(self.review_path().read_bytes(), b"{}")
        self.assert_no_tmp()

    def test_existing_different_sidecar_fails_closed(self):
        self.commit()
        self.sidecar_path().write_text("{}", encoding="utf-8")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertEqual(self.sidecar_path().read_bytes(), b"{}")
        self.assert_no_tmp()

    def test_existing_review_symlink_fails_closed_and_is_preserved(self):
        self.commit()
        target = self.env.container / "attacker-target.json"
        target.write_text("{}")
        self.review_path().unlink()
        os.symlink(str(target), str(self.review_path()))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertTrue(stat.S_ISLNK(self.review_path().lstat().st_mode))
        self.assert_no_tmp()

    def test_existing_sidecar_symlink_fails_closed(self):
        self.commit()
        target = self.env.container / "attacker-target.json"
        target.write_text("{}")
        self.sidecar_path().unlink()
        os.symlink(str(target), str(self.sidecar_path()))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertTrue(stat.S_ISLNK(self.sidecar_path().lstat().st_mode))

    def test_existing_review_hardlink_fails_closed(self):
        self.commit()
        extra = self.env.container / "review-hardlink-extra.json"
        os.link(str(self.review_path()), str(extra))
        try:
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit()
        finally:
            extra.unlink()

    def test_existing_review_directory_fails_closed(self):
        self.commit()
        self.review_path().unlink()
        self.review_path().mkdir()
        try:
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit()
        finally:
            self.review_path().rmdir()

    # ------------------------------------------------------------ path safety

    def test_mechanical_path_outside_run_root_rejected(self):
        outside = self.env.workspace / "other-mechanical.json"
        outside.write_bytes(b"{}")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(mechanical_analysis_path=outside)
        self.assertFalse(self.review_path().exists())

    def test_mechanical_path_outside_workspace_rejected(self):
        outside = self.env.tmp / "outside" / "mechanical.json"
        outside.parent.mkdir()
        outside.write_bytes(b"{}")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(mechanical_analysis_path=outside)

    def test_mechanical_path_relative_rejected(self):
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(mechanical_analysis_path=Path("relative/mechanical.json"))

    def test_run_root_outside_workspace_rejected(self):
        outside = self.env.tmp / "outside-runs"
        outside.mkdir()
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(run_root=outside)

    def test_run_root_equal_workspace_rejected(self):
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(run_root=self.env.workspace)

    def test_relative_roots_rejected(self):
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(run_root=Path(".runs"))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(workspace_root=Path("workspace"))

    def test_symlinked_workspace_or_run_root_rejected(self):
        link = self.env.tmp / "workspace-link"
        os.symlink(str(self.env.workspace), str(link))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(workspace_root=link)
        run_link = self.env.tmp / "runs-link"
        os.symlink(str(self.env.run_root), str(run_link))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(run_root=run_link)

    def test_symlink_mechanical_path_rejected(self):
        link = self.env.container / "mechanical-link.json"
        os.symlink(str(self.env.mechanical_path), str(link))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(mechanical_analysis_path=link)

    def test_symlink_container_component_rejected(self):
        real_dir = self.env.run_root / "real-ref"
        real_dir.mkdir()
        link_dir = self.env.run_root / "link-ref"
        os.symlink(str(real_dir), str(link_dir))
        fake_mech = link_dir / "reference_mechanical_analysis.json"
        fake_mech.write_bytes(b"{}")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(mechanical_analysis_path=fake_mech)

    def test_hardlinked_mechanical_rejected(self):
        extra = self.env.container / "mechanical-extra-link.json"
        os.link(str(self.env.mechanical_path), str(extra))
        try:
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit()
        finally:
            extra.unlink()

    def test_frame_outside_container_rejected(self):
        stray = self.env.run_root / "stray-frame.png"
        stray.write_bytes(b"stray-frame")
        mechanical = copy.deepcopy(self.env.mechanical)
        mechanical["detected_shots"][0]["frames"][0]["absolute_path"] = str(stray)
        mechanical["reference_mechanical_analysis_sha256"] = ""
        mechanical["reference_mechanical_analysis_sha256"] = canonical_sha256({k: v for k, v in mechanical.items() if k != "reference_mechanical_analysis_sha256"})
        self.env.mechanical_path.write_bytes(_dump(mechanical))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertFalse(self.review_path().exists())

    def test_source_symlink_rejected(self):
        target = self.env.media_dir / "real-source.mov"
        target.write_bytes(b"target-reference-bytes-v1")
        self.env.source.unlink()
        os.symlink(str(target), str(self.env.source))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()

    def test_source_regular_file_outside_workspace_allowed(self):
        outside = self.env.tmp / "external-media"
        outside.mkdir()
        source = outside / "external-reference.mov"
        source.write_bytes(b"external-reference-bytes")
        container = self.env.run_root / "ref-external"
        container.mkdir()
        frames_dir = container / "frames"
        frames_dir.mkdir()
        frame = frames_dir / "shot-0001-frame.png"
        frame.write_bytes(b"frame-bytes-external")
        mechanical = build_reference_mechanical_analysis(
            source,
            detected_shots=[{"id": "shot-1", "in_seconds": 0.0, "out_seconds": 1.0, "frames": [{"time_seconds": 0.5, "absolute_path": str(frame)}]}],
            ffprobe_receipt={"tool": "synthetic", "version": "fixture"},
        )
        mech_path = container / "reference_mechanical_analysis.json"
        mech_path.write_bytes(_dump(mechanical))
        receipt = self.commit(
            mechanical_analysis_path=mech_path,
            interpretations=[_interp("shot-1", 1, "e-external-lot")],
        )
        self.assertEqual(receipt["shot_count"], 1)
        self.assertEqual(receipt["frame_count"], 1)
        review = json.loads((container / REVIEW_FILENAME).read_bytes())
        validate_reference_frame_review(review, mechanical)
        self.assertTrue((container / SIDECAR_FILENAME).is_file())

    # -------------------------------------------------------- interpretations

    def test_interpretations_json_string_rejected(self):
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=json.dumps(_interpretations()))

    def test_interpretations_non_list_rejected(self):
        for bad in (None, {}, "[]", 42):
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=bad)

    def test_missing_or_extra_shot_rejected(self):
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=_interpretations()[:1])
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=_interpretations() + [_interp("shot-3", 1, "z-extra")])

    def test_wrong_shot_order_rejected(self):
        interps = _interpretations()[::-1]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_unknown_shot_id_rejected(self):
        interps = _interpretations()
        interps[0]["shot_id"] = "shot-unknown"
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_missing_shot_id_rejected(self):
        interps = _interpretations()
        del interps[0]["shot_id"]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_missing_frame_index_rejected(self):
        interps = _interpretations()
        interps[0]["frame_indices"] = []
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_extra_or_duplicate_frame_index_rejected(self):
        interps = _interpretations()
        interps[0]["frame_indices"] = [1, 2]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_indices"] = [1, 1]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_indices"] = [True]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_missing_or_duplicate_frame_read_rejected(self):
        interps = _interpretations()
        interps[0]["frame_reads"] = []
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_reads"] = [dict(interps[0]["frame_reads"][0]), dict(interps[0]["frame_reads"][0])]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_frame_read_index_mismatch_rejected(self):
        interps = _interpretations()
        interps[0]["frame_reads"][0]["index"] = 2
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_reads"][0]["index"] = True
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_frame_read_not_true_rejected(self):
        for bad in (False, 1, "true", None):
            interps = _interpretations()
            interps[0]["frame_reads"][0]["read"] = bad
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=interps)

    def test_blank_or_missing_observation_rejected(self):
        interps = _interpretations()
        del interps[0]["frame_reads"][0]["observation"]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_reads"][0]["observation"] = "   "
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_missing_or_blank_visual_field_rejected(self):
        for field in ("subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use"):
            interps = _interpretations()
            del interps[0][field]
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=interps)
            interps = _interpretations()
            interps[0][field] = "  "
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=interps)

    def test_extra_trust_field_rejected(self):
        for field in ("understanding_status", "audio_status", "reviewer", "mechanical_analysis_sha256", "trusted", "verified_by"):
            interps = _interpretations()
            interps[0][field] = "verified" if field in ("understanding_status", "trusted", "verified_by") else "audio_not_reviewed"
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=interps)

    def test_nul_bytes_rejected(self):
        interps = _interpretations()
        interps[0]["frame_reads"][0]["observation"] = "bad\x00observation"
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["subject"] = "bad\x00subject"
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_oversize_field_rejected(self):
        with mock.patch.object(commit_module, "MAX_FIELD_CHARS", 10):
            interps = _interpretations()
            interps[0]["subject"] = "x" * 64
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=interps)

    def test_oversize_payload_rejected(self):
        with mock.patch.object(commit_module, "MAX_INTERPRETATION_BYTES", 200):
            interps = _interpretations()
            interps[0]["subject"] = "x" * 1000
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit(interpretations=interps)

    def test_nan_and_inf_rejected(self):
        interps = _interpretations()
        interps[0]["timing"] = float("nan")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_reads"][0]["observation"] = float("inf")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        interps = _interpretations()
        interps[0]["frame_indices"] = [float("inf")]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)

    def test_generic_template_description_rejected(self):
        interps = _interpretations("suitable for montage", "b-station-arrival")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        self.assertFalse(self.review_path().exists())
        self.assertFalse(self.sidecar_path().exists())
        self.assert_no_tmp()

    def test_duplicate_template_descriptions_rejected(self):
        interps = [_interp("shot-1", 1, "same-scene"), _interp("shot-2", 1, "same-scene")]
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit(interpretations=interps)
        self.assertFalse(self.review_path().exists())
        self.assertFalse(self.sidecar_path().exists())
        self.assert_no_tmp()

    # ------------------------------------------------- tamper / fault / concurrency

    def test_mechanical_file_tamper_rejected(self):
        tampered = copy.deepcopy(self.env.mechanical)
        tampered["detected_shots"][0]["frames"][0]["bytes_sha256"] = "f" * 64
        self.env.mechanical_path.write_bytes(_dump(tampered))
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertFalse(self.review_path().exists())

    def test_source_tamper_rejected(self):
        self.env.source.write_bytes(b"tampered-source-bytes")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertFalse(self.review_path().exists())

    def test_frame_tamper_rejected(self):
        self.env.frame1.write_bytes(b"tampered-frame-bytes")
        with self.assertRaises(ReferenceReviewCommitError):
            self.commit()
        self.assertFalse(self.review_path().exists())

    def test_mid_run_source_tamper_fails_closed_and_cleans(self):
        real_publish = commit_module._publish_output

        def tamper_on_review_publish(final, expected_bytes, *, published, tmp_paths):
            if final.name == REVIEW_FILENAME:
                self.env.source.write_bytes(b"tampered-during-commit")
            return real_publish(final, expected_bytes, published=published, tmp_paths=tmp_paths)

        with mock.patch.object(commit_module, "_publish_output", side_effect=tamper_on_review_publish):
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit()
        self.assertFalse(self.review_path().exists())
        self.assertFalse(self.sidecar_path().exists())
        self.assert_no_tmp()

    def test_mid_run_frame_tamper_fails_closed_and_cleans(self):
        real_publish = commit_module._publish_output

        def tamper_on_review_publish(final, expected_bytes, *, published, tmp_paths):
            if final.name == REVIEW_FILENAME:
                self.env.frame1.write_bytes(b"tampered-frame-during-commit")
            return real_publish(final, expected_bytes, published=published, tmp_paths=tmp_paths)

        with mock.patch.object(commit_module, "_publish_output", side_effect=tamper_on_review_publish):
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit()
        self.assertFalse(self.review_path().exists())
        self.assertFalse(self.sidecar_path().exists())
        self.assert_no_tmp()

    def test_publish_fault_cleans_partial_outputs(self):
        real_publish = commit_module._publish_output
        calls = {"n": 0}

        def flaky(final, expected_bytes, *, published, tmp_paths):
            calls["n"] += 1
            if calls["n"] == 2:
                raise ReferenceReviewCommitError("injected publish fault")
            return real_publish(final, expected_bytes, published=published, tmp_paths=tmp_paths)

        with mock.patch.object(commit_module, "_publish_output", side_effect=flaky):
            with self.assertRaises(ReferenceReviewCommitError):
                self.commit()
        self.assertFalse(self.review_path().exists())
        self.assertFalse(self.sidecar_path().exists())
        self.assert_no_tmp()

    def test_concurrent_identical_commits_both_succeed(self):
        entered = threading.Event()
        hold = threading.Event()
        started = threading.Event()
        results: dict[str, dict] = {}
        errors: dict[str, BaseException] = {}
        real_publish = commit_module._publish_output

        def blocking_publish(final, expected_bytes, *, published, tmp_paths):
            entered.set()
            if not hold.wait(timeout=10):
                raise AssertionError("hold timed out")
            return real_publish(final, expected_bytes, published=published, tmp_paths=tmp_paths)

        def run(name: str):
            started.set()
            try:
                results[name] = self.commit()
            except Exception as exc:
                errors[name] = exc

        with mock.patch.object(commit_module, "_publish_output", side_effect=blocking_publish):
            thread_a = threading.Thread(target=run, args=("a",))
            thread_a.start()
            self.assertTrue(entered.wait(timeout=10), "thread a must reach the publish seam")
            thread_b = threading.Thread(target=run, args=("b",))
            thread_b.start()
            self.assertTrue(started.wait(timeout=10))
            time.sleep(0.3)
            self.assertNotIn("b", results, "second commit must wait on the lock while the first is mid-commit")
            self.assertNotIn("b", errors)
            hold.set()
            thread_a.join(timeout=10)
            thread_b.join(timeout=10)
        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertNotIn("a", errors)
        self.assertNotIn("b", errors)
        self.assertIn("a", results)
        self.assertIn("b", results)
        self.assertTrue(results["b"]["idempotent"])
        self.assertEqual(results["a"]["reference_frame_review_sha256"], results["b"]["reference_frame_review_sha256"])
        self.assert_review_valid()
        self.assert_no_tmp()

    def test_concurrent_conflicting_commits_one_succeeds_one_fails_closed(self):
        results: list[dict] = []
        errors: list[BaseException] = []

        def run(interps: list[dict]):
            try:
                results.append(self.commit(interpretations=interps))
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=run, args=(_interpretations("c-rain", "d-sunset"),)),
            threading.Thread(target=run, args=(_interpretations("e-mountain", "f-harbor"),)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ReferenceReviewCommitError)
        self.assert_review_valid()
        self.assert_no_tmp()

    def test_error_messages_do_not_leak_interpretation_payload(self):
        marker = "ZEBRA-UNIQUE-MARKER-98765"
        interps = _interpretations(marker, "b-station-arrival")
        self.review_path().write_text("{}", encoding="utf-8")
        with self.assertRaises(ReferenceReviewCommitError) as ctx:
            self.commit(interpretations=interps)
        message = str(ctx.exception)
        self.assertNotIn(marker, message)
        self.assertNotIn("Traceback", message)
        self.assertNotIn("ZEBRA", message)

    def test_receipt_is_deterministic_across_runs(self):
        first = self.commit()
        self.assertFalse(first["idempotent"])
        self.review_path().unlink()
        self.sidecar_path().unlink()
        second = self.commit()
        self.assertFalse(second["idempotent"])
        self.assertEqual(first["reference_frame_review_sha256"], second["reference_frame_review_sha256"])
        self.assertEqual(first["quality_sidecar_sha256"], second["quality_sidecar_sha256"])
        self.assert_review_valid()


if __name__ == "__main__":
    unittest.main()
