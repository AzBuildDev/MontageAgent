from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("zsh"), "macOS zsh packaging")
class MacOSAppSigningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="montage signing ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        (self.root / "scripts/build_macos_app.sh").write_bytes(
            (ROOT / "scripts/build_macos_app.sh").read_bytes()
        )
        (self.root / "scripts/bridge_fixture.py").write_text("# local packaging fixture\n")
        (self.root / "packaging").mkdir()
        (self.root / "packaging/macos-runtime-files.txt").write_text("scripts/bridge_fixture.py\n")
        # Use the real checksum-pinned closure so the builder reaches signing
        # without weakening its vendor path or content verification.
        for name in ("macos-source-color-codec.json", "macos-offline-drx-codec.json"):
            codec_manifest = ROOT / "packaging" / name
            shutil.copy2(codec_manifest, self.root / "packaging" / name)
            for row in json.loads(codec_manifest.read_text())["files"]:
                source = ROOT / row["path"]
                target = self.root / row["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        license_entries = ["LICENSE", "THIRD_PARTY_NOTICES.md", "vendor/dependency/LICENSE",
                           "packaging/licenses/External-AGPL.txt",
                           "packaging/release-dependencies.json"]
        (self.root / "packaging/app-license-files.txt").write_text(
            "# fixture App license evidence\n" + "\n".join(license_entries) + "\n")
        for name in license_entries:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("license fixture for " + name + "\n")
        package = self.root / "macos/MontageAgent"
        (package / ".build/release").mkdir(parents=True)
        (package / ".build/release/MontageAgent").write_bytes(b"packaging fixture")
        (package / "Resources").mkdir()
        (package / "Resources/Info.plist").write_text("<plist><dict/></plist>\n")
        (self.root / "contracts").mkdir()
        self.bin = self.root / "test-bin"
        self.bin.mkdir()
        self.log = self.root / "tool-calls.jsonl"
        # Hermetic tools record argv only. They do not sign, compile or access
        # real certificates, production bundles, databases or media.
        stub = f"#!{sys.executable}\n" + """import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
with open(os.environ['SIGNING_TEST_LOG'], 'a') as stream:
    stream.write(json.dumps([name, *sys.argv[1:]]) + '\\n')
if name == 'codesign':
    if '--sign' in sys.argv and os.environ.get('SIGNING_TEST_FAIL_SIGN') == '1':
        sys.exit(31)
    if '--verify' in sys.argv and os.environ.get('SIGNING_TEST_FAIL_VERIFY') == '1':
        sys.exit(32)
    if '-d' in sys.argv:
        detail_mode = os.environ.get('SIGNING_TEST_DETAIL_MODE', 'valid')
        if detail_mode == 'authority':
            print('Authority=Apple Development: Fixture', file=sys.stderr)
            print('CodeDirectory v=20400 size=1 flags=0x0(none)', file=sys.stderr)
        else:
            print('Authority=Developer ID Application: Fixture', file=sys.stderr)
            flags = '0x0(none)' if detail_mode == 'runtime' else '0x10000(runtime)'
            print(f'CodeDirectory v=20500 size=1 flags={flags}', file=sys.stderr)
            if detail_mode != 'timestamp':
                print('Timestamp=Oct 9, 2026 at 9:30:00 PM', file=sys.stderr)
"""
        for name in ("swift", "codesign"):
            path = self.bin / name
            path.write_text(stub)
            path.chmod(0o755)
        self.app = self.root / "dist/Montage Agent.app"

    def run_build(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        for key in ("MONTAGE_CODESIGN_IDENTITY", "MONTAGE_APP_BUNDLE_NAME",
                    "MONTAGE_SWIFT_DISABLE_SANDBOX", "MONTAGE_DISTRIBUTION_SIGNING"):
            env.pop(key, None)
        env.update(PATH=str(self.bin) + os.pathsep + env.get("PATH", ""), SIGNING_TEST_LOG=str(self.log))
        env.update(overrides)
        return subprocess.run(["zsh", str(self.root / "scripts/build_macos_app.sh")],
                              env=env, capture_output=True, text=True, timeout=20)

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def old_bundle(self) -> Path:
        self.app.mkdir(parents=True, exist_ok=True)
        marker = self.app / "old-output.txt"
        marker.write_text("preserve the existing bundle")
        return marker

    def test_unset_identity_keeps_adhoc_and_verifies_before_publication(self) -> None:
        result = self.run_build()
        self.assertEqual(result.returncode, 0, result.stderr)
        signing = [call for call in self.calls() if call[0] == "codesign"]
        self.assertEqual(len(signing), 3)
        self.assertEqual(signing[0][1:-1], ["--force", "--deep", "--sign", "-"])
        self.assertEqual(signing[1][1:-1], ["--verify", "--deep", "--strict"])
        self.assertNotEqual(signing[1][-1], str(self.app))
        self.assertEqual(signing[2][-1], str(self.app))
        self.assertTrue((self.app / "Contents/MacOS/MontageAgent").is_file())
        bundled = self.app / "Contents/Resources/licenses"
        self.assertEqual((bundled / "APP_LICENSE_FILES.txt").read_bytes(),
                         (self.root / "packaging/app-license-files.txt").read_bytes())
        for relative in (line for line in (self.root / "packaging/app-license-files.txt").read_text().splitlines()
                         if line and not line.startswith("#")):
            self.assertEqual((bundled / relative).read_bytes(), (self.root / relative).read_bytes())
        self.assertIn("Ad-hoc test build", result.stderr)

    def test_explicit_identity_is_one_literal_argument(self) -> None:
        marker = self.root / "must-not-exist"
        identity = f"Signing Identity; touch '{marker}'"
        result = self.run_build(MONTAGE_CODESIGN_IDENTITY=identity,
                                MONTAGE_APP_BUNDLE_NAME="Independent Signed Candidate.app")
        self.assertEqual(result.returncode, 0, result.stderr)
        sign = next(call for call in self.calls() if "--sign" in call)
        self.assertEqual(sign[sign.index("--sign") + 1], identity)
        self.assertFalse(marker.exists())
        self.assertFalse(self.app.exists())
        self.assertTrue((self.root / "dist/Independent Signed Candidate.app").is_dir())

    def test_empty_identity_stops_before_build(self) -> None:
        result = self.run_build(MONTAGE_CODESIGN_IDENTITY="")
        self.assertEqual(result.returncode, 2)
        self.assertIn("must be a signing identity", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_signing_failure_never_falls_back_or_replaces_old_bundle(self) -> None:
        old = self.old_bundle()
        result = self.run_build(MONTAGE_CODESIGN_IDENTITY="Selected Certificate", SIGNING_TEST_FAIL_SIGN="1")
        self.assertEqual(result.returncode, 31)
        self.assertEqual(old.read_text(), "preserve the existing bundle")
        self.assertEqual(len([call for call in self.calls() if "--sign" in call]), 1)
        self.assertFalse(list(self.app.parent.glob("Montage Agent.app.previous.*")))

    def test_missing_or_redirected_license_evidence_never_replaces_old_bundle(self) -> None:
        for mode in ("missing", "redirected"):
            with self.subTest(mode=mode):
                old = self.old_bundle()
                source = self.root / "packaging/licenses/External-AGPL.txt"
                source.unlink()
                if mode == "redirected":
                    outside = self.root / "outside-license"
                    outside.write_text("outside")
                    source.symlink_to(outside)
                result = self.run_build(MONTAGE_CODESIGN_IDENTITY="Selected Certificate")
                self.assertEqual(result.returncode, 2)
                self.assertIn("missing or redirected App license file", result.stderr)
                self.assertEqual(old.read_text(), "preserve the existing bundle")
                self.assertFalse(any("--sign" in call for call in self.calls()))
                source.unlink(missing_ok=True)
                source.write_text("license fixture for packaging/licenses/External-AGPL.txt\n")
                self.log.unlink(missing_ok=True)

    def test_invalid_staged_signature_never_replaces_old_bundle(self) -> None:
        old = self.old_bundle()
        result = self.run_build(MONTAGE_CODESIGN_IDENTITY="Selected Certificate", SIGNING_TEST_FAIL_VERIFY="1")
        self.assertEqual(result.returncode, 32)
        self.assertEqual(old.read_text(), "preserve the existing bundle")
        signing = [call for call in self.calls() if call[0] == "codesign"]
        self.assertEqual(len(signing), 2)
        self.assertNotEqual(signing[-1][-1], str(self.app))

    def test_distribution_signing_requires_developer_id_before_build(self) -> None:
        for identity in ("-", "Apple Development: Fixture", "Developer ID Installer: Fixture",
                         "Developer ID Application: ", "Developer ID Application:    "):
            with self.subTest(identity=identity):
                result = self.run_build(MONTAGE_CODESIGN_IDENTITY=identity,
                                        MONTAGE_DISTRIBUTION_SIGNING="1")
                self.assertEqual(result.returncode, 2)
                self.assertIn("requires an explicit Developer ID Application", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_distribution_signing_forces_runtime_timestamp_and_readback(self) -> None:
        identity = "Developer ID Application: Fixture (TEAMID)"
        result = self.run_build(MONTAGE_CODESIGN_IDENTITY=identity,
                                MONTAGE_DISTRIBUTION_SIGNING="1",
                                MONTAGE_APP_BUNDLE_NAME="Distribution Candidate.app")
        self.assertEqual(result.returncode, 0, result.stderr)
        signing = [call for call in self.calls() if call[0] == "codesign"]
        self.assertEqual(len(signing), 4)
        self.assertEqual(signing[0][1:-1], ["--force", "--deep", "--options", "runtime",
                                            "--timestamp", "--sign", identity])
        self.assertEqual(signing[1][1:-1], ["--verify", "--deep", "--strict"])
        self.assertEqual(signing[2][1:3], ["-d", "--verbose=4"])
        self.assertEqual(signing[3][-1], str(self.root / "dist/Distribution Candidate.app"))

    def test_distribution_readback_failures_preserve_old_bundle(self) -> None:
        cases = (
            ("authority", "readback is not Developer ID Application"),
            ("runtime", "readback is missing Hardened Runtime"),
            ("timestamp", "readback is missing a secure timestamp"),
        )
        for detail_mode, expected_error in cases:
            with self.subTest(detail_mode=detail_mode):
                old = self.old_bundle()
                result = self.run_build(
                    MONTAGE_CODESIGN_IDENTITY="Developer ID Application: Fixture (TEAMID)",
                    MONTAGE_DISTRIBUTION_SIGNING="1",
                    SIGNING_TEST_DETAIL_MODE=detail_mode)
                self.assertEqual(result.returncode, 2)
                self.assertIn(expected_error, result.stderr)
                self.assertEqual(old.read_text(), "preserve the existing bundle")
                self.assertFalse(list(self.app.parent.glob("Montage Agent.app.previous.*")))
                self.log.unlink(missing_ok=True)

    def test_invalid_distribution_mode_stops_before_build(self) -> None:
        result = self.run_build(MONTAGE_DISTRIBUTION_SIGNING="yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("must be 0 or 1", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_bundle_name_cannot_escape_distribution_directory(self) -> None:
        result = self.run_build(MONTAGE_APP_BUNDLE_NAME="../Other.app")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
