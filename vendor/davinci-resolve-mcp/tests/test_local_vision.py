from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from src.utils import local_vision
from src import server


def _observation() -> dict:
    return {
        "summary": "A snow-covered road is visible at night.",
        "time_of_day": "night",
        "setting": "outdoor",
        "facts": ["snow-covered road", "night"],
        "people_count": 0,
        "visible_subjects": ["snow-covered road"],
        "actions": ["no confirmed movement in the still"],
        "scene": "outdoor road",
        "composition": "road centered in frame",
        "camera_view": "eye-level wide view",
        "lighting": "low light with vehicle lamps",
        "quality_issues": ["dark shadows"],
        "visible_text": [],
        "uncertainties": ["exact location unknown"],
    }


class LocalVisionTests(unittest.TestCase):
    def _image(self, directory: str, name: str = "frame.jpg") -> str:
        path = os.path.join(directory, name)
        with open(path, "wb") as handle:
            handle.write(b"\xff\xd8fixture-image\xff\xd9")
        return path

    def test_status_refuses_non_loopback_endpoint(self) -> None:
        result = local_vision.status(base_url="https://vision.example.com")
        self.assertFalse(result["success"])
        self.assertFalse(result["local_only"])
        self.assertIn("non-loopback", result["error"])

    def test_status_rejects_loopback_url_with_embedded_path(self) -> None:
        result = local_vision.status(base_url="http://127.0.0.1:11434/proxy")
        self.assertFalse(result["success"])
        self.assertIn("must not contain a path", result["error"])

    @mock.patch("src.utils.local_vision._json_request")
    def test_status_detects_requested_model(self, request: mock.Mock) -> None:
        request.return_value = {"models": [{"name": "qwen3-vl:8b-instruct"}]}
        result = local_vision.status()
        self.assertTrue(result["success"])
        self.assertTrue(result["model_present"])
        self.assertTrue(result["local_only"])

    @mock.patch("src.utils.local_vision._json_request")
    def test_unload_model_uses_local_keep_alive_zero_request(self, request: mock.Mock) -> None:
        request.return_value = {"model": "qwen3-vl:8b-instruct", "done": True}
        result = local_vision.unload_model(model="qwen3-vl:8b-instruct")
        self.assertTrue(result["success"], result)
        self.assertTrue(result["local_only"])
        self.assertEqual(request.call_args.args[0], "http://127.0.0.1:11434/api/generate")
        self.assertEqual(
            request.call_args.kwargs["payload"],
            {"model": "qwen3-vl:8b-instruct", "keep_alive": 0},
        )

    def test_unload_model_refuses_non_loopback_endpoint(self) -> None:
        result = local_vision.unload_model(base_url="https://vision.example.com")
        self.assertFalse(result["success"])
        self.assertFalse(result["local_only"])
        self.assertIn("non-loopback", result["error"])

    @mock.patch("src.utils.local_vision._json_request")
    def test_inspect_image_returns_grounded_json_and_digest(self, request: mock.Mock) -> None:
        request.return_value = {
            "model": "qwen3-vl:8b-instruct",
            "message": {"content": json.dumps(_observation())},
            "total_duration": 1_200_000_000,
            "load_duration": 200_000_000,
            "prompt_eval_count": 123,
            "eval_count": 45,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = self._image(tmp)
            result = local_vision.inspect_image(path, frame_index=1, time_seconds=2.5)
        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["frame_index"], 1)
        self.assertEqual(len(result["image_sha256"]), 64)
        self.assertEqual(result["observation"]["scene"], "outdoor road")
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["model"], "qwen3-vl:8b-instruct")
        self.assertEqual(len(payload["messages"][1]["images"]), 1)
        self.assertFalse(payload["think"])
        self.assertIn("summary under 35 words", payload["messages"][0]["content"])

    def test_inspect_image_requires_absolute_supported_file(self) -> None:
        result = local_vision.inspect_image("relative.jpg")
        self.assertFalse(result["success"])
        self.assertIn("absolute", result["error"])

    @mock.patch("src.utils.local_vision._json_request")
    def test_inspect_image_rejects_malformed_visible_text_schema(self, request: mock.Mock) -> None:
        malformed = _observation()
        malformed["visible_text"] = [{"text": "SIGN", "confidence": "certain"}]
        request.return_value = {"message": {"content": json.dumps(malformed)}}
        with tempfile.TemporaryDirectory() as tmp:
            result = local_vision.inspect_image(self._image(tmp))
        self.assertFalse(result["success"])
        self.assertIn("visible_text", result["error"])

    def test_inspect_image_rejects_fractional_index_and_nonfinite_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._image(tmp)
            fractional = local_vision.inspect_image(path, frame_index=1.5)
            nonfinite = local_vision.inspect_image(path, time_seconds=float("nan"))
        self.assertFalse(fractional["success"])
        self.assertIn("positive 1-based integer", fractional["error"])
        self.assertFalse(nonfinite["success"])
        self.assertIn("numeric", nonfinite["error"])

    @mock.patch("src.utils.local_vision.inspect_image")
    def test_batch_preserves_frame_indices_and_reports_partial_failure(self, inspect: mock.Mock) -> None:
        inspect.side_effect = lambda path, **kwargs: (
            {"success": False, "local_only": True, "frame_index": 2, "image_path": path, "error": "bad"}
            if kwargs["frame_index"] == 2
            else {"success": True, "local_only": True, "frame_index": 1, "image_bytes": 10, "metrics": {}}
        )
        result = local_vision.inspect_frames(["/tmp/a.jpg", "/tmp/b.jpg"], timestamps=[0.0, 1.0])
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["reviewed_frame_indices"], [1])
        self.assertEqual(result["failures"][0]["frame_index"], 2)

    def test_batch_has_strict_frame_limit(self) -> None:
        result = local_vision.inspect_frames([f"/tmp/{index}.jpg" for index in range(16)])
        self.assertFalse(result["success"])
        self.assertIn("At most 15", result["error"])

    @mock.patch("src.utils.local_vision.inspect_image")
    def test_batch_preserves_explicit_source_frame_indices(self, inspect: mock.Mock) -> None:
        inspect.side_effect = lambda path, **kwargs: {
            "success": True,
            "local_only": True,
            "frame_index": kwargs["frame_index"],
            "image_bytes": 10,
            "metrics": {},
        }

        result = local_vision.inspect_frames(
            ["/tmp/a.jpg", "/tmp/b.jpg"],
            timestamps=[0.5, 4.5],
            frame_indices=[1, 5],
        )

        self.assertTrue(result["success"], msg=result)
        self.assertEqual(result["reviewed_frame_indices"], [1, 5])
        self.assertEqual(
            sorted(call.kwargs["frame_index"] for call in inspect.call_args_list),
            [1, 5],
        )
        self.assertEqual(result["metrics"]["parallelism"], 1)

    def test_batch_rejects_duplicate_frame_indices(self) -> None:
        result = local_vision.inspect_frames(
            ["/tmp/a.jpg", "/tmp/b.jpg"],
            frame_indices=[3, 3],
        )
        self.assertFalse(result["success"])
        self.assertIn("unique", result["error"])

    def test_batch_rejects_fractional_frame_indices(self) -> None:
        result = local_vision.inspect_frames(
            ["/tmp/a.jpg", "/tmp/b.jpg"],
            frame_indices=[1, 2.5],
        )
        self.assertFalse(result["success"])
        self.assertIn("integers", result["error"])

    def test_batch_rejects_parallelism_above_local_limit(self) -> None:
        result = local_vision.inspect_frames(["/tmp/a.jpg"], parallelism=3)
        self.assertFalse(result["success"])
        self.assertIn("between 1 and 2", result["error"])

    @mock.patch("src.utils.local_vision.status")
    def test_media_analysis_status_action_does_not_require_resolve(self, status: mock.Mock) -> None:
        status.return_value = {
            "success": True,
            "serving": True,
            "local_only": True,
            "model": "qwen3-vl:8b-instruct",
        }
        result = asyncio.run(server.media_analysis("local_vision_status", {}))
        self.assertTrue(result["success"])
        self.assertTrue(result["local_only"])

    @mock.patch("src.utils.local_vision.inspect_frames")
    def test_media_analysis_batch_action_forwards_timestamps(self, inspect: mock.Mock) -> None:
        inspect.return_value = {"success": True, "reviewed_frame_indices": [5]}
        result = asyncio.run(server.media_analysis(
            "inspect_local_frames",
            {
                "frame_paths": ["/tmp/frame.jpg"],
                "timestamps": [4.5],
                "frame_indices": [5],
            },
        ))
        self.assertTrue(result["success"])
        self.assertEqual(inspect.call_args.kwargs["timestamps"], [4.5])
        self.assertEqual(inspect.call_args.kwargs["frame_indices"], [5])

    @mock.patch("src.server.persist_local_vision_receipt")
    @mock.patch("src.utils.local_vision.inspect_frames")
    def test_media_analysis_batch_action_persists_token_bound_receipt(
        self,
        inspect: mock.Mock,
        persist: mock.Mock,
    ) -> None:
        inspect.return_value = {
            "success": True,
            "local_only": True,
            "reviewed_frame_indices": [1],
            "frames": [],
        }
        persist.return_value = {
            "success": True,
            "path": "/tmp/clips/clip/local_vision_receipt_aaaaaaaaaaaaaaaa.json",
        }

        result = asyncio.run(server.media_analysis(
            "inspect_local_frames",
            {
                "frame_paths": ["/tmp/frame.jpg"],
                "timestamps": [0.5],
                "frame_indices": [1],
                "vision_token": "aaaaaaaaaaaaaaaa",
                "receipt_path": "/tmp/clips/clip/local_vision_receipt_aaaaaaaaaaaaaaaa.json",
            },
        ))

        self.assertTrue(result["success"], result)
        self.assertIn("receipt", result)
        self.assertEqual(persist.call_args.kwargs["vision_token"], "aaaaaaaaaaaaaaaa")
        self.assertEqual(persist.call_args.kwargs["timestamps"], [0.5])


if __name__ == "__main__":
    unittest.main()
