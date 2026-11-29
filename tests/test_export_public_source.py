from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.export_public_source import export, scan_tree


class ExportPublicSourceTests(unittest.TestCase):
    def test_export_copies_only_allowlisted_non_generated_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / "README.md").write_text("public\n", encoding="utf-8")
            (source / "scripts").mkdir()
            (source / "scripts/app.py").write_text("print('ok')\n", encoding="utf-8")
            (source / "scripts/update_a1_pdf.py").write_text("/Users/" + "az/personal-coursework", encoding="utf-8")
            (source / "scripts/__pycache__").mkdir()
            (source / "scripts/__pycache__/app.pyc").write_bytes(b"cache")
            (source / "private.txt").write_text("private\n", encoding="utf-8")
            allowlist = root / "allowlist.txt"
            allowlist.write_text("README.md\nscripts\n", encoding="utf-8")
            destination = root / "export"
            manifest_path = export(source, destination, allowlist)
            self.assertTrue((destination / "README.md").is_file())
            self.assertTrue((destination / "scripts/app.py").is_file())
            self.assertFalse((destination / "private.txt").exists())
            self.assertFalse((destination / "scripts/__pycache__").exists())
            self.assertFalse((destination / "scripts/update_a1_pdf.py").exists())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["contract_set"], "montage-cross-platform-contract-1")
            self.assertEqual(manifest["file_count"], 2)

    def test_scan_rejects_developer_paths_and_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)
            (destination / "bad.md").write_text("/Users/" + "az/private", encoding="utf-8")
            (destination / "clip.mp4").write_bytes(b"media")
            errors = scan_tree(destination)
            self.assertTrue(any("forbidden text" in item for item in errors))
            self.assertTrue(any("excluded payload" in item for item in errors))

    def test_scan_allows_only_the_documented_public_screenshot_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp)
            screenshot = destination / "vendor/davinci-resolve-mcp/docs/images/control-panel/overview.png"
            screenshot.parent.mkdir(parents=True)
            screenshot.write_bytes(b"public documentation screenshot")
            self.assertEqual(scan_tree(destination), [])

            unrelated = destination / "docs/private-frame.png"
            unrelated.parent.mkdir(parents=True)
            unrelated.write_bytes(b"frame")
            self.assertTrue(any("excluded payload" in item for item in scan_tree(destination)))


if __name__ == "__main__":
    unittest.main()
