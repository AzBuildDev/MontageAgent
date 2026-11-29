from __future__ import annotations

import importlib.util
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "local_machine_review.py"
SPEC = importlib.util.spec_from_file_location("local_machine_review", SCRIPT_PATH)
assert SPEC and SPEC.loader
review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review)


def observation(*, index: int = 1, setting: str = "outdoor", people: int = 0, text: str | None = None) -> dict:
    return {
        "summary": "Night train at a snowy railway station.",
        "time_of_day": "night",
        "setting": setting,
        "facts": ["train", "railway station", "snow"],
        "people_count": people,
        "visible_subjects": ["train", "snow"],
        "actions": [],
        "scene": "railway station",
        "composition": "wide view",
        "camera_view": "eye-level",
        "lighting": "night artificial light",
        "quality_issues": [],
        "visible_text": [] if text is None else [{"text": text, "location": "train", "confidence": "high"}],
        "uncertainties": [],
    }


def frames(count: int = 4) -> list[dict]:
    root = Path(tempfile.gettempdir()) / "semantic-frame-contract-tests"
    root.mkdir(parents=True, exist_ok=True)
    rows = []
    for index in range(1, count + 1):
        review_path = root / f"frame-{index}.jpg"
        original_path = root / f"original-frame-{index}.jpg"
        review_path.write_bytes(f"review-{index}".encode("utf-8"))
        original_path.write_bytes(f"original-{index}".encode("utf-8"))
        digest = hashlib.sha256(review_path.read_bytes()).hexdigest()
        rows.append(
            {
                "index": index,
                "time_seconds": float(index),
                "review_path": str(review_path),
                "review_sha256": digest,
                "original_path": str(original_path),
                "vision": {
                    "success": True,
                    "frame_index": index,
                    "time_seconds": float(index),
                    "image_path": str(review_path),
                    "image_sha256": digest,
                    "observation": observation(index=index),
                },
            }
        )
    return rows


class FakeVision:
    SYSTEM_PROMPT = "review prompt"
    FRAME_OBSERVATION_SCHEMA = {"type": "object"}
    MAX_BATCH_FRAMES = 15

    @staticmethod
    def status(model: str | None = None) -> dict:
        return {
            "success": True,
            "local_only": True,
            "resolved_model": model or "gemma4:12b",
            "model_digest": "review-digest",
            "model_details": {"family": "gemma4", "families": ["gemma4"]},
        }

    @staticmethod
    def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
        return {
            "success": True,
            "frames": [
                {
                    "success": True,
                    "frame_index": index,
                    "time_seconds": timestamp,
                    "image_path": path,
                    "image_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                    "observation": observation(index=index),
                    "metrics": {"wall_time_ms": 1},
                }
                for path, timestamp, index in zip(paths, timestamps, frame_indices)
            ],
            "failures": [],
        }


GENERATOR_RUNTIME = {
    "model_tag": "qwen3-vl:8b-instruct",
    "model_digest": "generator-digest",
    "model_family": "qwen3vl",
}


class LocalMachineReviewTests(unittest.TestCase):
    def test_frame_policies_are_stable(self) -> None:
        rows = frames(5)
        self.assertEqual([row["index"] for row in review.select_review_frames(rows, "all")], [1, 2, 3, 4, 5])
        self.assertEqual([row["index"] for row in review.select_review_frames(rows, "keyframes")], [1, 3, 5])
        rows[2]["vision"]["observation"]["uncertainties"] = ["subject unclear"]
        self.assertEqual([row["index"] for row in review.select_review_frames(rows, "suspicious")], [3])

    def test_matching_observations_pass(self) -> None:
        result = review.compare_observations(observation(), observation(), 1)
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["conflicts"], [])

    def test_people_and_setting_disagreements_are_hard(self) -> None:
        generated = observation(setting="indoor", people=1)
        reviewed = observation(setting="outdoor", people=0)
        result = review.compare_observations(generated, reviewed, 7)
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual({row["field"] for row in result["conflicts"]}, {"setting", "people_presence"})
        self.assertTrue(all(row["frame_index"] == 7 for row in result["conflicts"]))

    def test_ocr_disagreement_needs_review(self) -> None:
        result = review.compare_observations(observation(text="特急"), observation(text="普通"), 1)
        self.assertEqual(result["verdict"], "needs_review")
        self.assertEqual(result["conflicts"][0]["field"], "visible_text")

    def test_same_model_family_is_rejected(self) -> None:
        error = review.independent_model_error(
            GENERATOR_RUNTIME,
            {"model_tag": "other", "model_digest": "other-digest", "model_family": "qwen3vl"},
        )
        self.assertIn("family", error or "")

    def test_full_clean_review_can_be_machine_reviewed(self) -> None:
        result = review.review_frames(
            FakeVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
            frame_policy="all",
        )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "machine_reviewed")
        self.assertEqual(result["coverage_rate"], 1.0)

    def test_partial_review_never_becomes_machine_reviewed(self) -> None:
        result = review.review_frames(
            FakeVision,
            frames(5),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
            frame_policy="keyframes",
        )
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["coverage_rate"], 0.6)

    def test_reviewer_wrong_frame_hash_fails_closed(self) -> None:
        class WrongHashVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"][0]["image_sha256"] = "0" * 64
                return payload

        result = review.review_frames(
            WrongHashVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["same_frame_identity_verified"])
        self.assertIn("SHA-256", result["error"])

    def test_reviewer_reordered_frames_fail_closed(self) -> None:
        class ReorderedVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"].reverse()
                return payload

        result = review.review_frames(
            ReorderedVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertIn("order differs", result["error"])

    def test_reviewer_missing_frame_fails_closed(self) -> None:
        class MissingFrameVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"] = payload["frames"][:-1]
                return payload

        result = review.review_frames(
            MissingFrameVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["same_frame_identity_verified"])
        self.assertIn("identity verification", result["error"])

    def test_reviewer_extra_frame_fails_closed(self) -> None:
        class ExtraFrameVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                extra = dict(payload["frames"][-1])
                extra["frame_index"] = 999
                payload["frames"].append(extra)
                return payload

        result = review.review_frames(
            ExtraFrameVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["same_frame_identity_verified"])
        self.assertIn("identity verification", result["error"])

    def test_review_frame_tampered_after_generator_fails_closed(self) -> None:
        class TamperingVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                Path(paths[0]).write_bytes(b"tampered before reviewer")
                return FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)

        result = review.review_frames(
            TamperingVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["same_frame_identity_verified"])
        self.assertIn("SHA-256", result["error"])

    def test_reviewer_same_timestamp_different_path_fails_closed(self) -> None:
        class WrongPathVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"][0]["image_path"] = str(Path(paths[0]).with_name("different-frame.jpg"))
                return payload

        result = review.review_frames(
            WrongPathVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["same_frame_identity_verified"])
        self.assertIn("path differs", result["error"])

    def test_reviewer_same_path_wrong_frame_index_fails_closed(self) -> None:
        class WrongIndexVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"][0]["frame_index"] = 999
                return payload

        result = review.review_frames(
            WrongIndexVision,
            frames(4),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(result["same_frame_identity_verified"])
        self.assertIn("order differs", result["error"])

    def test_large_frame_set_is_batched_without_changing_identity(self) -> None:
        result = review.review_frames(
            FakeVision,
            frames(32),
            generator_runtime=GENERATOR_RUNTIME,
            review_model="gemma4:12b",
        )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "machine_reviewed")
        self.assertEqual(result["review_receipt"]["batch_count"], 3)
        self.assertEqual(result["reviewed_frame_count"], 32)
        self.assertTrue(result["same_frame_identity_verified"])

    def test_hard_conflict_is_persisted_with_explanation(self) -> None:
        class ConflictingVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"][0]["observation"] = observation(setting="indoor", people=1)
                return payload

        with mock.patch.object(review, "explain_conflicts", return_value={"success": True, "explanation": {"conflict_explanations": [], "uncertainties": []}}):
            result = review.review_frames(
                ConflictingVision,
                frames(1),
                generator_runtime=GENERATOR_RUNTIME,
                review_model="gemma4:12b",
                frame_policy="all",
            )
        self.assertEqual(result["status"], "rejected_machine_conflict")
        self.assertGreaterEqual(result["hard_conflict_count"], 1)
        self.assertIn("explanation", result["frame_results"][0])

    def test_explanation_failure_keeps_deterministic_hard_conflict(self) -> None:
        class ConflictingVision(FakeVision):
            @staticmethod
            def inspect_frames(paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"][0]["observation"] = observation(setting="indoor", people=1)
                return payload

        with mock.patch.object(review, "explain_conflicts", return_value={"success": False, "error": "timeout"}):
            result = review.review_frames(
                ConflictingVision,
                frames(1),
                generator_runtime=GENERATOR_RUNTIME,
                review_model="gemma4:12b",
                frame_policy="all",
            )
        self.assertTrue(result["success"], result)
        self.assertFalse(result["explanation_complete"])
        self.assertEqual(result["status"], "rejected_machine_conflict")
        self.assertGreaterEqual(result["hard_conflict_count"], 1)

    def test_mild_conflict_gets_only_one_original_frame_escalation(self) -> None:
        class EscalatingVision(FakeVision):
            calls: list[list[str]] = []

            @classmethod
            def inspect_frames(cls, paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                cls.calls.append(list(paths))
                text = "特急" if "original" in paths[0] else "普通"
                return {
                    "success": True,
                    "frames": [
                        {
                            "success": True,
                            "frame_index": frame_indices[0],
                            "time_seconds": timestamps[0],
                            "image_path": paths[0],
                            "image_sha256": hashlib.sha256(Path(paths[0]).read_bytes()).hexdigest(),
                            "observation": observation(text=text),
                            "metrics": {"wall_time_ms": 1},
                        }
                    ],
                    "failures": [],
                }

        rows = frames(1)
        rows[0]["vision"]["observation"] = observation(text="特急")
        with mock.patch.object(review, "explain_conflicts") as explain:
            result = review.review_frames(
                EscalatingVision,
                rows,
                generator_runtime=GENERATOR_RUNTIME,
                review_model="gemma4:12b",
                frame_policy="all",
                escalation_policy="original",
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "machine_reviewed")
        self.assertEqual(result["escalation_attempt_count"], 1)
        self.assertEqual(result["escalated_frame_count"], 1)
        self.assertEqual(len(EscalatingVision.calls), 2)
        explain.assert_not_called()

    def test_failed_original_frame_escalation_stays_needs_review(self) -> None:
        class FailingEscalationVision(FakeVision):
            calls = 0

            @classmethod
            def inspect_frames(cls, paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                cls.calls += 1
                if cls.calls == 1:
                    return {
                        "success": True,
                        "frames": [
                            {
                                "success": True,
                                "frame_index": frame_indices[0],
                                "time_seconds": timestamps[0],
                                "image_path": paths[0],
                                "image_sha256": hashlib.sha256(Path(paths[0]).read_bytes()).hexdigest(),
                                "observation": observation(text="普通"),
                                "metrics": {},
                            }
                        ],
                        "failures": [],
                    }
                return {"success": False, "frames": [], "failures": [{"error": "decode failed"}]}

        rows = frames(1)
        rows[0]["vision"]["observation"] = observation(text="特急")
        with mock.patch.object(review, "explain_conflicts", return_value={"success": True, "explanation": {}}):
            result = review.review_frames(
                FailingEscalationVision,
                rows,
                generator_runtime=GENERATOR_RUNTIME,
                review_model="gemma4:12b",
                escalation_policy="original",
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["escalation_attempt_count"], 1)
        self.assertEqual(result["escalation_failure_count"], 1)
        self.assertEqual(FailingEscalationVision.calls, 2)

    def test_hard_conflict_is_not_retried(self) -> None:
        class HardConflictVision(FakeVision):
            calls = 0

            @classmethod
            def inspect_frames(cls, paths: list[str], *, timestamps: list, frame_indices: list[int], **_: object) -> dict:
                cls.calls += 1
                payload = FakeVision.inspect_frames(paths, timestamps=timestamps, frame_indices=frame_indices)
                payload["frames"][0]["observation"] = observation(setting="indoor", people=1)
                return payload

        with mock.patch.object(review, "explain_conflicts", return_value={"success": True, "explanation": {}}):
            result = review.review_frames(
                HardConflictVision,
                frames(1),
                generator_runtime=GENERATOR_RUNTIME,
                review_model="gemma4:12b",
                escalation_policy="original",
            )
        self.assertEqual(result["status"], "rejected_machine_conflict")
        self.assertEqual(result["escalation_attempt_count"], 0)
        self.assertEqual(HardConflictVision.calls, 1)


if __name__ == "__main__":
    unittest.main()
