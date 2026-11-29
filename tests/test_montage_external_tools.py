from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import plistlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import montage_external_tools as tools


class MontageExternalToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="montage-external-tools-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def executable(self, name: str, line: str) -> Path:
        path = self.root / name
        path.write_text("#!/bin/sh\nprintf '%s\\n' " + repr(line) + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_ffmpeg_identity_requires_matching_versions_and_hashes_binaries(self) -> None:
        ffmpeg = self.executable("ffmpeg", "ffmpeg version 8.1.2 Copyright test")
        ffprobe = self.executable("ffprobe", "ffprobe version 8.1.2 Copyright test")
        value = tools.ffmpeg_identity(ffmpeg, ffprobe)
        self.assertEqual(value["version"], "8.1.2")
        self.assertEqual(value["ffmpeg"]["sha256"], hashlib.sha256(ffmpeg.read_bytes()).hexdigest())
        changed = self.executable("ffprobe-other", "ffprobe version 8.1.1 Copyright test")
        with self.assertRaisesRegex(tools.ExternalToolError, "versions differ"):
            tools.ffmpeg_identity(ffmpeg, changed)

    def test_claude_identity_rejects_unexpected_output(self) -> None:
        claude = self.executable("claude", "2.1.207 (Claude Code)")
        self.assertEqual(tools.claude_identity(claude)["version"], "2.1.207")
        wrong = self.executable("other", "Claude unknown")
        with self.assertRaisesRegex(tools.ExternalToolError, "unsupported"):
            tools.claude_identity(wrong)

    def test_executable_identity_requires_absolute_executable(self) -> None:
        with self.assertRaisesRegex(tools.ExternalToolError, "absolute"):
            tools.executable_identity(Path("ffmpeg"), "FFmpeg")
        unavailable = self.root / "unavailable"
        unavailable.write_text("data")
        with self.assertRaisesRegex(tools.ExternalToolError, "unavailable"):
            tools.executable_identity(unavailable, "FFmpeg")

    def test_resolve_identity_reads_bundle_without_launching_it(self) -> None:
        app = self.root / "DaVinci Resolve.app"
        binary = app / "Contents/MacOS/Resolve"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"resolve-binary")
        binary.chmod(0o755)
        info = {"CFBundleShortVersionString": "21.1.0", "CFBundleVersion": "21.1.00014",
                "CFBundleIdentifier": "com.blackmagic-design.DaVinciResolve",
                "CFBundleExecutable": "Resolve"}
        with (app / "Contents/Info.plist").open("wb") as output:
            plistlib.dump(info, output)
        signature = {"cdhash": "abc", "identifier": info["CFBundleIdentifier"],
                     "team_identifier": "TEAM", "authorities": ["Authority"]}
        with patch.object(tools, "resolve_signature", return_value=signature):
            value = tools.resolve_identity(app)
        self.assertEqual(value["version"], "21.1.0")
        self.assertEqual(value["build"], "21.1.00014")
        self.assertEqual(value["binary"]["sha256"], hashlib.sha256(binary.read_bytes()).hexdigest())
        self.assertEqual(value["signature"], signature)

    def test_resolve_signature_accepts_strict_valid_ad_hoc_identity(self) -> None:
        details = "\n".join(["Identifier=com.example.resolve", "CDHash=abc123",
                             "Signature=adhoc", "TeamIdentifier=not set"])
        with patch.object(tools.subprocess, "run", side_effect=[
                SimpleNamespace(returncode=0, stdout="", stderr=""),
                SimpleNamespace(returncode=0, stdout="", stderr=details)]):
            value = tools.resolve_signature(self.root / "Resolve.app")
        self.assertTrue(value["strict_valid"])
        self.assertEqual(value["signature"], "adhoc")
        self.assertEqual(value["authorities"], [])

    def fixture_record(self) -> dict:
        executable = {"path": "/tool", "resolved_path": "/tool", "bytes": 1,
                      "sha256": "a" * 64}
        return {"format": tools.FORMAT, "release_version": "test.1",
                "release_manifest_sha256": "b" * 64,
                "tools": {"FFmpeg": {"version": "8.1.2", "ffmpeg": executable,
                                       "ffprobe": {**executable, "sha256": "c" * 64}},
                          "Claude CLI": {"version": "2.1.207", "executable": executable},
                          "DaVinci Resolve": {"version": "21.1.0", "build": "21.1.00014",
                                               "bundle_identifier": "resolve", "app_path": "/Resolve.app",
                                               "info_plist_sha256": "d" * 64, "binary": executable,
                                               "signature": {"cdhash": "e", "identifier": "resolve",
                                                             "signature": "adhoc", "strict_valid": True,
                                                             "team_identifier": "TEAM",
                                                             "authorities": ["Authority"]}}}}

    def test_attest_retains_immutable_receipt_and_advances_pointer(self) -> None:
        record = self.fixture_record()
        with patch.object(tools.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(tools.montage_release, "update_lock", return_value=nullcontext()), \
                patch.object(tools, "build_record", return_value=record):
            result = tools.attest(self.root, ffmpeg=Path("/ffmpeg"), ffprobe=Path("/ffprobe"),
                                  claude=Path("/claude"), resolve_app=Path("/Resolve.app"))
        self.assertEqual(result, record)
        payload = tools._canonical(record)
        immutable = self.root / tools.STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        self.assertEqual(immutable.read_bytes(), payload)
        self.assertEqual((self.root / tools.POINTER).read_bytes(), payload)

    def test_record_structure_rejects_extra_fields_and_non_absolute_paths(self) -> None:
        record = self.fixture_record()
        tools.validate_record(record)
        record["unexpected"] = True
        with self.assertRaisesRegex(tools.ExternalToolError, "unsupported"):
            tools.validate_record(record)
        record = self.fixture_record()
        record["tools"]["Claude CLI"]["executable"]["path"] = "relative"
        with self.assertRaisesRegex(tools.ExternalToolError, "executable receipt"):
            tools.validate_record(record)

    def test_runtime_revalidates_release_and_every_tool(self) -> None:
        record = self.fixture_record()
        payload = tools._canonical(record)
        pointer = self.root / tools.POINTER
        pointer.parent.mkdir(parents=True)
        pointer.write_bytes(payload)
        immutable = self.root / tools.STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        immutable.parent.mkdir(parents=True)
        immutable.write_bytes(payload)
        release = self.root / "release"
        release.mkdir()
        (release / "RELEASE.json").write_bytes(b"release")
        record["release_manifest_sha256"] = tools.sha256(release / "RELEASE.json")
        payload = tools._canonical(record)
        pointer.write_bytes(payload)
        immutable.unlink()
        immutable = self.root / tools.STORE / (hashlib.sha256(payload).hexdigest() + ".json")
        immutable.write_bytes(payload)
        with patch.object(tools.montage_release, "managed_workspace", return_value=self.root), \
                patch.object(tools, "active_release", return_value=(release, {"version": "test.1"})), \
                patch.object(tools, "ffmpeg_identity", return_value=record["tools"]["FFmpeg"]), \
                patch.object(tools, "claude_identity", return_value=record["tools"]["Claude CLI"]), \
                patch.object(tools, "resolve_identity", return_value=record["tools"]["DaVinci Resolve"]):
            self.assertEqual(tools.runtime(self.root), record)
            with patch.object(tools, "claude_identity", return_value={"version": "changed"}), \
                    self.assertRaisesRegex(tools.ExternalToolError, "changed"):
                tools.runtime(self.root)

    def test_clean_environment_does_not_forward_provider_credentials(self) -> None:
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "secret", "CLAUDE_CODE_OAUTH_TOKEN": "secret",
                                        "PATH": "/bin"}, clear=True):
            self.assertEqual(tools.clean_environment(), {"PATH": "/bin", "LANG": "C", "LC_ALL": "C"})


if __name__ == "__main__":
    unittest.main()
