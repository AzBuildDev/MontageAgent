from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from scripts.native_video_executables import resolve_media_executable
import scripts.native_video_desktop_bridge as bridge
import scripts.native_video_pipeline as pipeline
import tests.test_native_video_desktop_bridge as bridge_tests
from tests.test_native_video_pipeline import FakeBackend, valid_report


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts" / "native_video_desktop_bridge.py"
CSHARP = ROOT / "launcher" / "NativeVideoSemanticApp.cs"
ANALYZE_SCRIPT = ROOT / "scripts" / "analyze_videos.ps1"


def _manifest_entry(root: Path, media: Path) -> dict[str, object]:
    metadata = media.stat()
    relative_path = media.resolve(strict=True).relative_to(root.resolve(strict=True)).as_posix()
    size_bytes = int(metadata.st_size)
    mtime_ns = int(metadata.st_mtime_ns)
    device_id = int(metadata.st_dev)
    inode = int(metadata.st_ino)
    return {
        "selection_id": pipeline.media_selection_id(
            relative_path,
            size_bytes,
            mtime_ns,
            device_id,
            inode,
        ),
        "relative_path": relative_path,
        "size_bytes": size_bytes,
        "mtime_ns": mtime_ns,
        "device_id": device_id,
        "inode": inode,
    }


def _write_manifest(destination: Path, entries: list[dict[str, object]]) -> None:
    destination.write_text(
        json.dumps(
            {
                "artifact": pipeline.SELECTION_MANIFEST_ARTIFACT,
                "schema_version": pipeline.SELECTION_MANIFEST_SCHEMA_VERSION,
                "entries": entries,
            },
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        ),
        encoding="utf-8",
    )


class NativeVideoSelectionManifestTests(unittest.TestCase):
    def test_selection_id_is_stable_portable_and_bound_to_source_identity(self) -> None:
        selection_id = pipeline.media_selection_id("nested/clip.mp4", 123, 456, 7, 8)
        self.assertRegex(selection_id, re.compile(r"^[0-9a-f]{64}$"))
        self.assertEqual(
            selection_id,
            pipeline.media_selection_id("nested/clip.mp4", 123, 456, 7, 8),
        )
        self.assertNotEqual(
            selection_id,
            pipeline.media_selection_id("nested/clip.mp4", 124, 456, 7, 8),
        )
        self.assertNotEqual(
            selection_id,
            pipeline.media_selection_id("nested/clip.mp4", 123, 457, 7, 8),
        )
        self.assertNotEqual(
            selection_id,
            pipeline.media_selection_id("other/clip.mp4", 123, 456, 7, 8),
        )
        self.assertNotEqual(
            selection_id,
            pipeline.media_selection_id("nested/clip.mp4", 123, 456, 7, 9),
        )

        invalid = (
            ("../clip.mp4", 1, 1, 1, 1),
            ("/absolute/clip.mp4", 1, 1, 1, 1),
            (r"nested\clip.mp4", 1, 1, 1, 1),
            ("nested/./clip.mp4", 1, 1, 1, 1),
            ("nested/clip.mp4", True, 1, 1, 1),
            ("nested/clip.mp4", 1, True, 1, 1),
            ("nested/clip.mp4", -1, 1, 1, 1),
            ("nested/clip.mp4", 1, -1, 1, 1),
            ("nested/clip.mp4", 1, 1, True, 1),
            ("nested/clip.mp4", 1, 1, 1, True),
            ("nested/clip.mp4", 1, 1, -1, 1),
            ("nested/clip.mp4", 1, 1, 1, -1),
            (
                "a" * (pipeline.MAX_SELECTION_RELATIVE_PATH_CHARS + 1),
                1,
                1,
                1,
                1,
            ),
        )
        for relative_path, size_bytes, mtime_ns, device_id, inode in invalid:
            with self.subTest(relative_path=relative_path), self.assertRaises(ValueError):
                pipeline.media_selection_id(
                    relative_path,
                    size_bytes,
                    mtime_ns,
                    device_id,
                    inode,
                )

    def test_manifest_loader_is_include_only_deterministic_and_has_no_absolute_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "private-root-marker"
            nested = root / "nested"
            nested.mkdir(parents=True)
            first = nested / "first.mp4"
            second = nested / "second.mov"
            ignored = nested / "notes.txt"
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            ignored.write_text("not media", encoding="utf-8")
            manifest = base / "selection.json"
            entry = _manifest_entry(root, second)
            _write_manifest(manifest, [entry])

            loaded = pipeline._load_selection_manifest(
                manifest,
                root.resolve(strict=True),
                max_discovered_videos=10,
            )
            self.assertEqual(loaded, [(second, pipeline._source_fingerprint(second))])
            rendered = manifest.read_text(encoding="utf-8")
            self.assertNotIn(str(root), rendered)
            self.assertNotIn(str(second), rendered)
            self.assertEqual(json.loads(rendered)["entries"], [entry])

    def test_appledouble_sidecars_are_filtered_from_discovery_and_old_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "media"
            nested = root / "camera"
            nested.mkdir(parents=True)
            video = nested / "clip.MP4"
            sidecar = nested / "._clip.MP4"
            video.write_bytes(b"video")
            sidecar.write_bytes(b"appledouble metadata")

            self.assertEqual(list(pipeline._iter_video_files(root)), [video])

            manifest = base / "old-selection.json"
            _write_manifest(
                manifest,
                [_manifest_entry(root, sidecar), _manifest_entry(root, video)],
            )
            loaded = pipeline._load_selection_manifest(
                manifest,
                root.resolve(strict=True),
                max_discovered_videos=10,
            )
            self.assertEqual(loaded, [(video, pipeline._source_fingerprint(video))])

            _write_manifest(manifest, [_manifest_entry(root, sidecar)])
            with self.assertRaisesRegex(ValueError, "no supported video files"):
                pipeline._load_selection_manifest(
                    manifest,
                    root.resolve(strict=True),
                    max_discovered_videos=10,
                )

    def test_manifest_rejects_empty_duplicate_unknown_escape_and_source_change(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "media"
            root.mkdir()
            media = root / "clip.mp4"
            media.write_bytes(b"original")
            manifest = base / "selection.json"
            entry = _manifest_entry(root, media)

            bad_entries = (
                [],
                [entry, dict(entry)],
                [
                    {
                        "selection_id": "0" * 64,
                        "relative_path": "../outside.mp4",
                        "size_bytes": 1,
                        "mtime_ns": 1,
                        "device_id": 1,
                        "inode": 1,
                    }
                ],
                [
                    {
                        "selection_id": pipeline.media_selection_id(
                            "missing.mp4", 1, 1, 1, 1
                        ),
                        "relative_path": "missing.mp4",
                        "size_bytes": 1,
                        "mtime_ns": 1,
                        "device_id": 1,
                        "inode": 1,
                    }
                ],
            )
            for entries in bad_entries:
                with self.subTest(entries=entries):
                    _write_manifest(manifest, entries)
                    with self.assertRaises(ValueError):
                        pipeline._load_selection_manifest(
                            manifest,
                            root.resolve(strict=True),
                            max_discovered_videos=10,
                        )

            _write_manifest(manifest, [entry])
            media.write_bytes(b"changed-after-inspection")
            with self.assertRaisesRegex(ValueError, "changed"):
                pipeline._load_selection_manifest(
                    manifest,
                    root.resolve(strict=True),
                    max_discovered_videos=10,
                )

    def test_manifest_rejects_nonfinite_oversized_changed_and_reparse_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "media"
            root.mkdir()
            media = root / "clip.mp4"
            media.write_bytes(b"video")
            manifest = base / "selection.json"

            manifest.write_text(
                '{"artifact":"NATIVE_VIDEO_SELECTION","schema_version":1,"entries":NaN}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "strict UTF-8 JSON"):
                pipeline._load_selection_manifest(
                    manifest,
                    root.resolve(strict=True),
                    max_discovered_videos=10,
                )

            manifest.write_text(
                '{"artifact":"NATIVE_VIDEO_SELECTION",'
                '"artifact":"NATIVE_VIDEO_SELECTION",'
                '"schema_version":1,"entries":[]}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "strict UTF-8 JSON"):
                pipeline._load_selection_manifest(
                    manifest,
                    root.resolve(strict=True),
                    max_discovered_videos=10,
                )

            _write_manifest(manifest, [_manifest_entry(root, media)])
            with mock.patch.object(pipeline, "MAX_SELECTION_MANIFEST_BYTES", 8):
                with self.assertRaisesRegex(ValueError, "size"):
                    pipeline._load_selection_manifest(
                        manifest,
                        root.resolve(strict=True),
                        max_discovered_videos=10,
                    )

            with mock.patch.object(pipeline, "_is_reparse_path", return_value=True):
                with self.assertRaisesRegex(ValueError, "reparse"):
                    pipeline._load_selection_manifest(
                        manifest,
                        root.resolve(strict=True),
                        max_discovered_videos=10,
                    )

            real_fingerprint = pipeline._source_fingerprint(manifest)
            changed_fingerprint = (
                real_fingerprint[0],
                real_fingerprint[1],
                real_fingerprint[2],
                real_fingerprint[3] + 1,
            )
            with mock.patch.object(
                pipeline,
                "_source_fingerprint",
                side_effect=(real_fingerprint, changed_fingerprint),
            ):
                with self.assertRaisesRegex(ValueError, "changed"):
                    pipeline._load_selection_manifest(
                        manifest,
                        root.resolve(strict=True),
                        max_discovered_videos=10,
                    )

    def test_manifest_hardlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "media"
            root.mkdir()
            media = root / "clip.mp4"
            media.write_bytes(b"video")
            manifest = base / "selection.json"
            alias = base / "selection-hardlink.json"
            _write_manifest(manifest, [_manifest_entry(root, media)])
            try:
                alias.hardlink_to(manifest)
            except OSError:
                self.skipTest("hardlink creation is unavailable on this filesystem")
            self.assertGreater(manifest.stat().st_nlink, 1)
            with self.assertRaisesRegex(ValueError, "single-link"):
                pipeline._load_selection_manifest(
                    manifest,
                    root.resolve(strict=True),
                    max_discovered_videos=10,
                )

    def test_pipeline_and_database_contain_only_manifest_selected_video(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "media"
            root.mkdir()
            selected = root / "selected.mp4"
            excluded = root / "excluded.mp4"
            ffmpeg = resolve_media_executable("ffmpeg")
            for destination, colour in ((selected, "red"), (excluded, "blue")):
                subprocess.run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={colour}:s=64x64:r=1:d=1",
                        "-an",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(destination),
                    ],
                    check=True,
                    timeout=20,
                )
            manifest = base / "selection.json"
            _write_manifest(manifest, [_manifest_entry(root, selected)])
            database = base / "selected.sqlite"
            backend = FakeBackend(valid_report(1.0))

            result = pipeline.run_directory(
                root,
                database,
                backend=backend,
                primary_model=("q", "qr"),
                review_model=("g", "gr"),
                source_root_id="selection-test",
                selection_manifest=manifest,
                selection_manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
            )

            self.assertEqual(result, [("selected.mp4", "machine_reviewed")])
            self.assertEqual(len(backend.prompts), 3)
            with closing(sqlite3.connect(database)) as connection:
                relative_paths = connection.execute(
                    "SELECT DISTINCT relative_path FROM native_video_attempts"
                ).fetchall()
                self.assertEqual(relative_paths, [("selected.mp4",)])
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM native_video_runs").fetchone()[0],
                    3,
                )

    def test_powershell_entrypoint_forwards_strict_selection_manifest(self) -> None:
        source = ANALYZE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("[string]$SelectionManifest", source)
        self.assertIn("[string]$SelectionManifestSha256", source)
        self.assertIn("$MediaFile -and $SelectionManifest", source)
        self.assertIn("$MaxVideos -gt 0 -and $SelectionManifest", source)
        self.assertIn('Test-Path -LiteralPath $SelectionManifest -PathType Leaf', source)
        self.assertIn('"--selection-manifest", $SelectionManifest', source)
        self.assertIn(
            '"--selection-manifest-sha256", $SelectionManifestSha256.ToLowerInvariant()',
            source,
        )


class NativeVideoFolderProbeTests(unittest.TestCase):
    def test_probe_returns_bounded_video_parameters_without_echoing_private_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            executable = base / "ffprobe.exe"
            media = base / "private-source-name.mp4"
            executable.write_bytes(b"stub")
            media.write_bytes(b"video")
            payload = {
                "streams": [
                    {
                        "codec_name": "h264",
                        "width": 1920,
                        "height": 1080,
                        "pix_fmt": "yuv420p",
                        "avg_frame_rate": "30000/1001",
                        "bit_rate": "12000000",
                    }
                ],
                "format": {
                    "duration": "12.3456",
                    "bit_rate": "13000000",
                    "filename": r"C:\Users\private\secret.mp4",
                },
            }
            completed = subprocess.CompletedProcess(
                [str(executable)],
                0,
                stdout=json.dumps(payload),
                stderr="private stderr should never escape",
            )
            with mock.patch.object(bridge.subprocess, "run", return_value=completed) as run:
                result = bridge.probe_media_parameters(executable, media)

            self.assertEqual(
                result,
                {
                    "duration_seconds": 12.3456,
                    "width": 1920,
                    "height": 1080,
                    "frame_rate": round(30000 / 1001, 6),
                    "codec_name": "h264",
                    "pixel_format": "yuv420p",
                    "bit_rate": 12000000,
                    "probe_state": "ready",
                },
            )
            serialized = json.dumps(result, ensure_ascii=False)
            self.assertNotIn("private", serialized)
            self.assertNotIn(str(media), serialized)
            arguments, keywords = run.call_args
            self.assertEqual(arguments[0][-1], str(media))
            self.assertNotIn("shell", keywords)
            self.assertEqual(keywords["stderr"], subprocess.DEVNULL)
            self.assertLessEqual(keywords["timeout"], bridge.MEDIA_PROBE_TIMEOUT_SECONDS)

    def test_probe_timeout_failure_oversize_and_malicious_json_degrade_per_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            executable = base / "ffprobe.exe"
            media = base / "clip.mp4"
            executable.write_bytes(b"stub")
            media.write_bytes(b"video")
            unknown = bridge._unknown_media_probe()

            failures: tuple[object, ...] = (
                subprocess.TimeoutExpired([str(executable)], 0.01),
                subprocess.CompletedProcess(
                    [str(executable)], 7, stdout="", stderr="private-error"
                ),
                subprocess.CompletedProcess(
                    [str(executable)],
                    0,
                    stdout="x" * (bridge.MAX_LINE_BYTES + 1),
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    [str(executable)],
                    0,
                    stdout='{"streams":[],"format":{"duration":NaN}}',
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    [str(executable)],
                    0,
                    stdout='{"streams":{},"streams":[],"format":{}}',
                    stderr="",
                ),
            )
            for outcome in failures:
                with self.subTest(outcome=type(outcome).__name__):
                    patcher = (
                        mock.patch.object(bridge.subprocess, "run", side_effect=outcome)
                        if isinstance(outcome, BaseException)
                        else mock.patch.object(bridge.subprocess, "run", return_value=outcome)
                    )
                    with patcher:
                        self.assertEqual(
                            bridge.probe_media_parameters(executable, media),
                            unknown,
                        )

            malicious = subprocess.CompletedProcess(
                [str(executable)],
                0,
                stdout=json.dumps(
                    {
                        "streams": [
                            {
                                "codec_name": "x" * 10_000,
                                "width": -1,
                                "height": 10**20,
                                "pix_fmt": ["not", "text"],
                                "avg_frame_rate": "1/0",
                                "bit_rate": "nan",
                            }
                        ],
                        "format": {"duration": "nan", "bit_rate": "-1"},
                    }
                ),
                stderr="",
            )
            with mock.patch.object(bridge.subprocess, "run", return_value=malicious):
                result = bridge.probe_media_parameters(executable, media)
            self.assertEqual(result, unknown)

    def test_probe_missing_executable_and_invalid_timeout_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            media = Path(temp) / "clip.mp4"
            media.write_bytes(b"video")
            self.assertEqual(
                bridge.probe_media_parameters(None, media),
                bridge._unknown_media_probe(),
            )
            missing = Path(temp) / "missing-ffprobe.exe"
            self.assertEqual(
                bridge.probe_media_parameters(missing, media),
                bridge._unknown_media_probe(),
            )
            executable = Path(temp) / "ffprobe.exe"
            executable.write_bytes(b"stub")
            for timeout in (0, -1, float("nan"), float("inf")):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    bridge.probe_media_parameters(
                        executable,
                        media,
                        timeout_seconds=timeout,
                    )


class NativeVideoFolderInspectionServiceTests(unittest.TestCase):
    def _make_service(self, base: Path):
        fixture = bridge_tests.NativeVideoDesktopBridgeServiceTests(
            "test_search_hydrates_result_reuses_encoder_and_keeps_database_immutable"
        )
        return fixture.make_service(base)

    def test_reparse_probe_fails_closed_when_lstat_cannot_verify_a_path(self) -> None:
        with mock.patch.object(Path, "lstat", side_effect=PermissionError("denied")):
            self.assertTrue(bridge._is_reparse_point(Path("unverified")))

    def test_inspect_folder_returns_complete_bounded_stable_relative_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, first_media, _encoder, _calls = self._make_service(base)
            media_root = first_media.parent
            nested = media_root / "nested"
            nested.mkdir()
            second_media = nested / "second.mov"
            second_media.write_bytes(b"second-video")
            (nested / "not-a-video.txt").write_text("ignored", encoding="utf-8")
            try:
                with mock.patch.object(service, "_inspection_ffprobe", return_value=None):
                    first = service.dispatch(
                        "media.inspect_folder", {"media_root": str(media_root)}
                    )
                    second = service.dispatch(
                        "media.inspect_folder", {"media_root": str(media_root)}
                    )
            finally:
                service.close()


            self.assertEqual(first, second)
            self.assertEqual(first["media_root"], str(media_root.resolve(strict=True)))
            self.assertEqual(first["video_count"], 2)
            self.assertEqual(
                first["total_bytes"], first_media.stat().st_size + second_media.stat().st_size
            )
            self.assertEqual(
                [video["relative_path"] for video in first["videos"]],
                ["current-clip.mp4", "nested/second.mov"],
            )
            expected_video_keys = {
                "selection_id",
                "file_name",
                "relative_path",
                "size_bytes",
                "duration_seconds",
                "width",
                "height",
                "frame_rate",
                "codec_name",
                "pixel_format",
                "bit_rate",
                "probe_state",
            }
            for video in first["videos"]:
                with self.subTest(video=video["relative_path"]):
                    self.assertEqual(set(video), expected_video_keys)
                    self.assertRegex(video["selection_id"], r"^[0-9a-f]{64}$")
                    self.assertLessEqual(
                        len(video["relative_path"]),
                        pipeline.MAX_SELECTION_RELATIVE_PATH_CHARS,
                    )
                    self.assertLessEqual(
                        len(video["file_name"]), bridge.MAX_MEDIA_FILE_NAME_CHARS
                    )
                    self.assertEqual(video["probe_state"], "metadata_unavailable")
                    for key in (
                        "duration_seconds",
                        "width",
                        "height",
                        "frame_rate",
                        "codec_name",
                        "pixel_format",
                        "bit_rate",
                    ):
                        self.assertIsNone(video[key])
            rendered_videos = json.dumps(first["videos"], ensure_ascii=False)
            self.assertNotIn(str(media_root), rendered_videos)
            self.assertNotIn(str(first_media), rendered_videos)
            self.assertNotIn("device_id", rendered_videos)
            self.assertNotIn("mtime_ns", rendered_videos)

    def test_inspect_folder_emits_thread_safe_real_per_file_progress_in_stable_result_order(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, first_media, _encoder, _calls = self._make_service(base)
            media_root = first_media.parent
            for name in ("alpha.mp4", "bravo.mp4", "charlie.mp4"):
                (media_root / name).write_bytes(name.encode("ascii"))

            events: list[dict[str, object]] = []
            sink_lock = threading.Lock()
            concurrent_sink_calls = 0

            def event_sink(event: dict[str, object]) -> None:
                nonlocal concurrent_sink_calls
                if not sink_lock.acquire(blocking=False):
                    concurrent_sink_calls += 1
                    sink_lock.acquire()
                try:
                    # Make an unlocked callback overlap reliably if worker
                    # threads are allowed to invoke the sink concurrently.
                    threading.Event().wait(0.005)
                    events.append(event)
                finally:
                    sink_lock.release()

            original_inventory_entry = service._inventory_entry

            def delayed_inventory_entry(root, path, **kwargs):
                delays = {
                    "alpha.mp4": 0.04,
                    "bravo.mp4": 0.03,
                    "charlie.mp4": 0.02,
                    first_media.name: 0.01,
                }
                threading.Event().wait(delays[path.name])
                return original_inventory_entry(root, path, **kwargs)

            service.set_event_sink(event_sink)
            try:
                with (
                    mock.patch.object(service, "_inspection_ffprobe", return_value=None),
                    mock.patch.object(
                        service,
                        "_inventory_entry",
                        side_effect=delayed_inventory_entry,
                    ),
                ):
                    result = service.inspect_folder(str(media_root))
            finally:
                service.close()

            self.assertEqual(concurrent_sink_calls, 0)
            self.assertEqual(
                [video["relative_path"] for video in result["videos"]],
                ["alpha.mp4", "bravo.mp4", "charlie.mp4", first_media.name],
            )
            progress_events = [
                event for event in events if event["event"] == "media.inspection_progress"
            ]
            self.assertEqual(len(progress_events), 5)
            payloads = [event["data"] for event in progress_events]
            self.assertEqual([payload["completed"] for payload in payloads], [0, 1, 2, 3, 4])
            self.assertEqual([payload["remaining"] for payload in payloads], [4, 3, 2, 1, 0])
            self.assertEqual([payload["total"] for payload in payloads], [4] * 5)
            self.assertEqual(payloads[0]["state"], "running")
            self.assertEqual(payloads[-1]["state"], "completed")
            self.assertEqual(payloads[-1]["progress"], 1.0)
            self.assertIsNone(payloads[0]["current_file"])
            self.assertEqual(
                {payload["current_file"] for payload in payloads[1:]},
                {"alpha.mp4", "bravo.mp4", "charlie.mp4", first_media.name},
            )
            serialized = json.dumps(progress_events, ensure_ascii=False)
            self.assertNotIn(str(media_root), serialized)

    def test_inspect_folder_ignores_appledouble_sidecars_for_every_media_extension(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, first_media, _encoder, _calls = self._make_service(base)
            media_root = first_media.parent
            nested = media_root / "nested"
            nested.mkdir()
            for extension in bridge.MEDIA_EXTENSIONS:
                (nested / ("._metadata" + extension.upper())).write_bytes(
                    b"not-video-appledouble-metadata"
                )
            try:
                with mock.patch.object(service, "_inspection_ffprobe", return_value=None):
                    result = service.inspect_folder(str(media_root))
            finally:
                service.close()

            self.assertEqual(result["video_count"], 1)
            self.assertEqual(result["total_bytes"], first_media.stat().st_size)
            self.assertEqual(
                [video["relative_path"] for video in result["videos"]],
                ["current-clip.mp4"],
            )

    def test_inspect_empty_folder_returns_zero_but_analysis_still_rejects_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, _media, _encoder, _calls = self._make_service(base)
            empty_root = base / "empty-media"
            empty_root.mkdir()
            try:
                result = service.dispatch(
                    "media.inspect_folder", {"media_root": str(empty_root)}
                )
                self.assertEqual(
                    result,
                    {
                        "media_root": str(empty_root.resolve(strict=True)),
                        "video_count": 0,
                        "total_bytes": 0,
                        "videos": [],
                    },
                )
                with self.assertRaises(bridge.BridgeError) as caught:
                    service.dispatch("analysis.start", {"media_root": str(empty_root)})
                self.assertEqual(caught.exception.code, "media_empty")
            finally:
                service.close()

    def test_inspect_folder_fails_closed_when_a_subtree_cannot_be_enumerated(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, media, _encoder, _calls = self._make_service(base)
            private_path = media.parent / "private-subtree-name"

            def denied_walk(_root, *, followlinks, onerror):
                self.assertFalse(followlinks)
                self.assertTrue(callable(onerror))
                onerror(PermissionError(str(private_path)))
                return []

            try:
                with mock.patch.object(bridge.os, "walk", side_effect=denied_walk):
                    with self.assertRaises(bridge.BridgeError) as caught:
                        service.inspect_folder(str(media.parent))
                self.assertEqual(caught.exception.code, "media_enumeration_failed")
                self.assertNotIn(str(private_path), caught.exception.message)
                self.assertNotIn("private-subtree-name", caught.exception.message)
            finally:
                service.close()

    def test_real_ffprobe_integration_populates_video_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, media, _encoder, _calls = self._make_service(base)
            try:
                subprocess.run(
                    [
                        resolve_media_executable("ffmpeg"),
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=green:s=64x32:r=2:d=1",
                        "-an",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(media),
                    ],
                    check=True,
                    timeout=20,
                )
                result = service.inspect_folder(str(media.parent))
            finally:
                service.close()

            self.assertEqual(result["video_count"], 1)
            video = result["videos"][0]
            self.assertEqual(video["probe_state"], "ready")
            self.assertEqual((video["width"], video["height"]), (64, 32))
            self.assertAlmostEqual(video["duration_seconds"], 1.0, places=2)
            self.assertAlmostEqual(video["frame_rate"], 2.0, places=2)
            self.assertEqual(video["codec_name"], "h264")
            self.assertEqual(video["pixel_format"], "yuv420p")

    def test_dispatch_rejects_invalid_selection_shapes_empty_duplicate_and_stale_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, first_media, _encoder, _calls = self._make_service(base)
            media_root = first_media.parent
            second_media = media_root / "second.mp4"
            second_media.write_bytes(b"second-video")
            try:
                inspection = service.inspect_folder(str(media_root))
                ids = [video["selection_id"] for video in inspection["videos"]]
                unknown_id = "f" * 64
                if unknown_id in ids:
                    unknown_id = "e" * 64
                invalid_cases = (
                    (None, "selection_invalid"),
                    ("not-a-list", "selection_invalid"),
                    ([], "selection_empty"),
                    ([ids[0], ids[0]], "selection_duplicate"),
                    ([unknown_id], "selection_stale"),
                    ([123], "selection_invalid"),
                    ([ids[0].upper()], "selection_invalid"),
                    (ids + [unknown_id], "selection_invalid"),
                )
                for selected_ids, expected_code in invalid_cases:
                    with self.subTest(selected_ids=selected_ids), self.assertRaises(
                        bridge.BridgeError
                    ) as caught:
                        service.dispatch(
                            "analysis.start",
                            {
                                "media_root": str(media_root),
                                "selected_video_ids": selected_ids,
                            },
                        )
                    self.assertEqual(caught.exception.code, expected_code)

                invalid_requests = (
                    ("media.inspect_folder", {}),
                    (
                        "media.inspect_folder",
                        {"media_root": str(media_root), "extra": True},
                    ),
                    ("analysis.start", {"selected_video_ids": ids}),
                    (
                        "analysis.start",
                        {
                            "media_root": str(media_root),
                            "selected_video_ids": ids,
                            "extra": True,
                        },
                    ),
                )
                for method, params in invalid_requests:
                    with self.subTest(method=method, params=params), self.assertRaises(
                        bridge.BridgeError
                    ) as caught:
                        service.dispatch(method, params)
                    self.assertEqual(caught.exception.code, "params_invalid")
            finally:
                service.close()

    def test_analysis_start_defaults_to_all_and_explicit_selection_reaches_worker(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, first_media, _encoder, _calls = self._make_service(base)
            media_root = first_media.parent
            second_media = media_root / "second.mp4"
            second_media.write_bytes(b"second-video")
            captured: list[tuple[str, Path, tuple[bridge.MediaSelectionEntry, ...]]] = []
            worker_finished = threading.Event()

            def fake_worker(operation_id, root, selected_media):
                captured.append((operation_id, root, tuple(selected_media)))
                worker_finished.set()

            service._analysis_worker = fake_worker
            try:
                inspection = service.inspect_folder(str(media_root))
                selected_id = next(
                    video["selection_id"]
                    for video in inspection["videos"]
                    if video["file_name"] == second_media.name
                )

                legacy = service.dispatch(
                    "analysis.start", {"media_root": str(media_root)}
                )
                self.assertTrue(worker_finished.wait(3), "legacy all-selection worker did not run")
                service._analysis_thread.join(timeout=3)
                self.assertEqual(legacy["video_count"], 2)
                self.assertEqual(
                    [entry.relative_path for entry in captured[-1][2]],
                    ["current-clip.mp4", "second.mp4"],
                )

                worker_finished.clear()
                explicit = service.dispatch(
                    "analysis.start",
                    {
                        "media_root": str(media_root),
                        "selected_video_ids": [selected_id],
                    },
                )
                self.assertTrue(worker_finished.wait(3), "explicit-selection worker did not run")
                service._analysis_thread.join(timeout=3)
                self.assertEqual(explicit["video_count"], 1)
                self.assertEqual(
                    [entry.relative_path for entry in captured[-1][2]],
                    ["second.mp4"],
                )
                self.assertEqual(captured[-1][2][0].selection_id, selected_id)
            finally:
                service.close()

    def test_selection_manifest_is_relative_and_pipeline_rejects_post_write_change(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, media, _encoder, _calls = self._make_service(base)
            media_root = media.parent.resolve(strict=True)
            try:
                inspection = service.inspect_folder(str(media_root))
                selection_id = inspection["videos"][0]["selection_id"]
                selected = service._selected_inventory(media_root, [selection_id])
                manifest = base / "VIDEO_SELECTION.json"
                written_manifest, manifest_sha256 = service._write_selection_manifest(
                    manifest, selected
                )
                self.assertEqual(written_manifest, manifest.resolve(strict=True))
                self.assertEqual(
                    manifest_sha256,
                    hashlib.sha256(manifest.read_bytes()).hexdigest(),
                )
                payload = json.loads(manifest.read_text(encoding="utf-8"))
                self.assertEqual(
                    set(payload), {"artifact", "schema_version", "entries"}
                )
                self.assertEqual(
                    set(payload["entries"][0]),
                    {
                        "selection_id",
                        "relative_path",
                        "device_id",
                        "inode",
                        "size_bytes",
                        "mtime_ns",
                    },
                )
                self.assertEqual(payload["entries"][0]["relative_path"], media.name)
                rendered = manifest.read_text(encoding="utf-8")
                self.assertNotIn(str(media_root), rendered)
                self.assertNotIn(str(media), rendered)
                self.assertEqual(
                    pipeline._load_selection_manifest(
                        manifest,
                        media_root,
                        max_discovered_videos=bridge.MAX_MEDIA_COUNT,
                        expected_sha256=manifest_sha256,
                    )[0][0],
                    media,
                )

                original_manifest = manifest.read_bytes()
                manifest.write_bytes(original_manifest + b" ")
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    pipeline._load_selection_manifest(
                        manifest,
                        media_root,
                        max_discovered_videos=bridge.MAX_MEDIA_COUNT,
                        expected_sha256=manifest_sha256,
                    )
                manifest.write_bytes(original_manifest)

                media.write_bytes(b"changed-after-manifest")
                with self.assertRaisesRegex(ValueError, "changed"):
                    pipeline._load_selection_manifest(
                        manifest,
                        media_root,
                        max_discovered_videos=bridge.MAX_MEDIA_COUNT,
                    )
                with self.assertRaises(bridge.BridgeError) as caught:
                    service.start_analysis(str(media_root), [selection_id])
                self.assertEqual(caught.exception.code, "selection_stale")
            finally:
                service.close()

    def test_media_root_reparse_ancestor_and_nested_reparse_are_rejected_without_path_leak(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            service, _database, media, _encoder, _calls = self._make_service(base)
            media_root = media.parent.resolve(strict=True)
            original_reparse = bridge._is_reparse_point
            marked_ancestor = media_root.parent

            def ancestor_is_reparse(path: Path) -> bool:
                return Path(path) == marked_ancestor or original_reparse(path)

            try:
                with mock.patch.object(
                    bridge, "_is_reparse_point", side_effect=ancestor_is_reparse
                ), self.assertRaises(bridge.BridgeError) as caught:
                    service.inspect_folder(str(media_root))
                self.assertEqual(caught.exception.code, "media_root_unsafe")
                self.assertNotIn(str(marked_ancestor), caught.exception.message)

                blocked = media_root / "blocked-private-directory"
                blocked.mkdir()

                def nested_is_reparse(path: Path) -> bool:
                    return Path(path) == blocked or original_reparse(path)

                with mock.patch.object(
                    bridge, "_is_reparse_point", side_effect=nested_is_reparse
                ), self.assertRaises(bridge.BridgeError) as caught:
                    service.inspect_folder(str(media_root))
                self.assertEqual(caught.exception.code, "media_path_unsafe")
                self.assertNotIn(str(media_root), caught.exception.message)
                self.assertNotIn("blocked-private-directory", caught.exception.message)
            finally:
                service.close()


class NativeVideoSelectionUiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = CSHARP.read_text(encoding="utf-8")

    def test_checkbox_grid_lists_all_parameters_and_is_accessible_without_motion(self) -> None:
        source = self.source
        dialog_start = source.index("internal sealed class VideoSelectionDialog")
        dialog_end = source.index("internal sealed class MainForm", dialog_start)
        dialog = source[dialog_start:dialog_end]
        self.assertIn("internal sealed class MediaGridView : DataGridView", source)
        self.assertIn("new DataGridViewCheckBoxColumn()", dialog)
        for header in (
            "选择", "文件名", "相对路径", "时长", "分辨率", "帧率",
            "编码", "像素格式", "码率", "大小", "读取状态",
        ):
            with self.subTest(header=header):
                self.assertIn('"' + header + '"', dialog)
        for accessible_text in (
            "选择要分析的视频",
            "文件夹中的全部视频及参数",
            "取消选择全部视频",
            "选择全部视频",
            "确认本次要分析的视频",
        ):
            with self.subTest(accessible_text=accessible_text):
                self.assertIn('AccessibleName = "' + accessible_text + '"', dialog)
        self.assertIn("row.AccessibilityObject.Name = description", dialog)
        self.assertIn("Keys.Space", dialog)
        self.assertIn("e.Control && e.KeyCode == Keys.A", dialog)
        self.assertNotIn("Timer", dialog)
        self.assertNotIn("Thread.Sleep", dialog)
        self.assertNotIn("async ", dialog)

    def test_default_all_all_none_counts_empty_guard_and_review_flow_are_wired(self) -> None:
        source = self.source
        inspect_start = source.index("private async Task InspectSelectedFolderAsync")
        inspect_end = source.index("private void ShowVideoSelectionDialog", inspect_start)
        inspect = source[inspect_start:inspect_end]
        self.assertIn('SendAsync(\n                    "media.inspect_folder"', inspect)
        self.assertIn("selectedVideoIds.Clear()", inspect)
        self.assertIn("selectedVideoIds.Add(item.SelectionId)", inspect)
        self.assertIn("ShowVideoSelectionDialog()", inspect)

        dialog_start = source.index("internal sealed class VideoSelectionDialog")
        dialog_end = source.index("internal sealed class MainForm", dialog_start)
        dialog = source[dialog_start:dialog_end]
        self.assertIn('new FlatButton("全选"', dialog)
        self.assertIn('new FlatButton("全不选"', dialog)
        self.assertIn("SetAllChecks(true)", dialog)
        self.assertIn("SetAllChecks(false)", dialog)
        self.assertIn('"已选 " + selectedCount', dialog)
        self.assertIn('" / " + items.Count', dialog)
        self.assertIn("confirmButton.Enabled = selectedCount > 0", dialog)

        action_start = source.index("private void UpdateActionState")
        action_end = source.index("private void SetBusyStatus", action_start)
        self.assertIn("SelectedVideoCount() > 0", source[action_start:action_end])
        self.assertIn(
            'modifySelectionButton.Click += delegate { ShowVideoSelectionDialog(); }',
            source,
        )

    def test_start_sends_ordered_selected_ids_and_build_remains_native_x64(self) -> None:
        source = self.source
        start = source.index("private async Task StartAnalysisAsync")
        end = source.index("private async Task CancelAnalysisAsync", start)
        method = source[start:end]
        self.assertIn("SelectedVideoCount() == 0", method)
        self.assertIn(
            'parameters["selected_video_ids"] = OrderedSelectedVideoIds()', method
        )
        self.assertIn('bridge.SendAsync("analysis.start", parameters)', method)

        build_source = (ROOT / "scripts" / "build_native_video_semantic_app.ps1").read_text(
            encoding="utf-8"
        )
        self.assertIn('Framework64\\v4.0.30319\\csc.exe', build_source)
        self.assertIn('"/platform:x64"', build_source)


if __name__ == "__main__":
    unittest.main()
