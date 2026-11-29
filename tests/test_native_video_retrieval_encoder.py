from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
from io import StringIO

import numpy as np

import scripts.native_video_retrieval_encoder as encoder_module
from scripts.lock_retrieval_model_bundle import main as lock_bundle_main
from scripts.native_video_retrieval_contract import (
    VECTOR_DTYPE,
    VECTOR_LANGUAGE_PROFILE,
    VECTOR_POOLING,
    VECTOR_SIMILARITY,
)
from scripts.native_video_retrieval_encoder import (
    LocalTransformersVisionTextEncoder,
    RetrievalEncoderError,
    VisionTextEncoder,
    l2_normalize_float32,
    normalize_query_embedding_float32,
    pool_frame_embeddings_float32,
)
from scripts.native_video_retrieval_processor import (
    BUNDLE_LOCK_FILENAME,
    RetrievalBundleError,
    build_bundle_lock,
    build_processor_manifest,
    canonical_json_bytes,
    processor_manifest_sha256,
    validate_bundle_relative_path,
    verify_local_model_bundle,
    verify_processor_manifest,
    write_bundle_lock,
)


MODEL_ID = "vendor/visual-text-model"
MODEL_REVISION = "0123456789abcdef0123456789abcdef01234567"
PROCESSOR_PATHS = (
    "processor/preprocessor_config.json",
    "tokenizer.json",
)


class ProcessorBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "bundle"
        (self.root / "processor").mkdir(parents=True)
        (self.root / "config.json").write_text(
            '{"model_type":"test"}\n', encoding="utf-8"
        )
        (self.root / "model.safetensors").write_bytes(b"fake-safe-weights")
        (self.root / "processor" / "preprocessor_config.json").write_text(
            '{"size":224}\n', encoding="utf-8"
        )
        (self.root / "tokenizer.json").write_text(
            '{"version":"1"}\n', encoding="utf-8"
        )

    def _write_lock(self) -> dict[str, object]:
        return write_bundle_lock(
            self.root,
            model_id=MODEL_ID,
            model_revision=MODEL_REVISION,
            processor_paths=PROCESSOR_PATHS,
        )

    def test_processor_manifest_is_sorted_posix_canonical_json(self):
        manifest = build_processor_manifest(
            self.root,
            reversed(PROCESSOR_PATHS),
        )
        self.assertEqual([row["path"] for row in manifest], list(PROCESSOR_PATHS))
        self.assertEqual(
            [set(row) for row in manifest],
            [{"path", "bytes", "sha256"}, {"path", "bytes", "sha256"}],
        )
        expected = hashlib.sha256(canonical_json_bytes(manifest)).hexdigest()
        self.assertEqual(processor_manifest_sha256(manifest), expected)
        self.assertEqual(
            verify_processor_manifest(
                self.root,
                manifest,
                expected_paths=PROCESSOR_PATHS,
                expected_sha256=expected,
            ),
            expected,
        )

    def test_relative_paths_reject_cross_platform_escape_forms(self):
        invalid = (
            "",
            "/absolute.json",
            "C:/absolute.json",
            "C:drive-relative.json",
            "../escape.json",
            "nested/../escape.json",
            "nested\\windows.json",
            "nested\x00nul.json",
            "./dot.json",
            "nested//double.json",
            "nested/trailing/",
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(RetrievalBundleError):
                    validate_bundle_relative_path(value)
        self.assertEqual(
            validate_bundle_relative_path("processor/tokenizer.json"),
            "processor/tokenizer.json",
        )

    def test_manifest_rejects_case_collision_directory_and_missing_file(self):
        with self.assertRaisesRegex(RetrievalBundleError, "case-colliding"):
            build_processor_manifest(
                self.root,
                ["tokenizer.json", "TOKENIZER.JSON"],
            )
        with self.assertRaisesRegex(RetrievalBundleError, "not a file"):
            build_processor_manifest(self.root, ["processor"])
        with self.assertRaisesRegex(RetrievalBundleError, "missing"):
            build_processor_manifest(self.root, ["missing.json"])

    def test_manifest_rejects_unsorted_duplicate_and_unknown_fields(self):
        manifest = build_processor_manifest(self.root, PROCESSOR_PATHS)
        with self.assertRaisesRegex(RetrievalBundleError, "must be sorted"):
            processor_manifest_sha256(list(reversed(manifest)))
        with self.assertRaisesRegex(RetrievalBundleError, "duplicate"):
            processor_manifest_sha256([manifest[0], manifest[0]])
        malformed = [dict(manifest[0], extra=True)]
        with self.assertRaisesRegex(RetrievalBundleError, "exactly"):
            processor_manifest_sha256(malformed)

    def test_manifest_rejects_missing_and_extra_allowlist_entries(self):
        manifest = build_processor_manifest(self.root, PROCESSOR_PATHS)
        with self.assertRaisesRegex(RetrievalBundleError, "unexpected"):
            verify_processor_manifest(
                self.root,
                manifest,
                expected_paths=[PROCESSOR_PATHS[0]],
            )
        with self.assertRaisesRegex(RetrievalBundleError, "missing"):
            verify_processor_manifest(
                self.root,
                manifest[:1],
                expected_paths=PROCESSOR_PATHS,
            )

    def test_manifest_rejects_byte_length_and_hash_tamper(self):
        manifest = build_processor_manifest(self.root, PROCESSOR_PATHS)
        tokenizer = self.root / "tokenizer.json"
        tokenizer.write_bytes(tokenizer.read_bytes() + b"x")
        with self.assertRaisesRegex(RetrievalBundleError, "byte length"):
            verify_processor_manifest(
                self.root,
                manifest,
                expected_paths=PROCESSOR_PATHS,
            )
        tokenizer.write_bytes(b"X" * manifest[1]["bytes"])
        with self.assertRaisesRegex(RetrievalBundleError, "SHA-256"):
            verify_processor_manifest(
                self.root,
                manifest,
                expected_paths=PROCESSOR_PATHS,
            )

    def test_manifest_rejects_symlink(self):
        target = self.root / "real-tokenizer.json"
        target.write_text("{}", encoding="utf-8")
        link = self.root / "linked-tokenizer.json"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("symlink creation is unavailable on this Windows host")
        with self.assertRaisesRegex(RetrievalBundleError, "symlink"):
            build_processor_manifest(self.root, ["linked-tokenizer.json"])

    def test_manifest_rejects_hardlinks_and_junctions(self):
        target = self.root / "tokenizer.json"
        hardlink = self.root / "hardlinked-tokenizer.json"
        os.link(target, hardlink)
        with self.assertRaisesRegex(RetrievalBundleError, "hardlink"):
            build_processor_manifest(self.root, ["hardlinked-tokenizer.json"])
        hardlink.unlink()

        junction = self.root / "processor"
        original_is_junction = getattr(Path, "is_junction", None)
        if original_is_junction is None:
            self.skipTest("Path.is_junction is unavailable")

        def marked_junction(path):
            return path == junction or original_is_junction(path)

        with patch.object(Path, "is_junction", marked_junction):
            with self.assertRaisesRegex(RetrievalBundleError, "junction"):
                build_processor_manifest(self.root, PROCESSOR_PATHS)

    def test_bundle_lock_binds_identity_all_files_and_processor_hash(self):
        payload = self._write_lock()
        self.assertEqual(payload["model_id"], MODEL_ID)
        self.assertEqual(payload["model_revision"], MODEL_REVISION)
        self.assertEqual(payload["processor_paths"], list(PROCESSOR_PATHS))
        self.assertEqual(
            payload["bundle_sha256"],
            hashlib.sha256(
                canonical_json_bytes(
                    {
                        key: value
                        for key, value in payload.items()
                        if key != "bundle_sha256"
                    }
                )
            ).hexdigest(),
        )
        verified = verify_local_model_bundle(
            self.root,
            expected_model_id=MODEL_ID,
            expected_model_revision=MODEL_REVISION,
            expected_processor_sha256=str(payload["processor_sha256"]),
            expected_processor_paths=PROCESSOR_PATHS,
            expected_bundle_sha256=str(payload["bundle_sha256"]),
        )
        self.assertEqual(verified.bundle_sha256, payload["bundle_sha256"])
        self.assertEqual(
            {entry.path for entry in verified.files},
            {
                "config.json",
                "model.safetensors",
                "processor/preprocessor_config.json",
                "tokenizer.json",
            },
        )

    def test_bundle_lock_refuses_mutable_revision(self):
        with self.assertRaisesRegex(RetrievalBundleError, "immutable"):
            build_bundle_lock(
                self.root,
                model_id=MODEL_ID,
                model_revision="main",
                processor_paths=PROCESSOR_PATHS,
            )

    def test_bundle_lock_writer_is_no_clobber(self):
        self._write_lock()
        lock_path = self.root / BUNDLE_LOCK_FILENAME
        original = lock_path.read_bytes()
        with self.assertRaisesRegex(RetrievalBundleError, "already exists"):
            self._write_lock()
        self.assertEqual(lock_path.read_bytes(), original)

    def test_bundle_lock_cli_creates_and_verifies_without_clobbering(self):
        arguments = [
            str(self.root),
            "--model-id",
            MODEL_ID,
            "--model-revision",
            MODEL_REVISION,
        ]
        for path in PROCESSOR_PATHS:
            arguments.extend(("--processor-path", path))
        output = StringIO()
        with patch("sys.stdout", output):
            self.assertEqual(lock_bundle_main(arguments), 0)
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt["model_id"], MODEL_ID)
        self.assertEqual(receipt["model_revision"], MODEL_REVISION)
        self.assertEqual(
            Path(receipt["verified_bundle_root"]),
            self.root.resolve(strict=True),
        )
        error = StringIO()
        with patch("sys.stderr", error):
            self.assertEqual(lock_bundle_main(arguments), 2)
        self.assertIn("already exists", error.getvalue())

    def test_bundle_lock_requires_safetensors_and_rejects_pickle_weights(self):
        safe = self.root / "model.safetensors"
        safe.unlink()
        with self.assertRaisesRegex(RetrievalBundleError, "safetensors"):
            build_bundle_lock(
                self.root,
                model_id="vendor/model",
                model_revision="1" * 40,
                processor_paths=PROCESSOR_PATHS,
            )
        for suffix in (".bin", ".pt", ".pth", ".ckpt", ".pkl", ".pickle"):
            unsafe = self.root / f"weights{suffix}"
            unsafe.write_bytes(b"pickle-like")
            with self.assertRaisesRegex(RetrievalBundleError, "pickle-backed"):
                build_bundle_lock(
                    self.root,
                    model_id="vendor/model",
                    model_revision="1" * 40,
                    processor_paths=PROCESSOR_PATHS,
                )
            unsafe.unlink()

    def test_bundle_lock_rejects_boolean_schema_version(self):
        payload = self._write_lock()
        payload["schema_version"] = True
        (self.root / BUNDLE_LOCK_FILENAME).write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RetrievalBundleError, "schema_version"):
            verify_local_model_bundle(self.root)

    def test_bundle_verifier_rejects_extra_and_missing_files(self):
        payload = self._write_lock()
        extra = self.root / "unexpected.txt"
        extra.write_text("unexpected", encoding="utf-8")
        with self.assertRaisesRegex(RetrievalBundleError, "unexpected"):
            verify_local_model_bundle(
                self.root,
                expected_processor_sha256=str(payload["processor_sha256"]),
            )
        extra.unlink()
        (self.root / "config.json").unlink()
        with self.assertRaisesRegex(RetrievalBundleError, "missing"):
            verify_local_model_bundle(
                self.root,
                expected_processor_sha256=str(payload["processor_sha256"]),
            )

    def test_bundle_verifier_rejects_file_bytes_and_hash_tamper(self):
        payload = self._write_lock()
        weights = self.root / "model.safetensors"
        weights.write_bytes(weights.read_bytes() + b"x")
        with self.assertRaisesRegex(RetrievalBundleError, "byte length"):
            verify_local_model_bundle(
                self.root,
                expected_processor_sha256=str(payload["processor_sha256"]),
            )
        original_size = next(
            row["bytes"]
            for row in payload["files"]
            if row["path"] == "model.safetensors"
        )
        weights.write_bytes(b"Z" * original_size)
        with self.assertRaisesRegex(RetrievalBundleError, "SHA-256"):
            verify_local_model_bundle(
                self.root,
                expected_processor_sha256=str(payload["processor_sha256"]),
            )

    def test_bundle_verifier_rejects_allowlist_and_identity_mismatch(self):
        payload = self._write_lock()
        with self.assertRaisesRegex(RetrievalBundleError, "allowlist"):
            verify_local_model_bundle(
                self.root,
                expected_processor_sha256=str(payload["processor_sha256"]),
                expected_processor_paths=[PROCESSOR_PATHS[0]],
            )
        with self.assertRaisesRegex(RetrievalBundleError, "model_id"):
            verify_local_model_bundle(
                self.root,
                expected_model_id="other/model",
                expected_processor_sha256=str(payload["processor_sha256"]),
            )
        with self.assertRaisesRegex(RetrievalBundleError, "model_revision"):
            verify_local_model_bundle(
                self.root,
                expected_model_revision="f" * 40,
                expected_processor_sha256=str(payload["processor_sha256"]),
            )

    def test_bundle_verifier_rejects_lock_hash_and_duplicate_json_keys(self):
        payload = self._write_lock()
        lock_path = self.root / BUNDLE_LOCK_FILENAME
        altered = dict(payload)
        altered["model_id"] = "changed/model"
        lock_path.write_text(json.dumps(altered), encoding="utf-8")
        with self.assertRaisesRegex(RetrievalBundleError, "canonical SHA-256"):
            verify_local_model_bundle(self.root)
        lock_path.write_text(
            '{"schema_version":1,"schema_version":1}',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RetrievalBundleError, "duplicate JSON key"):
            verify_local_model_bundle(self.root)
        lock_path.write_text(
            '{"schema_version":NaN}',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(RetrievalBundleError, "non-standard JSON number"):
            verify_local_model_bundle(self.root)

    def test_bundle_lock_rejects_case_colliding_inventory(self):
        payload = self._write_lock()
        duplicate = dict(payload["files"][0])
        duplicate["path"] = duplicate["path"].upper()
        payload["files"] = [payload["files"][0], duplicate, *payload["files"][1:]]
        unsigned = {
            key: value for key, value in payload.items() if key != "bundle_sha256"
        }
        payload["bundle_sha256"] = hashlib.sha256(
            canonical_json_bytes(unsigned)
        ).hexdigest()
        (self.root / BUNDLE_LOCK_FILENAME).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        with self.assertRaisesRegex(RetrievalBundleError, "case-colliding"):
            verify_local_model_bundle(self.root)


class RetrievalNumericTests(unittest.TestCase):
    def test_l2_normalization_is_float32_and_unit_length(self):
        result = l2_normalize_float32([3.0, 4.0], expected_dim=2)
        self.assertEqual(result.dtype, np.float32)
        np.testing.assert_allclose(result, [0.6, 0.8], rtol=1e-6)
        self.assertAlmostEqual(float(np.linalg.norm(result)), 1.0, places=6)

    def test_frame_pooling_normalizes_each_frame_before_mean(self):
        result = pool_frame_embeddings_float32(
            [[3.0, 4.0], [0.0, 2.0]],
            expected_dim=2,
        )
        expected = np.array([0.3, 0.9], dtype=np.float32)
        expected /= np.linalg.norm(expected)
        self.assertEqual(result.dtype, np.float32)
        np.testing.assert_allclose(result, expected, rtol=1e-6)
        direct_mean = np.mean(np.array([[3.0, 4.0], [0.0, 2.0]]), axis=0)
        direct_mean /= np.linalg.norm(direct_mean)
        self.assertFalse(np.allclose(result, direct_mean))

    def test_numeric_helpers_reject_shape_dimension_and_bad_values(self):
        invalid_vectors = (
            [],
            [[1.0, 0.0]],
            [math.nan, 0.0],
            [math.inf, 0.0],
            [0.0, 0.0],
            [1.0 + 2.0j, 0.0],
        )
        for vector in invalid_vectors:
            with self.subTest(vector=vector):
                with self.assertRaises(RetrievalEncoderError):
                    normalize_query_embedding_float32(vector, expected_dim=2)
        with self.assertRaisesRegex(RetrievalEncoderError, "dimension mismatch"):
            l2_normalize_float32([1.0, 0.0], expected_dim=3)
        invalid_frames = (
            [],
            [1.0, 0.0],
            [[0.0, 0.0]],
            [[math.nan, 0.0]],
            [[math.inf, 0.0]],
            [[1.0, 0.0], [-1.0, 0.0]],
        )
        for matrix in invalid_frames:
            with self.subTest(matrix=matrix):
                with self.assertRaises(RetrievalEncoderError):
                    pool_frame_embeddings_float32(matrix, expected_dim=2)

    def test_expected_dimension_rejects_bool_zero_and_non_integer(self):
        for dimension in (True, 0, -1, 2.5):
            with self.subTest(dimension=dimension):
                with self.assertRaises(RetrievalEncoderError):
                    l2_normalize_float32([1.0], expected_dim=dimension)

    def test_protocol_requires_same_instance_to_expose_both_towers(self):
        class FakeDualEncoder:
            model_id = MODEL_ID
            model_revision = MODEL_REVISION
            processor_sha256 = "a" * 64
            embedding_dim = 2
            model_contract = {}

            def encode_images(self, frames):
                return np.array([1.0, 0.0], dtype=np.float32)

            def encode_text(self, text):
                return np.array([1.0, 0.0], dtype=np.float32)

        self.assertIsInstance(FakeDualEncoder(), VisionTextEncoder)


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


class _FakeImageValue:
    mode = "RGB"

    def __init__(self, array) -> None:
        self.array = np.asarray(array)

    def convert(self, mode):
        self.mode = mode
        return self


class _FakeImageModule:
    @staticmethod
    def fromarray(array):
        return _FakeImageValue(array)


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

    def get_image_features(self, **kwargs):
        self.image_calls += 1
        return self.image_output

    def get_text_features(self, **kwargs):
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
        (self.root / "processor").mkdir(parents=True)
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        (self.root / "model.safetensors").write_bytes(b"weights")
        (self.root / "processor" / "preprocessor_config.json").write_text(
            "{}", encoding="utf-8"
        )
        (self.root / "tokenizer.json").write_text("{}", encoding="utf-8")
        self.lock = write_bundle_lock(
            self.root,
            model_id=MODEL_ID,
            model_revision=MODEL_REVISION,
            processor_paths=PROCESSOR_PATHS,
        )
        self.processor = _FakeProcessor()
        self.model = _FakeModel()
        self.auto_processor = SimpleNamespace(
            from_pretrained=Mock(return_value=self.processor)
        )
        self.auto_model = SimpleNamespace(from_pretrained=Mock(return_value=self.model))
        self.dependencies = encoder_module._RuntimeDependencies(
            torch=_FakeTorch,
            auto_model=self.auto_model,
            auto_processor=self.auto_processor,
            image=_FakeImageModule,
        )

    def _contract(self, dimension: int = 2) -> dict[str, object]:
        return {
            "model_id": MODEL_ID,
            "model_revision": MODEL_REVISION,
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
            encoder = LocalTransformersVisionTextEncoder.from_bundle_lock(
                self.root / BUNDLE_LOCK_FILENAME,
                expected_model_contract=self._contract(),
                expected_processor_paths=PROCESSOR_PATHS,
                **kwargs,
            )
        self.addCleanup(encoder.close)
        return encoder

    def test_offline_loader_uses_local_only_no_remote_code_and_one_model(self):
        with patch.dict(
            os.environ,
            {"HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0"},
        ):
            encoder = self._load(device="cuda:0", dtype="float16")
            self.assertEqual(os.environ["HF_HUB_OFFLINE"], "1")
            self.assertEqual(os.environ["TRANSFORMERS_OFFLINE"], "1")
        self.assertIsInstance(encoder, VisionTextEncoder)
        self.assertEqual(encoder.model_contract, self._contract())
        self.assertIs(encoder._model, self.model)
        self.assertTrue(self.model.eval_called)
        self.assertEqual(self.model.to_device, "device:cuda:0")
        processor_args, processor_kwargs = self.auto_processor.from_pretrained.call_args
        snapshot_root = Path(processor_args[0])
        self.assertNotEqual(snapshot_root, self.root.resolve())
        self.assertTrue(snapshot_root.is_dir())
        self.assertEqual(
            (snapshot_root / "model.safetensors").read_bytes(),
            b"weights",
        )
        self.assertEqual(
            processor_kwargs,
            {"local_files_only": True, "trust_remote_code": False},
        )
        model_args, model_kwargs = self.auto_model.from_pretrained.call_args
        self.assertEqual(model_args, (str(snapshot_root),))
        self.assertEqual(model_kwargs["local_files_only"], True)
        self.assertEqual(model_kwargs["trust_remote_code"], False)
        self.assertEqual(model_kwargs["use_safetensors"], True)
        self.assertEqual(model_kwargs["dtype"], "torch.float16")

    def test_close_removes_private_snapshot_and_is_idempotent(self):
        encoder = self._load()
        snapshot_root = Path(self.auto_model.from_pretrained.call_args.args[0])
        snapshot_container = snapshot_root.parent
        self.assertTrue(snapshot_container.is_dir())

        encoder.close()

        self.assertFalse(snapshot_container.exists())
        encoder.close()
        with self.assertRaisesRegex(RetrievalEncoderError, "closed"):
            encoder.encode_text("snow")

    def test_original_weight_mutation_in_dependency_loader_fails_and_cleans_snapshot(self):
        snapshot_roots: list[Path] = []
        create_snapshot = encoder_module._create_verified_bundle_snapshot

        def record_snapshot(*args, **kwargs):
            result = create_snapshot(*args, **kwargs)
            snapshot_roots.append(result[1].root)
            return result

        def mutate_source_during_dependency_load():
            (self.root / "model.safetensors").write_bytes(b"tampered")
            return self.dependencies

        with (
            patch.object(
                encoder_module,
                "_create_verified_bundle_snapshot",
                side_effect=record_snapshot,
            ),
            patch.object(
                encoder_module,
                "_load_runtime_dependencies",
                side_effect=mutate_source_during_dependency_load,
            ),
        ):
            with self.assertRaisesRegex(
                RetrievalEncoderError,
                "source model bundle after runtime loading validation failed",
            ):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=PROCESSOR_PATHS,
                )

        self.assertEqual(len(snapshot_roots), 1)
        self.assertFalse(snapshot_roots[0].parent.exists())
        loaded_root = Path(self.auto_model.from_pretrained.call_args.args[0])
        self.assertEqual(loaded_root, snapshot_roots[0])

    def test_original_weight_mutation_in_model_loader_never_loads_tampered_bytes(self):
        snapshot_roots: list[Path] = []
        bytes_seen_by_model: list[bytes] = []

        def load_from_snapshot(path, **_kwargs):
            snapshot_root = Path(path)
            snapshot_roots.append(snapshot_root)
            bytes_seen_by_model.append(
                (snapshot_root / "model.safetensors").read_bytes()
            )
            (self.root / "model.safetensors").write_bytes(b"tampered")
            return self.model

        self.auto_model.from_pretrained.side_effect = load_from_snapshot
        with patch.object(
            encoder_module,
            "_load_runtime_dependencies",
            return_value=self.dependencies,
        ):
            with self.assertRaisesRegex(
                RetrievalEncoderError,
                "source model bundle after runtime loading validation failed",
            ):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=PROCESSOR_PATHS,
                )

        self.assertEqual(bytes_seen_by_model, [b"weights"])
        self.assertEqual(len(snapshot_roots), 1)
        self.assertNotEqual(snapshot_roots[0], self.root.resolve())
        self.assertFalse(snapshot_roots[0].parent.exists())

    def test_image_and_text_towers_normalize_with_float32(self):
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

    def test_empty_non_string_and_overlong_queries_fail_before_forward(self):
        encoder = self._load()
        for value in ("", " \t\n", None):
            with self.subTest(value=value):
                with self.assertRaises(RetrievalEncoderError):
                    encoder.encode_text(value)
        with self.assertRaisesRegex(RetrievalEncoderError, "token limit"):
            encoder.encode_text("one two three four")
        self.assertEqual(self.model.text_calls, 0)

    def test_frames_require_nonempty_nchw_uint8_rgb(self):
        encoder = self._load()
        invalid = (
            np.zeros((1, 3, 2, 2), dtype=np.float32),
            np.zeros((1, 2, 2, 3), dtype=np.uint8),
            np.zeros((0, 3, 2, 2), dtype=np.uint8),
            np.zeros((1, 4, 2, 2), dtype=np.uint8),
        )
        for frames in invalid:
            with self.subTest(shape=frames.shape, dtype=frames.dtype):
                with self.assertRaises(RetrievalEncoderError):
                    encoder.encode_images(frames)
        self.assertEqual(self.model.image_calls, 0)

    def test_feature_dimension_and_batch_count_are_checked(self):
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

    def test_contract_dimension_mismatch_is_rejected(self):
        with patch.object(
            encoder_module,
            "_load_runtime_dependencies",
            return_value=self.dependencies,
        ):
            with self.assertRaisesRegex(RetrievalEncoderError, "projection dimension"):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(dimension=3),
                    expected_processor_paths=PROCESSOR_PATHS,
                )

    def test_tampered_bundle_fails_before_runtime_import(self):
        (self.root / "model.safetensors").write_bytes(b"tampered")
        loader = Mock(return_value=self.dependencies)
        with patch.object(encoder_module, "_load_runtime_dependencies", loader):
            with self.assertRaisesRegex(RetrievalEncoderError, "bundle validation"):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=self._contract(),
                    expected_processor_paths=PROCESSOR_PATHS,
                )
        loader.assert_not_called()

    def test_bundle_contract_identity_mismatch_fails_before_runtime_import(self):
        contract = self._contract()
        contract["model_id"] = "other/model"
        loader = Mock(return_value=self.dependencies)
        with patch.object(encoder_module, "_load_runtime_dependencies", loader):
            with self.assertRaisesRegex(RetrievalEncoderError, "model_id mismatch"):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                    expected_model_contract=contract,
                )
        loader.assert_not_called()

    def test_model_must_expose_both_towers_and_finite_text_limit(self):
        self.model.get_text_features = None
        with self.assertRaisesRegex(RetrievalEncoderError, "both"):
            self._load()
        self.model = _FakeModel()
        self.model.config = SimpleNamespace(projection_dim=2)
        self.processor.tokenizer.model_max_length = 10**30
        self.auto_model.from_pretrained.return_value = self.model
        with self.assertRaisesRegex(RetrievalEncoderError, "finite text limit"):
            self._load()

    def test_invalid_device_dtype_and_missing_projection_dimension_fail(self):
        with self.assertRaisesRegex(RetrievalEncoderError, "dtype"):
            self._load(dtype="float64")
        with self.assertRaisesRegex(RetrievalEncoderError, "Torch device"):
            self._load(device="invalid")
        self.model.config = SimpleNamespace(
            text_config=SimpleNamespace(max_position_embeddings=5)
        )
        self.auto_model.from_pretrained.return_value = self.model
        with patch.object(
            encoder_module,
            "_load_runtime_dependencies",
            return_value=self.dependencies,
        ):
            with self.assertRaisesRegex(RetrievalEncoderError, "ambiguous"):
                LocalTransformersVisionTextEncoder.from_bundle_lock(
                    self.root / BUNDLE_LOCK_FILENAME,
                )


if __name__ == "__main__":
    unittest.main()
