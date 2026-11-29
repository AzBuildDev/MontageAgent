import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "commit_verified_visual_batch.py"
SPEC = importlib.util.spec_from_file_location("commit_verified_visual_batch", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class CommitVerifiedVisualBatchTests(unittest.TestCase):
    def _paths(self, tmp: str):
        root = Path(tmp) / "analysis"
        (root / "clips").mkdir(parents=True)
        return root, Path(tmp) / "batch.json", Path(tmp) / "result.json"

    def _write_batch(self, path: Path, root: Path, clips=None) -> None:
        path.write_text(
            json.dumps({
                "analysis_root": str(root),
                "clips": clips if clips is not None else [{
                    "clip_id": "clip-a",
                    "vision_token": "a" * 16,
                    "visual": {"clip_summary": "Grounded summary."},
                }],
            }),
            encoding="utf-8",
        )

    def test_rejects_empty_batch_before_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, batch, output = self._paths(tmp)
            self._write_batch(batch, root, clips=[])
            with mock.patch.object(MODULE, "commit_visual_analysis") as commit:
                with self.assertRaisesRegex(ValueError, "non-empty clips"):
                    MODULE.run(batch, output)
            commit.assert_not_called()
            self.assertFalse(output.exists())

    def test_rejects_bad_entry_before_any_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, batch, output = self._paths(tmp)
            self._write_batch(batch, root, clips=[{
                "clip_id": "clip-a",
                "vision_token": "a" * 16,
                "visual": {"clip_summary": "A"},
            }, "bad-entry"])
            with mock.patch.object(MODULE, "commit_visual_analysis") as commit:
                with self.assertRaisesRegex(ValueError, "clips\\[1\\]"):
                    MODULE.run(batch, output)
            commit.assert_not_called()

    def test_rejects_relative_or_missing_analysis_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, batch, output = self._paths(tmp)
            self._write_batch(batch, root)
            payload = json.loads(batch.read_text(encoding="utf-8"))
            payload["analysis_root"] = "relative/analysis"
            batch.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "absolute path"):
                MODULE.run(batch, output)

            payload["analysis_root"] = str(Path(tmp) / "missing")
            batch.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not exist"):
                MODULE.run(batch, output)

    def test_rejects_output_that_overwrites_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, batch, _ = self._paths(tmp)
            self._write_batch(batch, root)
            with self.assertRaisesRegex(ValueError, "must not overwrite"):
                MODULE.run(batch, batch)

    def test_writes_one_result_for_every_validated_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, batch, output = self._paths(tmp)
            self._write_batch(batch, root, clips=[
                {"clip_id": "clip-a", "vision_token": "a" * 16, "visual": {"clip_summary": "A"}},
                {"clip_id": "clip-b", "vision_token": "b" * 16, "visual": {"clip_summary": "B"}},
            ])
            with mock.patch.object(
                MODULE,
                "commit_visual_analysis",
                side_effect=[{"success": True, "status": "verified"}, RuntimeError("boom")],
            ):
                result = MODULE.run(batch, output)
            self.assertFalse(result["success"])
            self.assertEqual(result["clip_count"], 2)
            self.assertEqual(result["successful_clip_count"], 1)
            self.assertEqual(result["failed_clip_count"], 1)
            self.assertIn("RuntimeError: boom", result["clips"][1]["error"])
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), result)


if __name__ == "__main__":
    unittest.main()
