from __future__ import annotations

import tempfile
import hashlib
import json
from pathlib import Path
import unittest
import zipfile

from scripts.export_public_source import ARCHIVE_ROOT, export, iter_export_files


ROOT = Path(__file__).resolve().parents[1]


class PublicSourceExportTests(unittest.TestCase):
    def test_allowlist_excludes_private_runtime_artifacts(self) -> None:
        relative_paths = {relative for relative, _, _ in iter_export_files(ROOT)}
        self.assertIn(".env.example", relative_paths)
        self.assertIn("requirements-test.txt", relative_paths)
        self.assertIn("scripts/export_public_source.py", relative_paths)
        self.assertIn("contracts/retrieval_contract.schema.json", relative_paths)
        for prefix in (".git/", ".venv/", "dist/", "models/", "results/", "worktrees/"):
            self.assertFalse(any(path.startswith(prefix) for path in relative_paths))
        self.assertFalse(any("__pycache__" in path.split("/") for path in relative_paths))
        self.assertFalse(any(Path(path).suffix.casefold() in {".db", ".exe", ".mp4", ".sqlite", ".zip"} for path in relative_paths))

    def test_public_environment_example_has_only_empty_assignments(self) -> None:
        payload = (ROOT / ".env.example").read_text(encoding="utf-8")
        assignments = [
            line
            for line in payload.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        self.assertTrue(assignments)
        for line in assignments:
            with self.subTest(line=line):
                self.assertRegex(line, r"^[A-Z][A-Z0-9_]*=$")

    def test_export_has_one_root_and_no_unsafe_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "source.zip"
            receipt = export(ROOT, archive_path)
            self.assertGreater(receipt["file_count"], 0)
            with zipfile.ZipFile(archive_path) as archive:
                names = archive.namelist()
            self.assertTrue(names)
            self.assertTrue(all(name.startswith(ARCHIVE_ROOT + "/") for name in names))
            self.assertIn(f"{ARCHIVE_ROOT}/.env.example", names)
            self.assertIn(f"{ARCHIVE_ROOT}/requirements-test.txt", names)
            self.assertFalse(any(".." in Path(name).parts for name in names))

    def test_export_inventories_match_every_staged_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "source.zip"
            export(ROOT, archive_path)
            with zipfile.ZipFile(archive_path) as archive:
                prefix = ARCHIVE_ROOT + "/"
                payloads = {
                    name.removeprefix(prefix): archive.read(name)
                    for name in archive.namelist()
                    if not name.endswith("/")
                }
            manifest = json.loads(payloads["SOURCE_MANIFEST.json"])
            expected_paths = set(payloads) - {"SOURCE_MANIFEST.json", "SHA256SUMS.txt"}
            self.assertEqual({item["path"] for item in manifest["files"]}, expected_paths)
            for item in manifest["files"]:
                with self.subTest(path=item["path"]):
                    payload = payloads[item["path"]]
                    self.assertEqual(item["bytes"], len(payload))
                    self.assertEqual(item["sha256"], hashlib.sha256(payload).hexdigest())
            checksum_lines = payloads["SHA256SUMS.txt"].decode("utf-8").splitlines()[1:]
            checksums = {
                path: digest
                for digest, path in (line.split("  ", 1) for line in checksum_lines)
            }
            self.assertEqual(set(checksums), expected_paths)
            for path, digest in checksums.items():
                self.assertEqual(digest, hashlib.sha256(payloads[path]).hexdigest())

    def test_shared_retrieval_authority_manifest_matches_bytes(self) -> None:
        manifest = json.loads((ROOT / "SHARED_RETRIEVAL_AUTHORITY_MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["format"], "native-video-shared-retrieval-authority-manifest-1")
        self.assertEqual(len(manifest["files"]), 6)
        for item in manifest["files"]:
            with self.subTest(path=item["path"]):
                payload = (ROOT / item["path"]).read_bytes()
                self.assertEqual(hashlib.sha256(payload).hexdigest(), item["sha256"])


if __name__ == "__main__":
    unittest.main()
