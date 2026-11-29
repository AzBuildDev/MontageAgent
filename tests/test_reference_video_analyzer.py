from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from scripts.phase17_contracts import validate_reference_mechanical_analysis
import scripts.reference_video_analyzer as rva
from scripts.reference_video_analyzer import (
    ARTIFACT_FILENAME,
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_FRAMES_PER_SHOT,
    DEFAULT_SCENE_THRESHOLD,
    DEFAULT_MAX_KEYFRAMES,
    DEFAULT_MAX_SHOTS,
    DIAGNOSTICS_FILENAME,
    FRAMES_DIRNAME,
    RECEIPT_FILENAME,
    AnalyzerError,
    FrameResult,
    ProcessResult,
    analyze_reference_video,
    build_shots,
    detect_scene_cuts,
    extract_frame,
    main,
    parse_scene_events,
    prepare_output_dir,
    probe_media,
    representative_times,
    temporal_sample_times,
    validate_source_input,
)


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload"


def probe_json(duration: str = "3.0", *, video: bool = True) -> str:
    streams = [{"index": 0, "codec_type": "video", "duration": duration}] if video else []
    return json.dumps({"format": {"duration": duration, "size": "123"}, "streams": streams})


def scene_events(cuts: list[tuple[float, float]]) -> str:
    lines = []
    for timestamp, score in cuts:
        lines.append(f"[Parsed_metadata_2 @ 0x1] frame:0    pts:10240   pts_time:{timestamp}")
        lines.append(f"[Parsed_metadata_2 @ 0x1] lavfi.scene_score={score}")
        lines.append(
            f"[Parsed_showinfo_3 @ 0x1] n:   0 pts:  10240 pts_time:{timestamp} "
            f"duration:  1024 duration_time:0.1"
        )
    return "\n".join(lines)


class FakeRunner:
    """Scripted runner; responses are consumed in order. Entries may be a
    text entry (``(argv_prefix, returncode, stdout, stderr)`` tuple or a
    callable returning a ProcessResult) or a binary frame entry (see
    ``add_frame``/``add_frame_callback``) consumed by the pipe-based frame
    extraction."""

    def __init__(self):
        self.responses = []
        self.calls = []
        self.default = None

    def add(self, argv_prefix: list[str] | None, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.responses.append(("text", argv_prefix, returncode, stdout, stderr))

    def add_callback(self, callback):
        self.responses.append(("text_cb", callback))

    def add_frame(self, returncode: int = 0, data: bytes = PNG_BYTES, stderr: str = ""):
        self.responses.append(("frame", FrameResult(returncode, data, stderr)))

    def add_frame_callback(self, callback):
        self.responses.append(("frame_cb", callback))

    def __call__(self, argv, timeout=None, max_frame_bytes=None):
        self.calls.append((list(argv), timeout))
        if not self.responses:
            if self.default is not None:
                return self.default
            raise AssertionError(f"unexpected subprocess call: {argv}")
        entry = self.responses.pop(0)
        kind = entry[0]
        if kind == "frame":
            return entry[1]
        if kind == "frame_cb":
            return entry[1](list(argv), max_frame_bytes=max_frame_bytes)
        if kind == "text_cb":
            return entry[1](list(argv))
        _prefix, returncode, stdout, stderr = entry[1:]
        prefix = _prefix
        if prefix is not None and argv[: len(prefix)] != prefix:
            raise AssertionError(f"argv mismatch: expected prefix {prefix}, got {argv}")
        return ProcessResult(returncode, stdout, stderr)


def make_runner(
    source: Path,
    *,
    duration: str = "3.0",
    cuts: list[tuple[float, float]] | None = None,
    shot_count: int | None = None,
    extract_callback=None,
    write_frames: bool = True,
) -> FakeRunner:
    cuts = cuts or []
    runner = FakeRunner()
    runner.add(["ffprobe", "-version"], stdout="ffprobe version 8.1.2-fake\n")
    runner.add(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(source)],
        stdout=probe_json(duration),
    )
    runner.add(["ffmpeg", "-version"], stdout="ffmpeg version 8.1.2-fake\n")
    runner.add(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-an"],
        stderr=scene_events(cuts),
    )
    runner.add(["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-an"], stderr="")
    if shot_count is None:
        shot_count = len(cuts) + 1
    for _ in range(shot_count * DEFAULT_FRAMES_PER_SHOT):
        if extract_callback is not None:
            runner.add_frame_callback(extract_callback)
        elif write_frames:
            runner.add_frame()
    return runner

def make_source(tmp: Path, data: bytes = b"reference-video-bytes") -> Path:
    source = tmp / "reference.mov"
    source.write_bytes(data)
    return source


def no_completion_artifacts(out: Path) -> bool:
    return not (out / ARTIFACT_FILENAME).exists() and not (out / RECEIPT_FILENAME).exists()


class AnalyzerSuccessTests(unittest.TestCase):
    def test_temporal_sample_times_are_ordered_and_inside_the_shot(self):
        self.assertEqual(temporal_sample_times(10.0, 22.0), [13.0, 16.0, 19.0])
        self.assertEqual(temporal_sample_times(2.0, 3.0, 1), [2.5])

    def test_no_scene_cut_produces_single_full_duration_shot(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, duration="3.0", cuts=[])
            artifact = analyze_reference_video(source, out, runner=runner)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(len(artifact["detected_shots"]), 1)
            shot = artifact["detected_shots"][0]
            self.assertEqual(shot["id"], "shot-1")
            self.assertEqual(shot["in_seconds"], 0.0)
            self.assertEqual(shot["out_seconds"], 3.0)
            self.assertEqual(
                [frame["time_seconds"] for frame in shot["frames"]],
                [0.75, 1.5, 2.25],
            )
            self.assertEqual(artifact["keyframe_count"], 3)
            self.assertTrue(all(Path(frame["absolute_path"]).is_file() for frame in shot["frames"]))

    def test_multiple_scenes_produce_shots_and_frames(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, duration="3.0", cuts=[(1.0, 0.9), (2.0, 0.8)])
            artifact = analyze_reference_video(source, out, runner=runner)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(
                [shot["id"] for shot in artifact["detected_shots"]],
                ["shot-1", "shot-2", "shot-3"],
            )
            self.assertEqual(
                [shot["in_seconds"] for shot in artifact["detected_shots"]], [0.0, 1.0, 2.0]
            )
            self.assertEqual(
                [shot["out_seconds"] for shot in artifact["detected_shots"]], [1.0, 2.0, 3.0]
            )
            self.assertEqual(artifact["keyframe_count"], 9)
            self.assertEqual(
                [[frame["time_seconds"] for frame in shot["frames"]] for shot in artifact["detected_shots"]],
                [[0.25, 0.5, 0.75], [1.25, 1.5, 1.75], [2.25, 2.5, 2.75]],
            )
            for shot in artifact["detected_shots"]:
                self.assertTrue(all(Path(frame["absolute_path"]).is_file() for frame in shot["frames"]))
            self.assertTrue((out / FRAMES_DIRNAME).is_dir())
            self.assertEqual(len(list((out / FRAMES_DIRNAME).iterdir())), 9)

    def test_source_snapshot_unchanged_and_written_files(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            before = (source.stat().st_size, source.stat().st_mtime_ns)
            runner = make_runner(source, cuts=[(1.0, 0.9)])
            artifact = analyze_reference_video(source, out, runner=runner)
            after = (source.stat().st_size, source.stat().st_mtime_ns)
            self.assertEqual(before, after)
            self.assertEqual((out / ARTIFACT_FILENAME).read_text(encoding="utf-8").strip(), json.dumps(artifact, sort_keys=True, ensure_ascii=False, indent=2).strip())
            self.assertTrue((out / RECEIPT_FILENAME).is_file())
            self.assertFalse((out / DIAGNOSTICS_FILENAME).exists())

    def test_artifact_upstream_and_receipt_mark_local_ffmpeg(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[(1.0, 0.9)])
            artifact = analyze_reference_video(source, out, runner=runner)
            self.assertEqual(artifact["upstream"]["adapter"], "local-ffprobe")
            self.assertEqual(artifact["ffprobe_receipt"]["tool"], "local-ffprobe")
            self.assertEqual(artifact["ffprobe_receipt"]["version"], "8.1.2-fake")
            receipt = json.loads((out / RECEIPT_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(receipt["adapter"], "local-ffmpeg")
            self.assertEqual(receipt["audio_status"], "not_analyzed")
            self.assertEqual(
                receipt["reference_mechanical_analysis_sha256"],
                artifact["reference_mechanical_analysis_sha256"],
            )
            self.assertEqual(receipt["scene_cut_times"], [1.0])
            unsigned = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
            from scripts.editing_blueprint import canonical_sha256

            self.assertEqual(receipt["receipt_sha256"], canonical_sha256(unsigned))
            self.assertNotIn("reference_frame_review", artifact)
            self.assertFalse(any("review" in name for name in os.listdir(out)))

    def test_audio_never_analyzed_and_argv_never_shell(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[(1.0, 0.9)])
            analyze_reference_video(source, out, runner=runner)
            self.assertTrue(runner.calls)
            for argv, _timeout in runner.calls:
                self.assertIsInstance(argv, list)
                self.assertTrue(all(isinstance(item, str) for item in argv))
                if os.path.basename(argv[0]) == "ffmpeg" and "-version" not in argv:
                    self.assertIn("-an", argv)
            scene_argv = runner.calls[3][0]
            self.assertIn("-vf", scene_argv)
            self.assertIn(
                f"select='gt(scene,{DEFAULT_SCENE_THRESHOLD})'",
                scene_argv[scene_argv.index("-vf") + 1],
            )
            extracts = [call[0] for call in runner.calls if "-ss" in call[0]]
            self.assertEqual(
                [argv[argv.index("-ss") + 1] for argv in extracts],
                ["0.25", "0.5", "0.75", "1.5", "2", "2.5"],
            )
            first_extract = extracts[0]
            second_extract = extracts[3]
            self.assertNotIn("-y", first_extract)
            self.assertNotIn("-y", second_extract)
            # Pipes have no -n semantics; the no-overwrite guarantee comes
            # from the in-process exclusive openat, never -y/-n.
            self.assertNotIn("-n", first_extract)
            self.assertNotIn("-n", second_extract)
            self.assertEqual(first_extract[-1], "-")
            self.assertEqual(second_extract[-1], "-")
            self.assertEqual(
                first_extract[first_extract.index("-f") + 1], "image2pipe"
            )
            self.assertEqual(
                first_extract[first_extract.index("-vcodec") + 1], "png"
            )
            self.assertNotIn("audio", [item for argv, _ in runner.calls for item in argv])

    def test_keyframe_limit_propagates_to_builder(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[(1.0, 0.9)])
            artifact = analyze_reference_video(source, out, runner=runner, max_keyframes=6)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(artifact["keyframe_count"], 6)

    def test_existing_empty_output_directory_is_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            out.mkdir()
            runner = make_runner(source, cuts=[])
            artifact = analyze_reference_video(source, out, runner=runner)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(len(artifact["detected_shots"]), 1)


class TransitionRefinementTests(unittest.TestCase):
    def runner(self, hard=(), weak=(), pixels=()):
        runner = FakeRunner()
        runner.add(["ffmpeg"], stderr=scene_events(list(hard)))
        runner.add(["ffmpeg"], stderr=scene_events(list(weak)))
        for color in pixels:
            runner.add_frame(data=bytes(color) * (64 * 36))
        return runner

    def detect(self, runner, evidence=None):
        return detect_scene_cuts(Path('/test/reference.mp4'), 12, runner=runner,
                                 frame_runner=runner, threshold=0.15, timeout=5,
                                 refinement_evidence=evidence)

    def test_gradual_change_is_pixel_corroborated_and_grouped_once(self):
        red, blue = (240, 0, 0), (0, 0, 240)
        runner = self.runner(weak=[(3, .07), (3.1, .1), (3.2, .05)],
                             pixels=[red, red, blue, blue])
        evidence = {}
        self.assertEqual(self.detect(runner, evidence), [3.1])
        self.assertIn('fps=10', runner.calls[1][0][runner.calls[1][0].index('-vf') + 1])
        self.assertEqual(len(evidence['candidates']), 1)
        self.assertEqual(evidence['candidates'][0]['timing'], 'estimated_10hz_boundary')
        self.assertTrue(evidence['candidates'][0]['accepted'])

    def test_motion_speed_change_does_not_split_same_distribution(self):
        color = (64, 100, 150)
        runner = self.runner(weak=[(4.5, .07)], pixels=[color] * 4)
        self.assertEqual(self.detect(runner), [])

    def test_continuous_palette_drift_is_not_a_transition(self):
        runner = self.runner(weak=[(4, .08)],
                             pixels=[(240, 0, 0), (0, 240, 0), (0, 0, 240), (240, 240, 240)])
        self.assertEqual(self.detect(runner), [])

    def test_transient_weak_flash_does_not_split_matching_endpoints(self):
        runner = self.runner(weak=[(4, .08), (4.1, .07)], pixels=[(32, 32, 32)] * 4)
        self.assertEqual(self.detect(runner), [])

    def test_native_timing_wins_over_low_frequency_echo(self):
        runner = self.runner(hard=[(9.009, .27)], weak=[(9, .23), (9.1, .13)])
        self.assertEqual(self.detect(runner), [9.009])
        self.assertEqual(len(runner.calls), 2)

    def test_second_pass_failure_is_not_successful_partial_analysis(self):
        runner = self.runner()
        runner.responses[1] = ('text', ['ffmpeg'], 1, '', 'decode error')
        with self.assertRaisesRegex(AnalyzerError, 'transition refinement failed'):
            self.detect(runner)

    def test_truncated_pixel_sample_is_rejected(self):
        runner = self.runner(weak=[(3, .08)])
        runner.add_frame(data=b'bad')
        with self.assertRaisesRegex(AnalyzerError, 'pixel sample'):
            self.detect(runner)

    def test_refinement_rejects_nonmonotonic_events(self):
        runner = self.runner(weak=[(3, .08), (2, .07)])
        with self.assertRaisesRegex(AnalyzerError, 'refinement boundaries'):
            self.detect(runner)

    def test_one_deadline_covers_both_detection_passes(self):
        runner = self.runner()
        with mock.patch.object(rva.time, 'monotonic', side_effect=[10, 10.1, 16]):
            with self.assertRaisesRegex(AnalyzerError, 'deadline exceeded'):
                self.detect(runner)
        self.assertEqual(len(runner.calls), 1)

    def test_histogram_retains_color_changes_not_only_luma(self):
        runner = self.runner(weak=[(3, .08)],
                             pixels=[(200, 0, 0)] * 2 + [(0, 100, 0)] * 2)
        self.assertEqual(self.detect(runner), [3])

    def test_default_timeout_is_finite_for_both_public_detector_passes(self):
        runner = self.runner()
        self.assertEqual(detect_scene_cuts(Path('/test/reference.mp4'), 12, runner=runner), [])
        self.assertTrue(all(0 < timeout <= 144 for _, timeout in runner.calls))

    def test_adjacent_weak_shots_get_nonoverlapping_motion_probes(self):
        red, blue, green = (240, 0, 0), (0, 0, 240), (0, 240, 0)
        runner = self.runner(weak=[(3, .08), (3.5, .09)],
                             pixels=[red, red, blue, blue, blue, blue, green, green])
        evidence = {}
        self.assertEqual(self.detect(runner, evidence), [3, 3.5])
        first, second = [row['sample_seconds'] for row in evidence['candidates']]
        self.assertLess(max(first), min(second))

    def test_binary_runner_type_failure_cannot_publish_analysis(self):
        with tempfile.TemporaryDirectory() as td:
            source = make_source(Path(td))
            out = Path(td) / 'analysis'
            runner = make_runner(source)
            runner.responses[4] = ('text', ['ffmpeg'], 0, '', scene_events([(1, .08)]))
            runner.responses[5] = ('frame', FrameResult(0, 'x' * rva.HISTOGRAM_FRAME_BYTES))
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, out, runner=runner)
            self.assertTrue(no_completion_artifacts(out))


class AnalyzerMaliciousInputTests(unittest.TestCase):
    def test_malicious_scene_output_rejected(self):
        malformed = [
            "lavfi.scene_score=nan",
            "lavfi.scene_score=inf",
            "lavfi.scene_score=-0.5",
            "lavfi.scene_score=1.5",
            "pts_time:N/A\nlavfi.scene_score=0.5",
            "pts_time:-1.0\nlavfi.scene_score=0.5",
            "pts_time:1.5",
            "lavfi.scene_score=0.5",
        ]
        for index, stderr in enumerate(malformed):
            with self.subTest(case=index):
                with self.assertRaises(AnalyzerError):
                    parse_scene_events(stderr)

    def test_scene_cut_at_boundary_or_out_of_range_rejected(self):
        for timestamp, score, duration in [(0.0, 0.9, 3.0), (3.0, 0.9, 3.0), (3.5, 0.9, 3.0)]:
            with self.subTest(timestamp=timestamp):
                with tempfile.TemporaryDirectory() as td:
                    source = make_source(Path(td))
                    runner = FakeRunner()
                    runner.add(
                        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-an"],
                        stderr=scene_events([(timestamp, score)]),
                    )
                    with self.assertRaises(AnalyzerError):
                        detect_scene_cuts(source, duration, runner=runner)

    def test_duplicate_or_non_monotonic_boundaries_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            source = make_source(Path(td))
            stderr_variants = [
                scene_events([(1.0, 0.9), (1.0, 0.8)]),
                scene_events([(1.5, 0.9), (1.0, 0.8)]),
                "pts_time:1.0\nlavfi.scene_score=0.5\npts_time:1.0\nlavfi.scene_score=0.4\npts_time:1.0",
                "pts_time:1.5\nlavfi.scene_score=0.5\npts_time:1.0\nlavfi.scene_score=0.4",
            ]
            for index, stderr in enumerate(stderr_variants):
                with self.subTest(case=index):
                    runner = FakeRunner()
                    runner.add(
                        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-an"],
                        stderr=stderr,
                    )
                    with self.assertRaises(AnalyzerError):
                        detect_scene_cuts(source, 3.0, runner=runner)

    def test_duplicate_boundaries_after_rounding_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            source = make_source(Path(td))
            runner = FakeRunner()
            runner.add(
                ["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-an"],
                stderr=scene_events([(1.0000004, 0.9), (1.0000006, 0.8)]),
            )
            with self.assertRaises(AnalyzerError):
                detect_scene_cuts(source, 3.0, runner=runner)

    def test_build_shots_rejects_degenerate_boundaries(self):
        cases = [
            ([1.0, 1.0], 3.0),
            ([1.5, 1.0], 3.0),
            ([-1.0], 3.0),
            ([3.0], 3.0),
            ([float("nan")], 3.0),
            ([float("inf")], 3.0),
            (1.0, 3.0),
            ([], 0.0),
        ]
        for cuts, duration in cases:
            with self.subTest(cuts=cuts, duration=duration):
                with self.assertRaises(AnalyzerError):
                    build_shots(cuts, duration)

    def test_ffprobe_malicious_output_rejected(self):
        cases = [
            ("not json", probe_json(), {"probe": "not-json"}),
            (json.dumps([]), probe_json(), {}),
            (probe_json(video=False), probe_json(), {}),
            (probe_json(duration="N/A"), probe_json(), {}),
            (probe_json(duration="-1"), probe_json(), {}),
            (probe_json(duration="nan"), probe_json(), {}),
        ]
        for index, (stdout, _unused, _unused2) in enumerate(cases):
            with self.subTest(case=index):
                with tempfile.TemporaryDirectory() as td:
                    source = make_source(Path(td))
                    runner = FakeRunner()
                    runner.add(["ffprobe", "-version"], stdout="ffprobe version 8.1.2-fake\n")
                    runner.add(["ffprobe", "-v", "quiet"], stdout=stdout)
                    with self.assertRaises(AnalyzerError):
                        probe_media(source, runner=runner)

    def test_ffprobe_version_failure_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            source = make_source(Path(td))
            runner = FakeRunner()
            runner.add(["ffprobe", "-version"], returncode=1, stderr="boom")
            with self.assertRaises(AnalyzerError):
                probe_media(source, runner=runner)

    def test_ffmpeg_scene_nonzero_exit_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            source = make_source(Path(td))
            runner = FakeRunner()
            runner.add(
                ["ffmpeg", "-hide_banner", "-nostats", "-i", str(source), "-an"],
                returncode=1,
                stderr="decode error",
            )
            with self.assertRaises(AnalyzerError):
                detect_scene_cuts(source, 3.0, runner=runner)

    def test_frame_empty_output_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[], write_frames=False)
            runner.default = FrameResult(0, b"")
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("frame extraction failed", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())
            self.assertFalse((out / FRAMES_DIRNAME).exists())

    def test_extract_frame_nonzero_exit_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            runner = FakeRunner()
            runner.add_frame(returncode=1)
            frames_dir = tmp / "frames"
            frames_dir.mkdir()
            fd = os.open(
                str(frames_dir),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                self.assertIsNone(
                    extract_frame(
                        source,
                        1.0,
                        "shot-0001-frame.png",
                        frames_fd=fd,
                        frame_runner=runner,
                    )
                )
            finally:
                os.close(fd)
            self.assertFalse((frames_dir / "shot-0001-frame.png").exists())


class AnalyzerGuardTests(unittest.TestCase):
    def test_source_path_validation(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            with self.assertRaises(AnalyzerError):
                validate_source_input("relative/path.mov")
            with self.assertRaises(AnalyzerError):
                validate_source_input(tmp / "missing.mov")
            with self.assertRaises(AnalyzerError):
                validate_source_input(tmp)
            link = tmp / "link.mov"
            os.symlink(source, link)
            with self.assertRaises(AnalyzerError):
                validate_source_input(link)

    def test_symlink_source_rejected_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            link = tmp / "link.mov"
            os.symlink(source, link)
            runner = FakeRunner()
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(link, tmp / "out", runner=runner)

    def test_output_directory_conflicts_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            non_empty = tmp / "non-empty"
            non_empty.mkdir()
            (non_empty / "existing.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(AnalyzerError):
                prepare_output_dir(non_empty)
            as_file = tmp / "as-file"
            as_file.write_bytes(b"x")
            with self.assertRaises(AnalyzerError):
                prepare_output_dir(as_file)
            with self.assertRaises(AnalyzerError):
                prepare_output_dir("relative/out")
            link = tmp / "out-link"
            os.symlink(tmp, link)
            with self.assertRaises(AnalyzerError):
                prepare_output_dir(link)
            with self.assertRaises(AnalyzerError):
                prepare_output_dir(tmp / "missing-parent" / "out")

    def test_output_conflict_fails_before_any_analysis(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            out.mkdir()
            (out / "result.json").write_text("{}", encoding="utf-8")
            runner = FakeRunner()
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, out, runner=runner)
            self.assertEqual(runner.calls, [])

    def test_duration_limit_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            runner = make_runner(source, duration="3.0", cuts=[])
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, tmp / "out", runner=runner, max_duration_seconds=2.0)
            self.assertIn("exceeds limit", str(cm.exception))

    def test_shot_and_keyframe_limits_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            cuts = [(1.0, 0.9), (2.0, 0.8)]
            runner = make_runner(source, cuts=cuts)
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, tmp / "out", runner=runner, max_shots=2)
            runner = make_runner(source, cuts=cuts)
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, tmp / "out", runner=runner, max_keyframes=1)
            runner = make_runner(source, cuts=[])
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, tmp / "out", runner=runner, max_shots=0)
            runner = make_runner(source, cuts=[])
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, tmp / "out", runner=runner, max_keyframes=0)

    def test_invalid_config_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            for kwargs in (
                {"scene_threshold": 0.0},
                {"scene_threshold": 1.5},
                {"scene_threshold": float("nan")},
                {"max_duration_seconds": -1.0},
                {"max_duration_seconds": float("nan")},
                {"frames_per_shot": 0},
                {"frames_per_shot": True},
            ):
                with self.subTest(kwargs=kwargs):
                    runner = make_runner(source, cuts=[])
                    with self.assertRaises(AnalyzerError):
                        analyze_reference_video(source, tmp / "out", runner=runner, **kwargs)

    def test_source_modified_during_analysis_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            original = source.read_bytes()

            def mutate_callback(argv, max_frame_bytes=None):
                source.write_bytes(original + b"-tampered")
                return FrameResult(0, PNG_BYTES)

            runner = make_runner(source, cuts=[(1.0, 0.9)], extract_callback=mutate_callback)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("source video changed", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())
            self.assertFalse((out / FRAMES_DIRNAME).exists())

    def test_missing_tools_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)

            def missing_ffprobe(argv, timeout=None):
                raise FileNotFoundError("ffprobe")

            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, tmp / "missing-ffprobe-out", runner=missing_ffprobe)
            self.assertIn("not found", str(cm.exception))

            def missing_ffmpeg(argv, timeout=None):
                if argv[0] == "ffprobe" and "-version" in argv:
                    return ProcessResult(0, "ffprobe version 8.1.2-fake\n", "")
                if argv[0] == "ffprobe":
                    return ProcessResult(0, probe_json(), "")
                if argv[0] == "ffmpeg" and "-version" in argv:
                    raise FileNotFoundError("ffmpeg")
                raise AssertionError(f"unexpected argv {argv}")

            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, tmp / "missing-ffmpeg-out", runner=missing_ffmpeg)
            self.assertIn("not found", str(cm.exception))

    def test_failure_writes_diagnostics_and_no_completion_json(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = FakeRunner()
            runner.add(["ffprobe", "-version"], returncode=1, stderr="boom")
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(source, out, runner=runner)
            self.assertTrue(no_completion_artifacts(out))
            log = (out / DIAGNOSTICS_FILENAME).read_text(encoding="utf-8")
            self.assertIn("ffprobe version probe failed", log)
            self.assertIn(str(source), log)
            self.assertFalse((out / FRAMES_DIRNAME).exists())


class CliTests(unittest.TestCase):
    def test_cli_success(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[(1.0, 0.9)])
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(
                    ["--source", str(source), "--output", str(out), "--max-keyframes", "6"],
                    runner=runner,
                )
            self.assertEqual(code, 0)
            text = stdout.getvalue()
            self.assertIn(str(out / ARTIFACT_FILENAME), text)
            self.assertIn("shots=2", text)
            self.assertIn("keyframes=6", text)

    def test_cli_failure_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"

            def missing_ffprobe(argv, timeout=None):
                raise FileNotFoundError("ffprobe")

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = main(["--source", str(source), "--output", str(out)], runner=missing_ffprobe)
            self.assertEqual(code, 1)
            self.assertIn("failed", stderr.getvalue())
            self.assertTrue(no_completion_artifacts(out))

    def test_cli_usage_error(self):
        with self.assertRaises(SystemExit) as cm:
            main([])
        self.assertEqual(cm.exception.code, 2)


class RealExecutionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg'), 'requires local ffmpeg')
    def test_real_two_close_dissolves_preserve_the_short_middle_shot(self):
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / 'two-dissolves.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-n', '-f', 'lavfi', '-i',
                            'color=c=red:s=64x36:r=60:d=2', '-f', 'lavfi', '-i',
                            'color=c=blue:s=64x36:r=60:d=0.7', '-f', 'lavfi', '-i',
                            'color=c=green:s=64x36:r=60:d=2', '-filter_complex',
                            '[0:v][1:v]xfade=transition=fade:duration=0.2:offset=1.8[first];'
                            '[first][2:v]xfade=transition=fade:duration=0.2:offset=2.3[out]',
                            '-map', '[out]', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video)],
                           check=True, capture_output=True, timeout=30)
            cuts = detect_scene_cuts(video, 4.3, threshold=DEFAULT_SCENE_THRESHOLD, timeout=30)
            self.assertEqual(len(cuts), 2)
            self.assertTrue(1.7 <= cuts[0] <= 2.1)
            self.assertTrue(2.2 <= cuts[1] <= 2.6)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'requires local ffmpeg')
    def test_real_cross_dissolve_is_recalled_without_lowering_hard_cut_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / 'dissolve.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-n', '-f', 'lavfi', '-i',
                            'color=c=red:s=64x36:r=60:d=2', '-f', 'lavfi', '-i',
                            'color=c=blue:s=64x36:r=60:d=2', '-filter_complex',
                            '[0:v][1:v]xfade=transition=fade:duration=0.4:offset=1.6[out]',
                            '-map', '[out]', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video)],
                           check=True, capture_output=True, timeout=30)
            evidence = {}
            cuts = detect_scene_cuts(video, 3.6, threshold=DEFAULT_SCENE_THRESHOLD,
                                     timeout=30, refinement_evidence=evidence)
            self.assertEqual(len(cuts), 1)
            self.assertTrue(1.5 <= cuts[0] <= 2.1)
            self.assertTrue(any(item['accepted'] for item in evidence['candidates']))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'requires local ffmpeg')
    def test_real_continuous_motion_does_not_become_weak_shot_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / 'motion.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-n', '-f', 'lavfi', '-i',
                            'testsrc2=s=96x54:r=60:d=4', '-c:v', 'libx264', str(video)],
                           check=True, capture_output=True, timeout=30)
            self.assertEqual(detect_scene_cuts(video, 4, threshold=DEFAULT_SCENE_THRESHOLD,
                                              timeout=30), [])

    def _synthesize(self, tmp: Path, mode: str) -> Path:
        video = tmp / ("multi.mp4" if mode == "multi" else "single.mp4")
        if mode == "multi":
            argv = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=10:d=1",
                "-f", "lavfi", "-i", "color=c=white:s=64x64:r=10:d=1",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[out]",
                "-map", "[out]", "-c:v", "mpeg4", "-q:v", "5", str(video),
            ]
        else:
            argv = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=10:d=2",
                "-c:v", "mpeg4", "-q:v", "5", str(video),
            ]
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            self.skipTest(f"cannot synthesize media with local ffmpeg: {proc.stderr[:200]}")
        return video

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires local ffmpeg/ffprobe"
    )
    def test_real_execution_no_scene(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            video = self._synthesize(tmp, "single")
            out = tmp / "out"
            before = (video.stat().st_size, video.stat().st_mtime_ns)
            artifact = analyze_reference_video(video, out)
            after = (video.stat().st_size, video.stat().st_mtime_ns)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(before, after)
            self.assertEqual(len(artifact["detected_shots"]), 1)
            shot = artifact["detected_shots"][0]
            self.assertEqual(shot["in_seconds"], 0.0)
            self.assertAlmostEqual(shot["out_seconds"], 2.0, delta=0.1)
            frame_path = Path(shot["frames"][0]["absolute_path"])
            self.assertTrue(frame_path.is_file())
            self.assertGreater(frame_path.stat().st_size, 0)
            receipt = json.loads((out / RECEIPT_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(receipt["scene_cut_times"], [])
            self.assertEqual(receipt["audio_status"], "not_analyzed")

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires local ffmpeg/ffprobe"
    )
    def test_real_execution_multi_scene(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            video = self._synthesize(tmp, "multi")
            out = tmp / "out"
            artifact = analyze_reference_video(video, out)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertGreaterEqual(len(artifact["detected_shots"]), 2)
            cut_times = json.loads((out / RECEIPT_FILENAME).read_text(encoding="utf-8"))["scene_cut_times"]
            self.assertTrue(any(0.8 <= cut <= 1.2 for cut in cut_times))
            for shot in artifact["detected_shots"]:
                self.assertTrue(Path(shot["frames"][0]["absolute_path"]).is_file())


class ReviewGapTests(unittest.TestCase):
    """Regression tests for the main-agent review gaps."""

    def test_source_modified_in_scene_callback_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            original = source.read_bytes()
            runner = FakeRunner()
            runner.add(["ffprobe", "-version"], stdout="ffprobe version 8.1.2-fake\n")
            runner.add(
                ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(source)],
                stdout=probe_json(),
            )
            runner.add(["ffmpeg", "-version"], stdout="ffmpeg version 8.1.2-fake\n")

            def scene_callback(argv):
                source.write_bytes(original + b"-tampered")
                return ProcessResult(0, "", scene_events([]))

            runner.add_callback(scene_callback)
            runner.add_frame()
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("source video changed", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())
            self.assertFalse((out / FRAMES_DIRNAME).exists())

    def test_extract_frame_refuses_preexisting_target(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            frames_dir = tmp / "frames"
            frames_dir.mkdir()
            fd = os.open(
                str(frames_dir),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                runner = FakeRunner()
                target = "shot-0001-frame.png"
                (frames_dir / target).write_bytes(b"existing")
                with self.assertRaises(AnalyzerError) as cm:
                    extract_frame(source, 1.0, target, frames_fd=fd, frame_runner=runner)
                self.assertIn("existing path", str(cm.exception))
                self.assertEqual((frames_dir / target).read_bytes(), b"existing")
                self.assertEqual(runner.calls, [])
                victim = tmp / "victim.png"
                victim.write_bytes(b"victim")
                link = frames_dir / "link.png"
                os.symlink(victim, link)
                with self.assertRaises(AnalyzerError):
                    extract_frame(source, 1.0, "link.png", frames_fd=fd, frame_runner=runner)
                self.assertTrue(link.is_symlink())
            finally:
                os.close(fd)

    def test_extract_frame_rejects_symlink_after_extraction(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            frames_dir = tmp / "frames"
            frames_dir.mkdir()
            fd = os.open(
                str(frames_dir),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            victim = tmp / "victim.png"
            victim.write_bytes(b"victim")
            runner = FakeRunner()
            runner.add_frame()
            real_write = rva._write_frame_bytes

            def attack_write(frames_fd, name, data):
                dev, ino = real_write(frames_fd, name, data)
                os.unlink(name, dir_fd=frames_fd)
                os.symlink(victim, name, dir_fd=frames_fd)
                return dev, ino

            try:
                with mock.patch.object(rva, "_write_frame_bytes", side_effect=attack_write):
                    with self.assertRaises(AnalyzerError) as cm:
                        extract_frame(
                            source,
                            1.0,
                            "shot-0001-frame.png",
                            frames_fd=fd,
                            frame_runner=runner,
                        )
                self.assertIn("symlink", str(cm.exception))
                lst = os.lstat("shot-0001-frame.png", dir_fd=fd)
                self.assertTrue(stat.S_ISLNK(lst.st_mode))
            finally:
                os.close(fd)

    def test_extract_frame_rejects_multiple_hard_links(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            frames_dir = tmp / "frames"
            frames_dir.mkdir()
            fd = os.open(
                str(frames_dir),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            runner = FakeRunner()
            runner.add_frame()
            real_write = rva._write_frame_bytes

            def attack_write(frames_fd, name, data):
                dev, ino = real_write(frames_fd, name, data)
                os.link(
                    name,
                    name + ".hard",
                    src_dir_fd=frames_fd,
                    dst_dir_fd=frames_fd,
                )
                return dev, ino

            try:
                with mock.patch.object(rva, "_write_frame_bytes", side_effect=attack_write):
                    with self.assertRaises(AnalyzerError) as cm:
                        extract_frame(
                            source,
                            1.0,
                            "shot-0001-frame.png",
                            frames_fd=fd,
                            frame_runner=runner,
                        )
                self.assertIn("single hard link", str(cm.exception))
            finally:
                os.close(fd)

    def test_second_completion_write_failure_removes_both_completion_files(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[])
            real_write = rva._write_exclusive

            def flaky_write(path, value, **kwargs):
                if Path(path).name == ARTIFACT_FILENAME:
                    raise OSError("simulated disk failure")
                return real_write(path, value, **kwargs)

            with mock.patch.object(rva, "_write_exclusive", side_effect=flaky_write):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("artifact_write", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertFalse((out / FRAMES_DIRNAME).exists())
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())

    def test_default_duration_limit_rejects_oversized_media(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            runner = make_runner(source, duration="7200.0", cuts=[])
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, tmp / "out", runner=runner)
            self.assertIn("exceeds limit", str(cm.exception))
            self.assertIn(str(DEFAULT_MAX_DURATION_SECONDS), str(cm.exception))

    def test_default_shot_and_keyframe_limits(self):
        cuts = [(0.001 * index, 0.9) for index in range(1, 130)]
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            runner = make_runner(source, cuts=cuts, shot_count=0)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, tmp / "out", runner=runner)
            self.assertIn("shot count", str(cm.exception))
            self.assertIn(str(DEFAULT_MAX_SHOTS), str(cm.exception))
            runner = make_runner(source, cuts=cuts, shot_count=0)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, tmp / "out-2", runner=runner, max_shots=500)
            self.assertIn("keyframes", str(cm.exception))
            self.assertIn(str(DEFAULT_MAX_KEYFRAMES), str(cm.exception))

    def test_explicit_none_limit_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            for kwargs in (
                {"max_duration_seconds": None},
                {"max_shots": None},
                {"max_keyframes": None},
            ):
                with self.subTest(kwargs=kwargs):
                    runner = make_runner(source, cuts=[])
                    with self.assertRaises(AnalyzerError) as cm:
                        analyze_reference_video(source, tmp / "out", runner=runner, **kwargs)
                    self.assertIn("must not be None", str(cm.exception))
                    self.assertFalse((tmp / "out").exists())

    def test_output_parent_chain_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            real = tmp / "real"
            real.mkdir()
            parent_link = tmp / "parent-link"
            os.symlink(real, parent_link)
            with self.assertRaises(AnalyzerError) as cm:
                prepare_output_dir(parent_link / "out")
            self.assertIn("symlink components", str(cm.exception))
            with self.assertRaises(AnalyzerError):
                analyze_reference_video(
                    make_source(tmp), parent_link / "out", runner=FakeRunner()
                )

    def test_source_inside_symlinked_parent_stays_usable(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            real = tmp / "real"
            real.mkdir()
            source = real / "reference.mov"
            source.write_bytes(b"library-bytes")
            library_link = tmp / "library-link"
            os.symlink(real, library_link)
            via_link = library_link / "reference.mov"
            self.assertEqual(validate_source_input(via_link), via_link)
            out = tmp / "out"
            runner = make_runner(via_link, cuts=[(1.0, 0.9)])
            artifact = analyze_reference_video(via_link, out, runner=runner)
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(len(artifact["detected_shots"]), 2)

    def test_cli_default_limits_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, duration="7200.0", cuts=[])
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = main(["--source", str(source), "--output", str(out)], runner=runner)
            self.assertEqual(code, 1)
            self.assertIn("exceeds limit", stderr.getvalue())
            self.assertTrue(no_completion_artifacts(out))


class ReviewRound2Tests(unittest.TestCase):
    """Adversarial regression tests for the second-round security review."""

    def test_frames_dir_replaced_with_external_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            external = tmp / "external"
            external.mkdir()
            frames_dir = out / FRAMES_DIRNAME
            attacked = {"done": False}

            def attack(argv, max_frame_bytes=None):
                if not attacked["done"]:
                    attacked["done"] = True
                    os.rename(frames_dir, str(frames_dir) + "-orig")
                    os.symlink(external, frames_dir)
                return FrameResult(0, PNG_BYTES)

            runner = make_runner(source, cuts=[], extract_callback=attack)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("frames directory was replaced", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertEqual(list(external.iterdir()), [])
            self.assertTrue(frames_dir.is_symlink())
            self.assertFalse((out / DIAGNOSTICS_FILENAME).exists())

    def test_frames_dir_replaced_extraction_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            external = tmp / "external"
            external.mkdir()
            frames_dir = out / FRAMES_DIRNAME
            attacked = {"done": False}

            def attack(argv, max_frame_bytes=None):
                if not attacked["done"]:
                    attacked["done"] = True
                    os.rename(frames_dir, str(frames_dir) + "-orig")
                    os.symlink(external, frames_dir)
                return FrameResult(0, PNG_BYTES)

            runner = make_runner(source, cuts=[], extract_callback=attack)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("frames directory was replaced", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertEqual(list(external.iterdir()), [])
            self.assertTrue(frames_dir.is_symlink())

    def test_source_modified_after_builder_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            original = source.read_bytes()
            runner = make_runner(source, cuts=[])
            real_build = rva.build_reference_mechanical_analysis

            def attack_build(*args, **kwargs):
                result = real_build(*args, **kwargs)
                source.write_bytes(original + b"-builder-tamper")
                return result

            with mock.patch.object(
                rva, "build_reference_mechanical_analysis", side_effect=attack_build
            ):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("source", str(cm.exception).lower())
            self.assertTrue(no_completion_artifacts(out))
            self.assertFalse((out / FRAMES_DIRNAME).exists())
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())

    def test_source_modified_after_completion_write_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            original = source.read_bytes()
            runner = make_runner(source, cuts=[])
            real_write = rva._write_exclusive

            def attack_write(path, value, **kwargs):
                result = real_write(path, value, **kwargs)
                if Path(path).name == ARTIFACT_FILENAME:
                    source.write_bytes(original + b"-after-completion")
                return result

            with mock.patch.object(rva, "_write_exclusive", side_effect=attack_write):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("source", str(cm.exception).lower())
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())

    def test_diagnostics_never_follows_or_overwrites_existing_path(self):
        kinds = ("symlink", "regular", "hardlink")
        for kind in kinds:
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as td:
                    tmp = Path(td)
                    source = make_source(tmp)
                    out = tmp / "out"
                    victim = tmp / "victim.log"
                    victim.write_bytes(b"victim-original")

                    def attack(argv, max_frame_bytes=None, kind=kind):
                        target = out / DIAGNOSTICS_FILENAME
                        if kind == "symlink":
                            os.symlink(victim, target)
                        elif kind == "regular":
                            target.write_bytes(b"pre-existing")
                        else:
                            os.link(victim, target)
                        return FrameResult(1, b"", "boom")

                    runner = FakeRunner()
                    runner.add(["ffprobe", "-version"], stdout="ffprobe version 8.1.2-fake\n")
                    runner.add(
                        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(source)],
                        stdout=probe_json(),
                    )
                    runner.add(["ffmpeg", "-version"], stdout="ffmpeg version 8.1.2-fake\n")
                    runner.add_frame_callback(attack)
                    with self.assertRaises(AnalyzerError):
                        analyze_reference_video(source, out, runner=runner)
                    target = out / DIAGNOSTICS_FILENAME
                    self.assertEqual(victim.read_bytes(), b"victim-original")
                    self.assertTrue(no_completion_artifacts(out))
                    self.assertFalse((out / FRAMES_DIRNAME).exists())
                    if kind == "symlink":
                        self.assertTrue(target.is_symlink())
                    elif kind == "regular":
                        self.assertEqual(target.read_bytes(), b"pre-existing")
                    else:
                        self.assertEqual(os.lstat(str(target)).st_nlink, 2)
                        self.assertEqual(target.read_bytes(), b"victim-original")

    def test_completion_hardlink_injected_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[])
            real_write = rva._write_exclusive

            def attack_write(path, value, **kwargs):
                result = real_write(path, value, **kwargs)
                if Path(path).name == RECEIPT_FILENAME:
                    os.link(str(path), str(path) + ".hard")
                return result

            with mock.patch.object(rva, "_write_exclusive", side_effect=attack_write):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("hard link", str(cm.exception))
            self.assertFalse((out / RECEIPT_FILENAME).exists())
            self.assertFalse((out / ARTIFACT_FILENAME).exists())

    def test_completion_replaced_with_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            victim = tmp / "victim.json"
            victim.write_bytes(b"{}")
            runner = make_runner(source, cuts=[])
            real_write = rva._write_exclusive

            def attack_write(path, value, **kwargs):
                result = real_write(path, value, **kwargs)
                if Path(path).name == RECEIPT_FILENAME:
                    os.unlink(path)
                    os.symlink(victim, path)
                return result

            with mock.patch.object(rva, "_write_exclusive", side_effect=attack_write):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("not a regular file", str(cm.exception))
            self.assertTrue((out / RECEIPT_FILENAME).is_symlink())
            self.assertFalse((out / ARTIFACT_FILENAME).exists())
            self.assertEqual(victim.read_bytes(), b"{}")

    def test_output_dir_replaced_after_builder_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            out_real = tmp / "out-real"
            external = tmp / "external"
            external.mkdir()
            runner = make_runner(source, cuts=[])
            real_build = rva.build_reference_mechanical_analysis

            def attack_build(*args, **kwargs):
                result = real_build(*args, **kwargs)
                os.rename(out, out_real)
                os.symlink(external, out)
                return result

            with mock.patch.object(
                rva, "build_reference_mechanical_analysis", side_effect=attack_build
            ):
                with self.assertRaises(AnalyzerError):
                    analyze_reference_video(source, out, runner=runner)
            self.assertEqual(list(external.iterdir()), [])
            self.assertFalse((out_real / ARTIFACT_FILENAME).exists())
            self.assertFalse((out_real / RECEIPT_FILENAME).exists())


class ReviewRound3Tests(unittest.TestCase):
    """Third-round adversarial tests: in-memory pipe frame extraction and
    bound-directory fds."""

    def test_frame_output_overflow_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"

            def attack(argv, max_frame_bytes=None):
                return FrameResult(0, b"x" * 4096)

            runner = make_runner(source, cuts=[], extract_callback=attack)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner, max_frame_bytes=1024)
            self.assertIn("cap", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())
            self.assertFalse((out / FRAMES_DIRNAME).exists())

    def test_frame_non_png_output_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"

            def attack(argv, max_frame_bytes=None):
                return FrameResult(0, b"<html>not-a-png</html>")

            runner = make_runner(source, cuts=[], extract_callback=attack)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("not a PNG", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertFalse((out / FRAMES_DIRNAME).exists())

    def test_frames_symlink_swap_yields_only_memory_bytes(self):
        """A frames->external symlink swap during extraction must leave the
        external directory completely empty: ffmpeg only emits pipe bytes
        and every write goes through the bound frames fd."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            external = tmp / "external"
            external.mkdir()
            frames_dir = out / FRAMES_DIRNAME
            attacked = {"done": False}

            def attack(argv, max_frame_bytes=None):
                if not attacked["done"]:
                    attacked["done"] = True
                    os.rename(frames_dir, str(frames_dir) + "-orig")
                    os.symlink(external, frames_dir)
                return FrameResult(0, PNG_BYTES)

            runner = make_runner(source, cuts=[], extract_callback=attack)
            with self.assertRaises(AnalyzerError) as cm:
                analyze_reference_video(source, out, runner=runner)
            self.assertIn("frames directory was replaced", str(cm.exception))
            self.assertEqual(list(external.iterdir()), [])
            self.assertFalse((external / ARTIFACT_FILENAME).exists())
            self.assertFalse((external / RECEIPT_FILENAME).exists())
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue(frames_dir.is_symlink())

    def test_directory_binding_fds_closed_after_run(self):
        for outcome in ("success", "failure"):
            with self.subTest(outcome=outcome):
                with tempfile.TemporaryDirectory() as td:
                    tmp = Path(td)
                    source = make_source(tmp)
                    out = tmp / "out"
                    captured = {}
                    real_bind = rva._bind_directories

                    def capture_bind(output, frames_dir):
                        binding = real_bind(output, frames_dir)
                        captured["binding"] = binding
                        return binding

                    with mock.patch.object(rva, "_bind_directories", side_effect=capture_bind):
                        if outcome == "success":
                            runner = make_runner(source, cuts=[])
                            analyze_reference_video(source, out, runner=runner)
                        else:
                            runner = FakeRunner()
                            runner.add(["ffprobe", "-version"], returncode=1, stderr="boom")
                            with self.assertRaises(AnalyzerError):
                                analyze_reference_video(source, out, runner=runner)
                    binding = captured["binding"]
                    self.assertTrue(binding.closed)
                    self.assertEqual(binding.output_fd, -1)
                    self.assertEqual(binding.frames_fd, -1)

    def test_repeated_runs_do_not_leak_fds(self):
        if not os.path.isdir("/dev/fd"):
            self.skipTest("requires /dev/fd")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            before = len(os.listdir("/dev/fd"))
            for index in range(5):
                runner = make_runner(source, cuts=[])
                analyze_reference_video(source, tmp / f"out-{index}", runner=runner)
            after = len(os.listdir("/dev/fd"))
            self.assertLessEqual(after, before + 1)


class FrameRunnerProcessTests(unittest.TestCase):
    """Real-process tests for default_frame_runner deadlines and caps."""

    def _run(
        self,
        tmp: Path,
        body: str,
        *,
        timeout: float = 5.0,
        max_frame_bytes: int = 4096,
        max_stderr_bytes: int = 4096,
    ):
        pid_file = tmp / "helper.pid"
        code = (
            "import os,sys\n"
            f"f = open({str(pid_file)!r},'w'); f.write(str(os.getpid())); f.close()\n"
            + body
        )
        return rva.default_frame_runner(
            [sys.executable, "-c", code],
            timeout=timeout,
            max_frame_bytes=max_frame_bytes,
            max_stderr_bytes=max_stderr_bytes,
        ), pid_file

    def _assert_reaped(self, pid_file: Path) -> None:
        pid = int(pid_file.read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_silent_hang_times_out_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            start = time.monotonic()
            with self.assertRaises(AnalyzerError) as cm:
                self._run(tmp, "import time\ntime.sleep(60)\n", timeout=1.0)
            self.assertIn("timed out", str(cm.exception))
            self.assertLess(time.monotonic() - start, 10.0)
            self._assert_reaped(tmp / "helper.pid")

    def test_stderr_overflow_kills_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with self.assertRaises(AnalyzerError) as cm:
                self._run(
                    tmp,
                    "import sys\nwhile True:\n"
                    "    sys.stderr.write('x' * 65536); sys.stderr.flush()\n",
                    timeout=10.0,
                    max_stderr_bytes=65536,
                )
            self.assertIn("stderr", str(cm.exception))
            self.assertIn("cap", str(cm.exception))
            self._assert_reaped(tmp / "helper.pid")

    def test_stdout_overflow_kills_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with self.assertRaises(AnalyzerError) as cm:
                self._run(
                    tmp,
                    "import sys\nwhile True:\n"
                    "    sys.stdout.write('x' * 65536); sys.stdout.flush()\n",
                    timeout=10.0,
                    max_frame_bytes=65536,
                )
            self.assertIn("cap", str(cm.exception))
            self._assert_reaped(tmp / "helper.pid")

    def test_stdout_completion_returns_binary_data(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            result, _pid = self._run(
                tmp,
                "import sys\n"
                "sys.stdout.buffer.write(b'\\x89PNG\\r\\n\\x1a\\n' + b'x' * 100)\n"
                "sys.stdout.flush()\n",
                timeout=5.0,
                max_frame_bytes=65536,
                max_stderr_bytes=65536,
            )
            self.assertEqual(result.returncode, 0)
            self.assertTrue(result.data.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(len(result.data), 108)

    def test_deadline_priority_over_slow_stderr(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            start = time.monotonic()
            with self.assertRaises(AnalyzerError) as cm:
                self._run(
                    tmp,
                    "import sys\nwhile True:\n"
                    "    sys.stderr.write('x' * 65536); sys.stderr.flush()\n"
                    "    import time; time.sleep(1.0)\n",
                    timeout=0.5,
                    max_frame_bytes=65536,
                    max_stderr_bytes=1 << 20,
                )
            self.assertIn("timed out", str(cm.exception))
            self.assertLess(time.monotonic() - start, 10.0)
            self._assert_reaped(tmp / "helper.pid")

    def test_direct_timeout_must_be_finite_positive(self):
        for bad in (None, 0.0, -1.0, float("nan"), float("inf")):
            with self.subTest(timeout=bad):
                with self.assertRaises(AnalyzerError):
                    rva.default_frame_runner(
                        [sys.executable, "-c", "pass"],
                        timeout=bad,
                        max_frame_bytes=4096,
                    )


class TextRunnerProcessTests(unittest.TestCase):
    """Real-process tests for the capped text tool runner."""

    def _run(
        self,
        tmp: Path,
        body: str,
        *,
        name: str = "helper.pid",
        timeout: float = 5.0,
        max_stdout_bytes: int = 4096,
        max_stderr_bytes: int = 4096,
    ):
        pid_file = tmp / name
        code = (
            "import os,sys\n"
            f"f = open({str(pid_file)!r},'w'); f.write(str(os.getpid())); f.close()\n"
            + body
        )
        return rva.default_runner(
            [sys.executable, "-c", code],
            timeout=timeout,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
        ), pid_file

    def _assert_reaped(self, pid_file: Path) -> None:
        pid = int(pid_file.read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_silent_hang_times_out_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            start = time.monotonic()
            with self.assertRaises(AnalyzerError) as cm:
                self._run(tmp, "import time\ntime.sleep(60)\n", timeout=1.0)
            self.assertIn("timed out", str(cm.exception))
            self.assertLess(time.monotonic() - start, 10.0)
            self._assert_reaped(tmp / "helper.pid")

    def test_stdout_overflow_kills_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with self.assertRaises(AnalyzerError) as cm:
                self._run(
                    tmp,
                    "import sys\nwhile True:\n"
                    "    sys.stdout.write('x' * 65536); sys.stdout.flush()\n",
                    timeout=10.0,
                    max_stdout_bytes=65536,
                )
            self.assertIn("local tool", str(cm.exception))
            self.assertIn("cap", str(cm.exception))
            self._assert_reaped(tmp / "helper.pid")

    def test_stderr_overflow_kills_and_reaps(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with self.assertRaises(AnalyzerError) as cm:
                self._run(
                    tmp,
                    "import sys\nwhile True:\n"
                    "    sys.stderr.write('y' * 65536); sys.stderr.flush()\n",
                    timeout=10.0,
                    max_stderr_bytes=65536,
                )
            self.assertIn("local tool", str(cm.exception))
            self.assertIn("stderr", str(cm.exception))
            self.assertIn("cap", str(cm.exception))
            self._assert_reaped(tmp / "helper.pid")

    def test_success_decodes_utf8_with_replacement(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            result, _pid = self._run(
                tmp,
                "import sys\n"
                "sys.stdout.buffer.write(b'caf\\xc3\\xa9' + b'\\xff')\n"
                "sys.stderr.write('err')\n",
                timeout=5.0,
                max_stdout_bytes=65536,
                max_stderr_bytes=65536,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "café\ufffd")
            self.assertEqual(result.stderr, "err")

    def test_repeated_runs_do_not_leak_fds_or_children(self):
        if not os.path.isdir("/dev/fd"):
            self.skipTest("requires /dev/fd")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            before = len(os.listdir("/dev/fd"))
            for index in range(5):
                result, _pid = self._run(
                    tmp,
                    "import sys\nsys.stdout.write('ok')\n",
                    name=f"helper-{index}.pid",
                    timeout=5.0,
                    max_stdout_bytes=65536,
                    max_stderr_bytes=65536,
                )
                self.assertEqual(result.returncode, 0)
            after = len(os.listdir("/dev/fd"))
            self.assertLessEqual(after, before + 1)


class ReviewRound4Tests(unittest.TestCase):
    """Fourth-round adversarial tests: bound-fd frame verification and
    inode-exact cleanup."""

    def test_builder_public_path_frame_swap_detected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            external = tmp / "external"
            external.mkdir()
            frames_dir = out / FRAMES_DIRNAME
            for frame_index in range(1, DEFAULT_FRAMES_PER_SHOT + 1):
                (external / f"shot-0001-frame-{frame_index:02d}.png").write_bytes(
                    b"foreign-frame-bytes"
                )
            runner = make_runner(source, cuts=[])
            real_build = rva.build_reference_mechanical_analysis

            def attack_build(*args, **kwargs):
                os.rename(frames_dir, str(frames_dir) + "-orig")
                os.symlink(external, frames_dir)
                try:
                    return real_build(*args, **kwargs)
                finally:
                    os.unlink(frames_dir)
                    os.rename(str(frames_dir) + "-orig", frames_dir)

            with mock.patch.object(
                rva, "build_reference_mechanical_analysis", side_effect=attack_build
            ):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("SHA mismatch", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertEqual(
                (external / "shot-0001-frame-01.png").read_bytes(), b"foreign-frame-bytes"
            )
            self.assertFalse((out / FRAMES_DIRNAME).exists())

    def test_frame_replaced_after_builder_detected_by_bound_fd(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            frames_dir = out / FRAMES_DIRNAME
            runner = make_runner(source, cuts=[])
            real_build = rva.build_reference_mechanical_analysis

            def attack_build(*args, **kwargs):
                result = real_build(*args, **kwargs)
                name = "shot-0001-frame-01.png"
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                frames_fd = os.open(str(frames_dir), flags)
                try:
                    os.unlink(name, dir_fd=frames_fd)
                    fd = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                        0o644,
                        dir_fd=frames_fd,
                    )
                    try:
                        os.write(fd, b"replaced-frame-bytes")
                    finally:
                        os.close(fd)
                finally:
                    os.close(frames_fd)
                return result

            with mock.patch.object(
                rva, "build_reference_mechanical_analysis", side_effect=attack_build
            ):
                with self.assertRaises(AnalyzerError) as cm:
                    analyze_reference_video(source, out, runner=runner)
            self.assertIn("replaced", str(cm.exception))
            self.assertTrue(no_completion_artifacts(out))
            self.assertTrue((out / DIAGNOSTICS_FILENAME).is_file())
            self.assertEqual(
                (frames_dir / "shot-0001-frame-01.png").read_bytes(),
                b"replaced-frame-bytes",
            )

    def test_cleanup_preserves_replaced_completion_entry(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            runner = make_runner(source, cuts=[])
            real_write = rva._write_exclusive

            def attack_write(path, value, **kwargs):
                result = real_write(path, value, **kwargs)
                if Path(path).name == RECEIPT_FILENAME:
                    os.unlink(path)
                    Path(path).write_bytes(b"attacker-replacement")
                return result

            with mock.patch.object(rva, "_write_exclusive", side_effect=attack_write):
                with self.assertRaises(AnalyzerError):
                    analyze_reference_video(source, out, runner=runner)
            self.assertEqual(
                (out / RECEIPT_FILENAME).read_bytes(), b"attacker-replacement"
            )
            self.assertFalse((out / ARTIFACT_FILENAME).exists())

    def test_cleanup_frames_preserves_unknown_entries(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            out = tmp / "out"
            frames_dir = out / FRAMES_DIRNAME
            runner = make_runner(source, cuts=[])
            real_write = rva._write_exclusive
            real_verify = rva._verify_completion_file

            def flaky_write(path, value, **kwargs):
                if Path(path).name == ARTIFACT_FILENAME:
                    raise OSError("simulated disk failure")
                return real_write(path, value, **kwargs)

            def inject_unknown(path, kind, **kwargs):
                if kind == "receipt":
                    (frames_dir / "attacker-planted.txt").write_bytes(b"planted")
                return real_verify(path, kind, **kwargs)

            with mock.patch.object(rva, "_write_exclusive", side_effect=flaky_write), mock.patch.object(
                rva, "_verify_completion_file", side_effect=inject_unknown
            ):
                with self.assertRaises(AnalyzerError):
                    analyze_reference_video(source, out, runner=runner)
            self.assertFalse((frames_dir / "shot-0001-frame.png").exists())
            self.assertTrue((frames_dir / "attacker-planted.txt").is_file())
            self.assertEqual(
                (frames_dir / "attacker-planted.txt").read_bytes(), b"planted"
            )


class TimeoutValidationTests(unittest.TestCase):
    def test_invalid_timeouts_rejected_before_any_output(self):
        for kwargs in (
            {"probe_timeout": None},
            {"probe_timeout": 0.0},
            {"probe_timeout": -1.0},
            {"probe_timeout": float("nan")},
            {"frame_timeout": None},
            {"frame_timeout": 0.0},
            {"frame_timeout": -1.0},
            {"frame_timeout": float("nan")},
            {"detect_timeout": 0.0},
            {"detect_timeout": -1.0},
            {"detect_timeout": float("nan")},
            {"detect_timeout": float("inf")},
        ):
            with self.subTest(kwargs=kwargs):
                with tempfile.TemporaryDirectory() as td:
                    tmp = Path(td)
                    source = make_source(tmp)
                    runner = make_runner(source, cuts=[])
                    with self.assertRaises(AnalyzerError):
                        analyze_reference_video(
                            source, tmp / "out", runner=runner, **kwargs
                        )
                    self.assertFalse((tmp / "out").exists())

    def test_detect_timeout_none_is_derived_and_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            source = make_source(tmp)
            runner = make_runner(source, cuts=[])
            artifact = analyze_reference_video(
                source, tmp / "out", runner=runner, detect_timeout=None
            )
            validate_reference_mechanical_analysis(artifact, verify_files=True)
            self.assertEqual(len(artifact["detected_shots"]), 1)


if __name__ == "__main__":
    unittest.main()
