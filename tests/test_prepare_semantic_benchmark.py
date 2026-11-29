from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "prepare_semantic_benchmark.py"

SPEC = importlib.util.spec_from_file_location("prepare_semantic_benchmark", SCRIPT_PATH)
assert SPEC and SPEC.loader
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


class PrepareSemanticBenchmarkTests(unittest.TestCase):
    def setUp(self) -> None:
        benchmark_root = PROJECT_ROOT / "benchmarks"
        benchmark_root_preexisted = benchmark_root.exists()
        benchmark_root.mkdir(exist_ok=True)
        if not benchmark_root_preexisted:
            self.addCleanup(benchmark_root.rmdir)
        self.temp = Path(tempfile.mkdtemp(prefix="prepare-benchmark-test-", dir=benchmark_root))
        self.addCleanup(shutil.rmtree, self.temp, True)

    def test_output_must_stay_in_isolated_benchmark_root(self) -> None:
        self.assertEqual(benchmark.validate_benchmark_output(self.temp), self.temp.resolve())
        with self.assertRaises(ValueError):
            benchmark.validate_benchmark_output(PROJECT_ROOT / "semantic_databases" / "bad")
        with self.assertRaises(ValueError):
            benchmark.validate_benchmark_output(Path("/tmp/outside-benchmark"))

    def test_sample_times_are_inset_and_repeat_zero_for_static_input(self) -> None:
        self.assertEqual(benchmark.sample_times(0.01, (0.1, 0.9)), [0.0, 0.0])
        times = benchmark.sample_times(10.0, (0.0, 0.5, 1.0))
        self.assertEqual(times, [0.2, 5.0, 9.8])

    def test_zero_second_frame_does_not_add_ffmpeg_seek(self) -> None:
        source = self.temp / "source.jpg"
        output = self.temp / "output.jpg"
        source.write_bytes(b"image")
        captured: list[str] = []

        def fake_run(argv: list[str], *, timeout: int = 300) -> tuple[int, str, str]:
            captured.extend(argv)
            output.write_bytes(b"result")
            return 0, "", ""

        with mock.patch.object(benchmark, "run_command", side_effect=fake_run):
            benchmark.extract_frame(source, output, time_seconds=0.0, max_edge=1920)
        self.assertNotIn("-ss", captured)

    def make_gold_fixture(self) -> tuple[Path, Path]:
        original = self.temp / "original.jpg"
        review = self.temp / "review.jpg"
        original.write_bytes(b"original")
        review.write_bytes(b"review")
        clip_key = "clip-01-test"
        dataset = {
            "schema_version": 1,
            "video_count": 1,
            "frame_count": 1,
            "videos": [
                {
                    "clip_key": clip_key,
                    "split": "development",
                    "frames": [
                        {
                            "index": 1,
                            "original_path": str(original),
                            "original_sha256": benchmark.sha256_file(original),
                            "review_path": str(review),
                            "review_sha256": benchmark.sha256_file(review),
                        }
                    ],
                }
            ],
        }
        dataset["dataset_sha256"] = benchmark.canonical_sha256(dataset)
        dataset_path = self.temp / "dataset.json"
        benchmark.write_json(dataset_path, dataset)
        gold_dir = self.temp / "gold"
        for split in benchmark.EXPECTED_SPLITS:
            clips = []
            if split == "development":
                clips = [
                    {
                        "clip_key": clip_key,
                        "reviewed_frame_indices": [1],
                        "frames": [
                            {
                                "index": 1,
                                "required": ["snow"],
                                "quality": [],
                                "summary_zh": "雪景",
                            }
                        ],
                    }
                ]
            gold = {
                "schema_version": 1,
                "dataset_sha256": dataset["dataset_sha256"],
                "split": split,
                "locked_before_model_runs": True,
                "clips": clips,
                "retrieval_queries": (
                    [{"query_zh": "雪景", "relevant_clip_keys": [clip_key]}]
                    if split == "development"
                    else []
                ),
            }
            if split == "holdout":
                gold["do_not_use_before_iteration"] = benchmark.MIN_HOLDOUT_ITERATION
            benchmark.write_json(gold_dir / f"{split}.json", gold)
        return dataset_path, gold_dir

    def test_gold_validation_locks_hashes_and_complete_coverage(self) -> None:
        dataset_path, gold_dir = self.make_gold_fixture()
        output = self.temp / "gold_manifest.json"
        result = benchmark.validate_gold(dataset_path, gold_dir, output)
        self.assertEqual(result["video_count"], 1)
        self.assertEqual(result["frame_count"], 1)
        self.assertEqual(result["verified_frame_file_count"], 2)
        self.assertEqual(result["holdout_locked_until_iteration"], 91)
        self.assertTrue(output.is_file())

    def test_gold_validation_rejects_incomplete_frame_coverage(self) -> None:
        dataset_path, gold_dir = self.make_gold_fixture()
        development_path = gold_dir / "development.json"
        development = json.loads(development_path.read_text(encoding="utf-8"))
        development["clips"][0]["frames"] = []
        benchmark.write_json(development_path, development)
        with self.assertRaisesRegex(ValueError, "coverage"):
            benchmark.validate_gold(dataset_path, gold_dir, self.temp / "gold_manifest.json")

    def test_gold_validation_rejects_early_holdout_access(self) -> None:
        dataset_path, gold_dir = self.make_gold_fixture()
        holdout_path = gold_dir / "holdout.json"
        holdout = json.loads(holdout_path.read_text(encoding="utf-8"))
        holdout["do_not_use_before_iteration"] = 90
        benchmark.write_json(holdout_path, holdout)
        with self.assertRaisesRegex(ValueError, "iteration 91"):
            benchmark.validate_gold(dataset_path, gold_dir, self.temp / "gold_manifest.json")


if __name__ == "__main__":
    unittest.main()
