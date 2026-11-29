from __future__ import annotations

from contextlib import nullcontext
import hashlib
import math
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

import scripts.native_video_retrieval_encoder as encoder_module
import scripts.native_video_retrieval_processor as processor_module
from scripts.native_video_retrieval_encoder import (
    LocalTransformersVisionTextEncoder,
    RetrievalEncoderError,
    SIGLIP2_EMBEDDING_DIM,
    SIGLIP2_MODEL_ID,
    SIGLIP2_MODEL_REVISION,
    VECTOR_DTYPE,
    VECTOR_LANGUAGE_PROFILE,
    VECTOR_POOLING,
    VECTOR_SIMILARITY,
    VisionTextEncoder,
    build_model_contract_receipt,
    cosine_similarity_float32,
    freeze_model_contract,
    l2_normalize_float32,
    model_contract_payload,
    normalize_query_embedding_float32,
    pool_frame_embeddings_float32,
)
from scripts.native_video_retrieval_processor import (
    BUNDLE_LOCK_FILENAME,
    SIGLIP2_PROCESSOR_PATHS,
    RetrievalBundleError,
    write_bundle_lock,
)


class _FakeTensorInput:
    def __init__(self) -> None:
        self.devices: list[object] = []

    def to(self, device):
        self.devices.append(device)
        return self


class _FakeFeatureTensor:
    def __init__(self, value) -> None:
        self.value = np.asarray(value)
        self.float_called = False
        self.cpu_called = False

    def detach(self):
        return self

    def float(self):
        self.float_called = True
        self.value = self.value.astype(np.float32)
        return self

    def cpu(self):
        self.cpu_called = True
        return self

    def numpy(self):
        return self.value


class _FakeTokenizer:
    model_max_length = 5

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(self, text, **kwargs):
        self.calls.append({"text": text, **kwargs})
        count = len(str(text).split()) + 2
        return {"input_ids": list(range(count))}


class _FakeImage:
    mode = "RGB"

    def __init__(self, array) -> None:
        self.array = np.asarray(array)

    def convert(self, mode):
        self.mode = mode
        return self


class _FakeImageModule:
    @staticmethod
    def fromarray(array):
        return _FakeImage(array)


class _FakeProcessor:
    def __init__(self) -> None:
        self.tokenizer = _FakeTokenizer()
        self.calls: list[dict[str, object]] = []
        self.image_arrays: list[np.ndarray] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if "images" in kwargs:
            self.image_arrays = [image.array.copy() for image in kwargs["images"]]
            return {"pixel_values": _FakeTensorInput()}
        return {"input_ids": _FakeTensorInput()}


class _FakeModel:
    def __init__(self) -> None:
        self.config = SimpleNamespace(
            projection_dim=2,
            text_config=SimpleNamespace(max_position_embeddings=5),
        )
        self.image_output = _FakeFeatureTensor([[3.0, 4.0], [0.0, 2.0]])
        self.text_output = SimpleNamespace(
            pooler_output=_FakeFeatureTensor([[0.0, 5.0]])
        )
        self.image_calls = 0
        self.text_calls = 0
        self.to_device = None
        self.eval_called = False

    def to(self, device):
        self.to_device = device
        return self

    def eval(self):
        self.eval_called = True
        return self

    def get_image_features(self, **_kwargs):
        self.image_calls += 1
        return self.image_output

    def get_text_features(self, **_kwargs):
        self.text_calls += 1
        return self.text_output


class _FakeTorch:
    float32 = "torch.float32"
    float16 = "torch.float16"
    bfloat16 = "torch.bfloat16"

    @staticmethod
    def device(value):
        if value == "invalid":
            raise ValueError("invalid device")
        return f"device:{value}"

    @staticmethod
    def inference_mode():
        return nullcontext()


class LocalEncoderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "bundle"
        self.root.mkdir()
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        (self.root / "model.safetensors").write_bytes(b"small synthetic weights")
        for index, path in enumerate(SIGLIP2_PROCESSOR_PATHS):
            (self.root / path).write_bytes(f"processor-{index}".encode())
        self.lock = write_bundle_lock(
            self.root,
            model_id="test/synthetic-siglip2-backend",
            model_revision="0123456789abcdef0123456789abcdef01234567",
            processor_paths=SIGLIP2_PROCESSOR_PATHS,
        )
        self.processor = _FakeProcessor()
        self.model = _FakeModel()
        self.dependencies = encoder_module._RuntimeDependencies(
            torch=_FakeTorch,
            auto_model=SimpleNamespace(from_pretrained=Mock(return_value=self.model)),
            auto_processor=SimpleNamespace(
                from_pretrained=Mock(return_value=self.processor)
            ),
            image=_FakeImageModule,
        )

    def _contract(self, dimension: int = 2) -> dict[str, object]:
        return {
            "model_id": "test/synthetic-siglip2-backend",
            "model_revision": "0123456789abcdef0123456789abcdef01234567",
            "processor_sha256": self.lock["processor_sha256"],
            "embedding_dim": dimension,
            "dtype": VECTOR_DTYPE,
            "pooling": VECTOR_POOLING,
            "l2_normalized": True,
            "language_profile": VECTOR_LANGUAGE_PROFILE,
            "similarity": VECTOR_SIMILARITY,
        }

    def _load(self, **kwargs) -> LocalTransformersVisionTextEncoder:
        with patch.object(
            encoder_module,
            "_load_runtime_dependencies",
            return_value=self.dependencies,
        ):
            encoder = LocalTransformersVisionTextEncoder._from_bundle_lock_for_test(
                self.root / BUNDLE_LOCK_FILENAME,
                expected_model_contract=self._contract(),
                expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
                expected_bundle_sha256=str(self.lock["bundle_sha256"]),
                **kwargs,
            )
        self.addCleanup(encoder.close)
        return encoder

    def test_model_contract_is_nine_key_hash_bound_and_receipted(self):
        contract = self._contract()
        frozen = freeze_model_contract(contract)
        self.assertEqual(set(model_contract_payload(frozen)), {
            "model_id",
            "model_revision",
            "processor_sha256",
            "embedding_dim",
            "dtype",
            "pooling",
            "l2_normalized",
            "language_profile",
            "similarity",
        })
        self.assertEqual(frozen["model_key"], frozen["contract_sha256"])
        self.assertEqual(
            frozen["contract_sha256"],
            hashlib.sha256(frozen["contract_json"].encode()).hexdigest(),
        )
        receipt = build_model_contract_receipt(frozen)
        unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
        self.assertEqual(receipt["receipt_sha256"], encoder_module.canonical_sha256(unsigned))
        self.assertEqual(receipt["model_contract"], frozen)

    def test_loaded_adapter_exposes_both_towers_and_contract_receipt(self):
        encoder = self._load()
        self.assertIsInstance(encoder, VisionTextEncoder)
        self.assertEqual(encoder.model_contract, self._contract())
        self.assertEqual(encoder.bundle_sha256, self.lock["bundle_sha256"])
        receipt = encoder.model_contract_receipt
        self.assertEqual(receipt["bundle_sha256"], self.lock["bundle_sha256"])
        self.assertEqual(receipt["processor_sha256"], self.lock["processor_sha256"])
        self.assertEqual(receipt["model_contract"], encoder.model_contract | {
            "model_key": encoder.model_contract_sha256,
            "contract_sha256": encoder.model_contract_sha256,
            "contract_json": encoder_module.canonical_json_bytes(
                encoder.model_contract
            ).decode(),
        })

    def test_loader_verifies_before_runtime_import(self):
        (self.root / "model.safetensors").write_bytes(b"tampered")
        loader = Mock(return_value=self.dependencies)
        with patch.object(encoder_module, "_load_runtime_dependencies", loader):
            with self.assertRaisesRegex(RetrievalEncoderError, "bundle validation"):
                LocalTransformersVisionTextEncoder._from_bundle_lock_for_test(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
                )
        loader.assert_not_called()

    def test_public_loader_rejects_generic_contract_before_runtime_import(self):
        loader = Mock(return_value=self.dependencies)
        with patch.object(encoder_module, "_load_runtime_dependencies", loader):
            with self.assertRaisesRegex(
                RetrievalEncoderError,
                "only the approved SigLIP2 model contract",
            ):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
                    expected_bundle_sha256=str(self.lock["bundle_sha256"]),
                )
        loader.assert_not_called()

    def test_snapshot_hash_passes_are_limited_to_initial_lock_and_snapshot(self):
        with patch.object(
            processor_module,
            "_sha256_file",
            wraps=processor_module._sha256_file,
        ) as hash_file:
            self._load()

        self.assertEqual(hash_file.call_count, 2 * len(self.lock["files"]))

    def test_source_replacement_during_snapshot_fails_closed_before_runtime_import(self):
        runtime_loader = Mock(return_value=self.dependencies)
        original_copy = encoder_module._copy_snapshot_file

        def replace_model_before_copy(*args, **kwargs):
            relative = args[2]
            if relative == "model.safetensors":
                replacement = self.root / "model.safetensors.replacement"
                replacement.write_bytes(b"replaced during snapshot")
                os.replace(replacement, self.root / relative)
            return original_copy(*args, **kwargs)

        with (
            patch.object(
                encoder_module,
                "_copy_snapshot_file",
                side_effect=replace_model_before_copy,
            ),
            patch.object(
                encoder_module,
                "_load_runtime_dependencies",
                runtime_loader,
            ),
        ):
            with self.assertRaisesRegex(
                RetrievalEncoderError,
                "changed during copy",
            ):
                LocalTransformersVisionTextEncoder._from_bundle_lock_for_test(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
                    expected_bundle_sha256=str(self.lock["bundle_sha256"]),
                )

        runtime_loader.assert_not_called()

    def test_loader_forces_offline_local_only_safe_loading(self):
        with patch.dict(
            os.environ,
            {"HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0"},
        ):
            encoder = self._load(device="cuda:0", dtype="float16")
            self.assertEqual(os.environ["HF_HUB_OFFLINE"], "1")
            self.assertEqual(os.environ["TRANSFORMERS_OFFLINE"], "1")
        self.assertEqual(self.model.to_device, "device:cuda:0")
        self.assertTrue(self.model.eval_called)
        processor_call = self.dependencies.auto_processor.from_pretrained.call_args
        self.assertEqual(
            processor_call.kwargs,
            {"local_files_only": True, "trust_remote_code": False},
        )
        model_call = self.dependencies.auto_model.from_pretrained.call_args
        snapshot_root = Path(model_call.args[0])
        self.assertNotEqual(snapshot_root, self.root.resolve())
        self.assertTrue(snapshot_root.is_dir())
        self.assertEqual(model_call.kwargs["local_files_only"], True)
        self.assertEqual(model_call.kwargs["trust_remote_code"], False)
        self.assertEqual(model_call.kwargs["use_safetensors"], True)
        self.assertEqual(model_call.kwargs["dtype"], "torch.float16")
        self.assertNotIn("revision", model_call.kwargs)
        encoder.close()
        self.assertFalse(snapshot_root.parent.exists())

    def test_image_and_text_towers_apply_shared_float32_contract(self):
        encoder = self._load()
        frames = np.zeros((2, 3, 1, 2), dtype=np.uint8)
        frames[:, 0, :, :] = 11
        frames[:, 1, :, :] = 22
        frames[:, 2, :, :] = 33
        image_vector = encoder.encode_images(frames)
        expected = np.array([0.3, 0.9], dtype=np.float32)
        expected /= np.linalg.norm(expected)
        np.testing.assert_allclose(image_vector, expected, rtol=1e-6)
        self.assertEqual(image_vector.dtype, np.float32)
        self.assertEqual(self.model.image_calls, 1)
        self.assertEqual(self.processor.image_arrays[0].shape, (1, 2, 3))
        np.testing.assert_array_equal(
            self.processor.image_arrays[0][0, 0],
            np.array([11, 22, 33], dtype=np.uint8),
        )

        text_vector = encoder.encode_text("snow mountain")
        np.testing.assert_allclose(text_vector, [0.0, 1.0], rtol=1e-6)
        self.assertEqual(text_vector.dtype, np.float32)
        self.assertEqual(self.model.text_calls, 1)
        self.assertFalse(self.processor.tokenizer.calls[-1]["truncation"])
        text_call = self.processor.calls[-1]
        self.assertFalse(text_call["truncation"])
        self.assertEqual(text_call["padding"], "max_length")
        self.assertEqual(text_call["max_length"], 5)

    def test_numeric_helpers_are_finite_unit_l2_and_cosine(self):
        result = l2_normalize_float32([3.0, 4.0], expected_dim=2)
        self.assertEqual(result.dtype, np.float32)
        np.testing.assert_allclose(result, [0.6, 0.8], rtol=1e-6)
        self.assertAlmostEqual(float(np.linalg.norm(result)), 1.0, places=6)
        pooled = pool_frame_embeddings_float32(
            [[3.0, 4.0], [0.0, 2.0]], expected_dim=2
        )
        expected = np.array([0.3, 0.9], dtype=np.float32)
        expected /= np.linalg.norm(expected)
        np.testing.assert_allclose(pooled, expected, rtol=1e-6)
        self.assertAlmostEqual(cosine_similarity_float32([3, 4], [0, 5]), 0.8, places=6)
        np.testing.assert_allclose(
            normalize_query_embedding_float32([0.0, 5.0], expected_dim=2),
            [0.0, 1.0],
        )

    def test_numeric_helpers_reject_nonfinite_zero_wrong_shape_and_cancellation(self):
        for value in (
            [],
            [[1.0, 0.0]],
            [math.nan, 0.0],
            [math.inf, 0.0],
            [0.0, 0.0],
            [1.0 + 2.0j, 0.0],
        ):
            with self.subTest(value=value):
                with self.assertRaises(RetrievalEncoderError):
                    normalize_query_embedding_float32(value, expected_dim=2)
        with self.assertRaisesRegex(RetrievalEncoderError, "dimension mismatch"):
            l2_normalize_float32([1.0, 0.0], expected_dim=3)
        with self.assertRaises(RetrievalEncoderError):
            pool_frame_embeddings_float32([[1.0, 0.0], [-1.0, 0.0]], expected_dim=2)
        with self.assertRaisesRegex(RetrievalEncoderError, "dimension mismatch"):
            cosine_similarity_float32([1.0, 0.0], [1.0, 0.0, 0.0], expected_dim=2)
        with self.assertRaisesRegex(RetrievalEncoderError, "dimension mismatch"):
            cosine_similarity_float32([1.0, 0.0], [1.0, 0.0, 0.0])

    def test_queries_and_frames_are_bounded_before_forward(self):
        encoder = self._load()
        for value in ("", " \t\n", None):
            with self.subTest(value=value):
                with self.assertRaises(RetrievalEncoderError):
                    encoder.encode_text(value)
        with self.assertRaisesRegex(RetrievalEncoderError, "token limit"):
            encoder.encode_text("one two three four")
        self.assertEqual(self.model.text_calls, 0)

        for frames in (
            np.zeros((1, 3, 2, 2), dtype=np.float32),
            np.zeros((1, 2, 2, 3), dtype=np.uint8),
            np.zeros((0, 3, 2, 2), dtype=np.uint8),
            np.zeros((1, 4, 2, 2), dtype=np.uint8),
        ):
            with self.subTest(shape=frames.shape, dtype=frames.dtype):
                with self.assertRaises(RetrievalEncoderError):
                    encoder.encode_images(frames)
        self.assertEqual(self.model.image_calls, 0)

    def test_model_output_dimensions_and_tower_presence_are_checked(self):
        encoder = self._load()
        frames = np.zeros((2, 3, 1, 1), dtype=np.uint8)
        self.model.image_output = _FakeFeatureTensor([[1.0, 0.0, 0.0]] * 2)
        with self.assertRaisesRegex(RetrievalEncoderError, "dimension mismatch"):
            encoder.encode_images(frames)
        self.model.image_output = _FakeFeatureTensor([[1.0, 0.0]])
        with self.assertRaisesRegex(RetrievalEncoderError, "different number"):
            encoder.encode_images(frames)
        self.model.text_output = SimpleNamespace(
            pooler_output=_FakeFeatureTensor([[1.0, 0.0], [0.0, 1.0]])
        )
        with self.assertRaisesRegex(RetrievalEncoderError, "exactly one"):
            encoder.encode_text("snow")

        self.model.get_text_features = None
        with patch.object(
            encoder_module,
            "_load_runtime_dependencies",
            return_value=self.dependencies,
        ):
            with self.assertRaisesRegex(RetrievalEncoderError, "both"):
                LocalTransformersVisionTextEncoder._from_bundle_lock_for_test(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=SIGLIP2_PROCESSOR_PATHS,
                )

    def test_exact_siglip2_default_path_cannot_be_bypassed_by_synthetic_lock(self):
        loader = Mock(return_value=self.dependencies)
        with patch.object(encoder_module, "_load_runtime_dependencies", loader):
            with self.assertRaisesRegex(RetrievalEncoderError, "bundle validation"):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                )
        loader.assert_not_called()

    def test_approved_siglip2_contract_constants_are_768_and_frozen(self):
        self.assertEqual(SIGLIP2_EMBEDDING_DIM, 768)
        approved = {
            "model_id": SIGLIP2_MODEL_ID,
            "model_revision": SIGLIP2_MODEL_REVISION,
            "processor_sha256": "a" * 64,
            "embedding_dim": SIGLIP2_EMBEDDING_DIM,
            "dtype": VECTOR_DTYPE,
            "pooling": VECTOR_POOLING,
            "l2_normalized": True,
            "language_profile": VECTOR_LANGUAGE_PROFILE,
            "similarity": VECTOR_SIMILARITY,
        }
        self.assertEqual(model_contract_payload(approved)["embedding_dim"], 768)
        with self.assertRaises(ValueError):
            model_contract_payload({**approved, "similarity": "dot"})


if __name__ == "__main__":
    unittest.main()
