from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "run_semantic_model_benchmark.py"
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

SPEC = importlib.util.spec_from_file_location("run_semantic_model_benchmark", SCRIPT_PATH)
assert SPEC and SPEC.loader
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


def valid_frame(index: int = 1) -> dict:
    return {
        "frame_index": index,
        "summary_zh": "白天有旅客站在积雪铁路站台上。",
        "time_of_day": "day",
        "setting": "outdoor",
        "facts": ["day", "railway_station", "snow", "people"],
        "people_count": 2,
        "quality_issues": ["low_contrast"],
        "visible_text": [{"text": "ふかがわ", "confidence": "high"}],
        "uncertainties": [],
    }


class FakeClient:
    def __init__(self) -> None:
        self.chat_calls = 0

    def model_info(self, model: str) -> dict:
        return {
            "requested_model": model,
            "resolved_model": model,
            "digest": "a" * 64,
            "size_bytes": 123,
            "modified_at": None,
            "details": {},
        }

    def version(self) -> dict:
        return {"version": "test"}

    def ps(self) -> dict:
        return {"models": []}

    def chat(self, **kwargs: object) -> dict:
        self.chat_calls += 1
        prompt = str(kwargs["prompt"])
        marker = "review frame "
        index = int(prompt.split(marker, 1)[1].split(".", 1)[0])
        response = {
            "model": kwargs["model"],
            "message": {"content": json.dumps(valid_frame(index), ensure_ascii=False)},
            "total_duration": 2_000_000,
            "load_duration": 1_000_000,
            "prompt_eval_count": 10,
            "eval_count": 20,
        }
        return {"response": response, "wall_time_ms": 3.0}


class RunSemanticModelBenchmarkTests(unittest.TestCase):
    def setUp(self) -> None:
        benchmark_root = PROJECT_ROOT / "benchmarks"
        benchmark_root_preexisted = benchmark_root.exists()
        benchmark_root.mkdir(exist_ok=True)
        if not benchmark_root_preexisted:
            self.addCleanup(benchmark_root.rmdir)
        self.temp = Path(tempfile.mkdtemp(prefix="run-benchmark-test-", dir=benchmark_root))
        self.addCleanup(shutil.rmtree, self.temp, True)

    def test_endpoint_and_cloud_guards(self) -> None:
        self.assertEqual(
            benchmark.require_local_endpoint("http://127.0.0.1:11434/"),
            "http://127.0.0.1:11434",
        )
        with self.assertRaises(ValueError):
            benchmark.require_local_endpoint("https://example.com")
        with self.assertRaises(ValueError):
            benchmark.reject_cloud_model("qwen3-vl:cloud")

    def test_strict_frame_and_joint_schema_validation(self) -> None:
        frame = valid_frame(2)
        self.assertIsNone(benchmark.validate_prediction(frame, "frame", [2]))
        frame["extra"] = True
        self.assertIn("fields differ", benchmark.validate_prediction(frame, "frame", [2]) or "")

        joint = {
            "clip_summary_zh": "列车驶入积雪站台。",
            "temporal_events": ["train_approaches_station"],
            "frames": [valid_frame(1), valid_frame(2)],
        }
        self.assertIsNone(benchmark.validate_prediction(joint, "joint", [1, 2]))
        joint["frames"].reverse()
        self.assertIn("frame_index", benchmark.validate_prediction(joint, "joint", [1, 2]) or "")

        empty_ocr = valid_frame(1)
        empty_ocr["visible_text"] = [{"text": "", "confidence": "high"}]
        self.assertIn("invalid values", benchmark.validate_prediction(empty_ocr, "frame", [1]) or "")

    def test_evaluation_scores_facts_ocr_people_and_retrieval(self) -> None:
        record = {
            "success": True,
            "mode": "frame",
            "clip_key": "clip-a",
            "frame_indices": [1],
            "prediction": valid_frame(1),
            "metrics": {"wall_time_ms": 10},
        }
        gold = {
            "clips": [
                {
                    "clip_key": "clip-a",
                    "forbidden_concepts": ["night"],
                    "temporal_events": [],
                    "ocr_targets": [{"text": "ふかがわ", "frame_indices": [1]}],
                    "frames": [
                        {
                            "index": 1,
                            "required": ["day", "railway_station", "snow", "people"],
                            "optional": [],
                            "people_min": 2,
                            "people_max": 3,
                            "quality": ["low_contrast"],
                        }
                    ],
                }
            ],
            "retrieval_queries": [{"query_zh": "积雪铁路站台上的旅客", "relevant_clip_keys": ["clip-a"]}],
        }
        result = benchmark.evaluate_records([record], gold)
        self.assertEqual(result["required_fact_recall"], 1.0)
        self.assertEqual(result["people_count_accuracy"], 1.0)
        self.assertEqual(result["quality_issue_recall"], 1.0)
        self.assertEqual(result["ocr_character_error_rate"], 0.0)
        self.assertEqual(result["hard_conflict_count"], 0)
        self.assertEqual(result["retrieval_mrr"], 1.0)

    def test_raw_json_rejects_markdown_fences(self) -> None:
        response = {"message": {"content": "```json\n{}\n```"}}
        prediction, error = benchmark.parse_prediction(response, "frame", [1])
        self.assertIsNone(prediction)
        self.assertIn("invalid raw JSON", error or "")

    def test_joint_repetition_gate_rejects_copied_frame_content(self) -> None:
        first = valid_frame(1)
        second = valid_frame(2)
        record = {
            "success": True,
            "mode": "joint",
            "clip_key": "clip-a",
            "frame_indices": [1, 2],
            "request_id": "joint-clip-a",
            "prediction": {
                "clip_summary_zh": "列车站台。",
                "temporal_events": [],
                "frames": [first, second],
            },
            "metrics": {"wall_time_ms": 10},
        }
        gold = {
            "clips": [
                {
                    "clip_key": "clip-a",
                    "forbidden_concepts": [],
                    "temporal_events": [],
                    "ocr_targets": [],
                    "frames": [
                        {"index": 1, "required": [], "optional": [], "people_min": 0, "people_max": 2, "quality": []},
                        {"index": 2, "required": [], "optional": [], "people_min": 0, "people_max": 2, "quality": []},
                    ],
                }
            ],
            "retrieval_queries": [],
        }
        result = benchmark.evaluate_records([record], gold)
        self.assertFalse(result["joint_repetition_gate_pass"])
        self.assertEqual(result["repeated_normalized_summary_rate"], 0.5)
        self.assertEqual(result["repeated_normalized_fact_set_rate"], 0.5)

    def test_incomplete_ollama_response_is_not_accepted(self) -> None:
        response = {"done": False, "message": {"content": json.dumps(valid_frame(1), ensure_ascii=False)}}
        prediction, error = benchmark.parse_prediction(response, "frame", [1])
        self.assertIsNone(prediction)
        self.assertIn("done=false", error or "")

    def test_holdout_is_locked_before_iteration_91(self) -> None:
        gold_dir = self.temp / "gold"
        benchmark.write_json(
            gold_dir / "holdout.json",
            {"split": "holdout", "do_not_use_before_iteration": 91},
        )
        with self.assertRaisesRegex(ValueError, "iteration 91"):
            benchmark.load_split_gold(gold_dir, "holdout", 90)

    def make_run_fixture(self) -> tuple[Path, Path]:
        review = self.temp / "review.jpg"
        review.write_bytes(b"review image")
        dataset = {
            "dataset_sha256": "dataset-hash",
            "videos": [
                {
                    "clip_key": "clip-a",
                    "split": "development",
                    "frames": [
                        {
                            "index": 1,
                            "time_seconds": 1.0,
                            "review_path": str(review),
                            "review_sha256": benchmark.sha256_file(review),
                        }
                    ],
                }
            ],
        }
        dataset_path = self.temp / "dataset.json"
        benchmark.write_json(dataset_path, dataset)
        gold = {
            "split": "development",
            "dataset_sha256": "dataset-hash",
            "clips": [
                {
                    "clip_key": "clip-a",
                    "forbidden_concepts": ["night"],
                    "temporal_events": [],
                    "ocr_targets": [{"text": "ふかがわ", "frame_indices": [1]}],
                    "frames": [
                        {
                            "index": 1,
                            "required": ["day", "railway_station", "snow", "people"],
                            "optional": [],
                            "people_min": 2,
                            "people_max": 3,
                            "quality": ["low_contrast"],
                        }
                    ],
                }
            ],
            "retrieval_queries": [],
        }
        gold_dir = self.temp / "gold"
        benchmark.write_json(gold_dir / "development.json", gold)
        return dataset_path, gold_dir

    def test_accuracy_run_resumes_without_repeating_successful_request(self) -> None:
        dataset_path, gold_dir = self.make_run_fixture()
        client = FakeClient()
        snapshot = {"captured_at": "test", "ollama_ps": {}, "ollama_processes": {}, "disk": {}}
        kwargs = {
            "client": client,
            "dataset_path": dataset_path,
            "gold_dir": gold_dir,
            "output_root": self.temp,
            "model": "vision:test",
            "mode": "frame",
            "split": "development",
            "iteration": 1,
            "kind": "accuracy",
            "run_id": "resume-test",
            "minimum_free_gib": 0.0,
        }
        with mock.patch.object(benchmark, "runtime_snapshot", return_value=snapshot):
            first = benchmark.run_accuracy_or_screen(**kwargs, resume=False)
            second = benchmark.run_accuracy_or_screen(**kwargs, resume=True)
        self.assertEqual(client.chat_calls, 1)
        self.assertEqual(first["evaluation"]["raw_json_schema_success_rate"], 1.0)
        self.assertEqual(second["evaluation"]["raw_json_schema_success_rate"], 1.0)
        raw = next((Path(first["run_dir"]) / "raw").glob("*.json"))
        self.assertNotIn("cmV2aWV3IGltYWdl", raw.read_text(encoding="utf-8"))

    def test_performance_summary_uses_three_cold_and_warm_samples(self) -> None:
        records = []
        for temperature, values in (("cold", [30, 20, 40]), ("warm", [10, 12, 11])):
            records.extend(
                {
                    "temperature": temperature,
                    "success": True,
                    "metrics": {"wall_time_ms": value, "load_duration_ms": value / 2},
                }
                for value in values
            )
        summary = benchmark.summarize_performance(records)
        self.assertEqual(summary["cold"]["request_count"], 3)
        self.assertEqual(summary["cold"]["wall_time_p50_ms"], 30)
        self.assertEqual(summary["warm"]["wall_time_p50_ms"], 11)

    def test_temporal_matching_normalizes_common_action_forms(self) -> None:
        self.assertTrue(benchmark.temporal_match(["train_approaching"], "train_approaches_station"))
        self.assertTrue(benchmark.temporal_match(["train_departing"], "train_leaves_frame"))
        self.assertFalse(benchmark.temporal_match(["train_stopping"], "train_passes_camera"))

    def test_negative_people_claim_is_not_positive_evidence(self) -> None:
        self.assertEqual(benchmark.positive_claims(["无人可见", "站台有积雪"]), ["站台有积雪"])
        self.assertEqual(benchmark.positive_claims(["站台上没有乘客", "没有游客", "no passengers"]), [])
        self.assertEqual(benchmark.positive_claims(["画面中无明显人物活动", "no obvious people"]), [])
        self.assertEqual(benchmark.positive_claims(["站台空无一人"]), [])
        self.assertEqual(benchmark.positive_claims(["站台上没有乘客，地面有积雪"]), ["地面有积雪"])
        self.assertFalse(benchmark.concept_present(["passenger_train"], "people", benchmark.CONCEPT_ALIASES))
        self.assertFalse(benchmark.concept_present(["passenger_luggage"], "people", benchmark.CONCEPT_ALIASES))
        self.assertTrue(benchmark.concept_present(["passenger_sitting"], "people", benchmark.CONCEPT_ALIASES))
        self.assertFalse(benchmark.concept_present(["car_number: B-102"], "car", benchmark.CONCEPT_ALIASES))
        self.assertFalse(benchmark.concept_present(["silver_train_car"], "car", benchmark.CONCEPT_ALIASES))


if __name__ == "__main__":
    unittest.main()
