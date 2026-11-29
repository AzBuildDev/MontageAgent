from __future__ import annotations

from contextlib import closing, redirect_stderr
import inspect
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

import scripts.build_native_video_retrieval_production as production_module
from scripts.build_native_video_retrieval_index import (
    build_retrieval_index_copy,
    deterministic_fake_vector,
    fake_model_contract,
)
from scripts.build_native_video_retrieval_production import (
    SourceVideoMismatchError,
    _build_production_retrieval_index_copy,
    _validate_public_paths,
    _write_new_text_atomic,
    build_production_retrieval_index_copy,
    main as production_main,
)
from scripts.native_video_migrations import sha256_file
from scripts.native_video_editing_contract import EDITING_POLICY_VERSION
from scripts.native_video_editing_policy import editing_policy_sha256
from scripts.native_video_mlx_runner import (
    sample_pixels_sha256,
    sample_plan_sha256,
)
from scripts.native_video_retrieval_contract import (
    build_receipt_sha256,
    freeze_model_contract,
)
from scripts.native_video_retrieval_encoder import (
    pool_frame_embeddings_float32,
)
from scripts.native_video_retrieval_documents import (
    load_retrieval_contract_document,
)
from scripts.native_video_store import create_schema


HASH_A = "a" * 64
HASH_B = "b" * 64
NOW = "2026-08-11T00:00:00+00:00"


class RGBOnlyEncoder:
    def __init__(self, *, fail_on_call: int | None = None) -> None:
        self.model_contract = freeze_model_contract(
            {
                "model_id": "test/local-pixel-model",
                "model_revision": "1" * 40,
                "processor_sha256": "2" * 64,
                "embedding_dim": 4,
                "dtype": "float16-le",
                "pooling": "frame_l2_mean_then_l2",
                "l2_normalized": True,
                "language_profile": "zh-en",
                "similarity": "cosine",
            }
        )
        self.model_id = self.model_contract["model_id"]
        self.model_revision = self.model_contract["model_revision"]
        self.processor_sha256 = self.model_contract["processor_sha256"]
        self.embedding_dim = self.model_contract["embedding_dim"]
        self.fail_on_call = fail_on_call
        self.calls: list[np.ndarray] = []

    def encode_images(self, frames: np.ndarray) -> np.ndarray:
        self.calls.append(frames.copy())
        if self.fail_on_call == len(self.calls):
            raise RuntimeError("synthetic encoder failure")
        # This method has no filename, database row, or semantic-text input.
        channel_means = frames.mean(axis=(0, 2, 3), dtype=np.float32)
        raw = np.array(
            [channel_means[0] + 1.0, channel_means[1], channel_means[2], 1.0],
            dtype=np.float32,
        )
        return raw / np.linalg.norm(raw)

    def encode_text(self, text: str) -> np.ndarray:
        del text
        return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)


class NativeVideoRetrievalProductionTests(unittest.TestCase):
    def make_source(
        self,
        directory: Path,
        *,
        segment_count: int = 1,
    ) -> tuple[Path, Path, dict[str, np.ndarray]]:
        media_root = directory / "media"
        media_root.mkdir()
        video = media_root / "clip.mp4"
        video.write_bytes(b"local-user-video-bytes")
        source_sha = sha256_file(video)
        source_size = video.stat().st_size
        frames_by_chunk: dict[str, np.ndarray] = {}
        database = directory / "source-v9.sqlite"
        clip_id = "clip"
        attempt_id = "attempt"
        run_pointers: dict[str, str] = {}
        with closing(sqlite3.connect(database)) as connection:
            create_schema(connection)
            connection.execute(
                """
                INSERT INTO source_roots(
                    source_root_id,logical_name,host_root_path,
                    created_at,updated_at
                ) VALUES (?,?,?,?,?)
                """,
                ("root", "root", str(media_root), NOW, NOW),
            )
            connection.execute(
                """
                INSERT INTO native_video_attempts(
                    attempt_id,clip_id,source_sha256,source_size,
                    source_duration,relative_path,source_root_id,
                    segment_policy,segment_plan_json,segment_plan_sha256,
                    fps,max_tokens,temperature,thinking_mode,
                    backend_entrypoint,backend_version,python_version,
                    primary_model_id,primary_model_revision,
                    review_model_id,review_model_revision,
                    prompt_sha256,schema_sha256,status,
                    current_generator_run_id,current_reviewer_run_id,
                    current_adjudicator_run_id,created_at,updated_at,
                    finished_at,error_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    attempt_id,
                    clip_id,
                    source_sha,
                    source_size,
                    float(segment_count),
                    "clip.mp4",
                    "root",
                    "chunks",
                    "[]",
                    HASH_B,
                    1.0,
                    1024,
                    0.0,
                    "disabled",
                    "test",
                    "test",
                    "3.12",
                    "qwen",
                    "qrev",
                    "gemma",
                    "grev",
                    HASH_A,
                    HASH_B,
                    "completed",
                    None,
                    None,
                    None,
                    NOW,
                    NOW,
                    NOW,
                    None,
                ),
            )
            for segment_index in range(segment_count):
                chunk_id = f"chunk-{segment_index}"
                frames = np.full(
                    (1, 3, 64, 64),
                    segment_index * 20,
                    dtype=np.uint8,
                )
                frames[0, 0, :, :] += 10
                frames_by_chunk[chunk_id] = frames
                sample_times = [float(segment_index)]
                plan_sha = sample_plan_sha256(sample_times, 1.0)
                pixel_sha = sample_pixels_sha256(frames)
                connection.execute(
                    """
                    INSERT INTO native_video_chunks(
                        chunk_id,attempt_id,clip_id,chunk_index,
                        start_seconds,end_seconds,overlap_before_seconds,
                        overlap_after_seconds,plan_json,plan_sha256,status,
                        generator_run_id,reviewer_run_id,
                        adjudicator_run_id,error_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        chunk_id,
                        attempt_id,
                        clip_id,
                        segment_index,
                        float(segment_index),
                        float(segment_index + 1),
                        0.0,
                        0.0,
                        "{}",
                        HASH_B,
                        "completed",
                        None,
                        None,
                        None,
                        None,
                    ),
                )
                role_ids: dict[str, str] = {}
                for role in ("generator", "blind_reviewer", "adjudicator"):
                    run_id = f"run-{segment_index}-{role}"
                    role_ids[role] = run_id
                    run_pointers.setdefault(role, run_id)
                    runtime = {
                        "fps": 1.0,
                        "chunk_start_seconds": float(segment_index),
                        "chunk_end_seconds": float(segment_index + 1),
                        "model_input_max_edge": 64,
                    }
                    connection.execute(
                        """
                        INSERT INTO native_video_runs(
                            run_id,attempt_id,chunk_id,clip_id,role,
                            source_sha256,source_size,source_duration,
                            relative_path,source_root_id,model_id,
                            model_revision,backend_name,backend_entrypoint,
                            backend_version,python_version,prompt_sha256,
                            schema_sha256,segment_plan_sha256,
                            runtime_config_json,started_at,finished_at,
                            wall_time_ms,raw_output_json,parsed_output_json,
                            sample_count,sample_times_json,sample_fps,
                            sample_plan_sha256,sample_width,sample_height,
                            sample_pixels_sha256,status,error_json
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            run_id,
                            attempt_id,
                            chunk_id,
                            clip_id,
                            role,
                            source_sha,
                            source_size,
                            float(segment_count),
                            "clip.mp4",
                            "root",
                            "model",
                            "revision",
                            "mock",
                            "mock",
                            "mock",
                            "3.12",
                            HASH_A,
                            HASH_B,
                            HASH_B,
                            json.dumps(runtime, separators=(",", ":")),
                            NOW,
                            NOW,
                            1,
                            "{}",
                            "{}",
                            1,
                            json.dumps(sample_times, separators=(",", ":")),
                            1.0,
                            plan_sha,
                            64,
                            64,
                            pixel_sha,
                            "parsed",
                            None,
                        ),
                    )
                connection.execute(
                    """
                    UPDATE native_video_chunks
                    SET generator_run_id=?,reviewer_run_id=?,adjudicator_run_id=?
                    WHERE chunk_id=?
                    """,
                    (
                        role_ids["generator"],
                        role_ids["blind_reviewer"],
                        role_ids["adjudicator"],
                        chunk_id,
                    ),
                )
                provenance = {
                    "chunk_id": chunk_id,
                    "attempt_id": attempt_id,
                    "run_ids": role_ids,
                }
                connection.execute(
                    """
                    INSERT INTO native_video_editing_segments(
                        clip_id,attempt_id,segment_index,start_seconds,
                        end_seconds,stable_facts_json,candidate_facts_json,
                        disputed_facts_json,motion_json,lighting_json,
                        quality_json,editor_tags_json,provenance_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        clip_id,
                        attempt_id,
                        segment_index,
                        float(segment_index),
                        float(segment_index + 1),
                        "[]",
                        "[]",
                        "[]",
                        "{}",
                        "{}",
                        "{}",
                        "[]",
                        json.dumps(provenance, separators=(",", ":")),
                    ),
                )
            connection.execute(
                """
                UPDATE native_video_attempts
                SET current_generator_run_id=?,current_reviewer_run_id=?,
                    current_adjudicator_run_id=?
                WHERE attempt_id=?
                """,
                (
                    run_pointers["generator"],
                    run_pointers["blind_reviewer"],
                    run_pointers["adjudicator"],
                    attempt_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO native_video_reports(
                    clip_id,attempt_id,source_sha256,relative_path,
                    generator_run_id,reviewer_run_id,adjudication_run_id,
                    final_status,final_report_json,review_policy_sha256,
                    is_current,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    clip_id,
                    attempt_id,
                    source_sha,
                    "clip.mp4",
                    run_pointers["generator"],
                    run_pointers["blind_reviewer"],
                    run_pointers["adjudicator"],
                    "needs_review",
                    "{}",
                    HASH_A,
                    1,
                    NOW,
                    NOW,
                ),
            )
            connection.execute(
                """
                INSERT INTO native_video_editing_indexes(
                    clip_id,attempt_id,source_sha256,editing_status,
                    semantic_status,editing_policy_version,
                    editing_policy_sha256,index_json,index_sha256,
                    is_current,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    clip_id,
                    attempt_id,
                    source_sha,
                    "index_ready",
                    "needs_review",
                    EDITING_POLICY_VERSION,
                    editing_policy_sha256(),
                    "{}",
                    HASH_B,
                    1,
                    NOW,
                ),
            )
            connection.commit()
        return database, video, frames_by_chunk

    @staticmethod
    def decoder(frames_by_chunk: dict[str, np.ndarray]):
        def decode(_video_path, *, chunk, run):
            frames = frames_by_chunk[str(chunk["chunk_id"])].copy()
            return frames, {
                "sample_count": int(run["sample_count"]),
                "sample_times": json.loads(run["sample_times_json"]),
                "sample_fps": float(run["sample_fps"]),
                "sample_width": int(run["sample_width"]),
                "sample_height": int(run["sample_height"]),
                "sample_plan_sha256": run["sample_plan_sha256"],
                "sample_pixels_sha256": run["sample_pixels_sha256"],
                "decoder": "test-rgb24",
            }

        return decode

    @staticmethod
    def build_row(database: Path) -> sqlite3.Row:
        with closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM native_video_retrieval_builds"
            ).fetchone()
            if row is None:
                raise AssertionError("retrieval build row is missing")
            return row

    @staticmethod
    def make_bundle_lock(directory: Path) -> tuple[Path, Path]:
        root = directory / "bundle"
        root.mkdir()
        asset = root / "model.safetensors"
        asset.write_bytes(b"safe-local-model")
        lock = root / "bundle.lock.json"
        lock.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "path": asset.name,
                            "bytes": asset.stat().st_size,
                            "sha256": sha256_file(asset),
                        }
                    ],
                    "bundle_sha256": "c" * 64,
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        return lock, asset

    def test_pooling_normalizes_frames_before_mean_and_final_l2(self) -> None:
        values = np.array([[3.0, 4.0], [0.0, 2.0]], dtype=np.float32)
        result = pool_frame_embeddings_float32(values, expected_dim=2)
        expected = np.array([0.3, 0.9], dtype=np.float32)
        expected /= np.linalg.norm(expected)
        np.testing.assert_allclose(result, expected, rtol=1e-6, atol=1e-6)
        self.assertEqual(result.dtype, np.float32)

    def test_build_accepts_replayed_rgb_and_writes_canonical_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            source_before = source.read_bytes()
            video_before = video.read_bytes()
            encoder = RGBOnlyEncoder()

            summary = _build_production_retrieval_index_copy(
                source,
                output,
                encoder=encoder,
                decoder=self.decoder(frames),
            )

            self.assertTrue(summary["production_accepted"])
            self.assertEqual(summary["built_segment_count"], 1)
            self.assertEqual(len(encoder.calls), 1)
            self.assertEqual(encoder.calls[0].dtype, np.uint8)
            self.assertEqual(encoder.calls[0].shape, (1, 3, 64, 64))
            self.assertEqual(source.read_bytes(), source_before)
            self.assertEqual(video.read_bytes(), video_before)
            row = self.build_row(output)
            self.assertEqual(row["status"], "accepted")
            self.assertEqual(row["receipt_sha256"], build_receipt_sha256(row))
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_segment_embeddings"
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_retrieval_builds "
                        "WHERE status='accepted'"
                    ).fetchone()[0],
                    1,
                )
            for suffix in ("-wal", "-journal", "-shm"):
                self.assertFalse(Path(str(output) + suffix).exists())

    def test_encoder_failure_leaves_only_canonical_failed_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            with self.assertRaisesRegex(RuntimeError, "synthetic encoder failure"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(fail_on_call=1),
                    decoder=self.decoder(frames),
                )
            row = self.build_row(output)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["receipt_sha256"], build_receipt_sha256(row))
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_retrieval_builds "
                        "WHERE status='accepted'"
                    ).fetchone()[0],
                    0,
                )

    def test_partial_resume_reuses_only_valid_committed_embedding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory, segment_count=2)
            output = directory / "retrieval.sqlite"
            with self.assertRaisesRegex(RuntimeError, "synthetic encoder failure"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(fail_on_call=2),
                    decoder=self.decoder(frames),
                )

            encoder = RGBOnlyEncoder()
            summary = _build_production_retrieval_index_copy(
                source,
                output,
                encoder=encoder,
                resume=True,
                decoder=self.decoder(frames),
            )
            self.assertTrue(summary["production_accepted"])
            self.assertEqual(summary["reused_segment_count"], 1)
            self.assertEqual(summary["built_segment_count"], 1)
            self.assertEqual(len(encoder.calls), 1)

    def test_accepted_resume_is_byte_for_byte_read_only_noop(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            _build_production_retrieval_index_copy(
                source,
                output,
                encoder=RGBOnlyEncoder(),
                decoder=self.decoder(frames),
            )
            output_before = output.read_bytes()
            encoder = RGBOnlyEncoder()

            def forbidden_decoder(*_args, **_kwargs):
                raise AssertionError("accepted resume must not decode")

            summary = _build_production_retrieval_index_copy(
                source,
                output,
                encoder=encoder,
                resume=True,
                decoder=forbidden_decoder,
            )
            self.assertTrue(summary["resume_noop"])
            self.assertEqual(summary["built_segment_count"], 0)
            self.assertEqual(len(encoder.calls), 0)
            self.assertEqual(output.read_bytes(), output_before)

    def test_unsafe_media_path_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    "UPDATE native_video_attempts SET relative_path='../escape.mp4'"
                )
                connection.execute(
                    "UPDATE native_video_runs SET relative_path='../escape.mp4'"
                )
                connection.commit()
            output = directory / "retrieval.sqlite"
            with self.assertRaisesRegex(RuntimeError, "relative media path is unsafe"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )
            self.assertEqual(self.build_row(output)["status"], "failed")

    def test_current_chunk_run_pointer_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            with closing(sqlite3.connect(source)) as connection:
                row = connection.execute(
                    "SELECT * FROM native_video_runs WHERE role='generator'"
                ).fetchone()
                values = list(row)
                columns = [
                    item[1]
                    for item in connection.execute(
                        "PRAGMA table_info(native_video_runs)"
                    )
                ]
                values[columns.index("run_id")] = "replacement-generator"
                placeholders = ",".join("?" for _ in columns)
                quoted = ",".join(f'"{column}"' for column in columns)
                connection.execute(
                    f"INSERT INTO native_video_runs({quoted}) VALUES ({placeholders})",
                    values,
                )
                connection.execute(
                    "UPDATE native_video_chunks SET generator_run_id=?",
                    ("replacement-generator",),
                )
                connection.commit()
            output = directory / "retrieval.sqlite"
            with self.assertRaisesRegex(RuntimeError, "not the current chunk run"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )
            self.assertEqual(self.build_row(output)["status"], "failed")

    def test_role_receipt_divergence_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            changed_times = [0.25]
            with closing(sqlite3.connect(source)) as connection:
                connection.execute(
                    """
                    UPDATE native_video_runs
                    SET sample_times_json=?,sample_plan_sha256=?
                    WHERE role='blind_reviewer'
                    """,
                    (
                        json.dumps(changed_times, separators=(",", ":")),
                        sample_plan_sha256(changed_times, 1.0),
                    ),
                )
                connection.commit()
            output = directory / "retrieval.sqlite"
            with self.assertRaisesRegex(
                RuntimeError,
                "unique recorded sample binding|sample receipts differ",
            ):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )
            self.assertEqual(self.build_row(output)["status"], "failed")

    def test_source_video_mutation_during_decode_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, video, frames = self.make_source(directory)
            base_decoder = self.decoder(frames)
            video_sha_before = sha256_file(video)

            def mutating_decoder(video_path, *, chunk, run):
                decoded = base_decoder(video_path, chunk=chunk, run=run)
                Path(video_path).write_bytes(Path(video_path).read_bytes() + b"changed")
                return decoded

            output = directory / "retrieval.sqlite"
            with self.assertRaisesRegex(SourceVideoMismatchError, "source video SHA"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=mutating_decoder,
                )
            row = self.build_row(output)
            self.assertEqual(row["status"], "failed")
            validation = json.loads(row["validation_json"])
            self.assertGreaterEqual(validation["source_video_mismatch_count"], 1)
            self.assertNotEqual(sha256_file(video), video_sha_before)

    def test_phase_one_fake_builder_cannot_enter_production(self) -> None:
        parameters = inspect.signature(build_production_retrieval_index_copy).parameters
        self.assertNotIn("encoder", parameters)
        self.assertNotIn("vector_provider", parameters)
        self.assertNotIn("production_vectors", parameters)
        with self.assertRaisesRegex(ValueError, "phase 1 cannot create"):
            build_retrieval_index_copy(
                "unused.sqlite",
                "unused-output.sqlite",
                model_contract=fake_model_contract(),
                vector_provider=deterministic_fake_vector,
                production_vectors=True,
            )

    def test_public_api_forwards_canonical_bundle_digest_not_lock_file_sha(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source = directory / "source.sqlite"
            source.write_bytes(b"source")
            lock, _asset = self.make_bundle_lock(directory)
            canonical_bundle_sha = "c" * 64
            self.assertNotEqual(sha256_file(lock), canonical_bundle_sha)
            encoder = RGBOnlyEncoder()
            with (
                mock.patch(
                    "scripts.build_native_video_retrieval_production._load_encoder",
                    return_value=encoder,
                ) as loader,
                mock.patch(
                    "scripts.build_native_video_retrieval_production."
                    "_build_production_retrieval_index_copy",
                    return_value={"production_accepted": True},
                ),
            ):
                result = build_production_retrieval_index_copy(
                    source,
                    directory / "output.sqlite",
                    bundle_lock=lock,
                    expected_bundle_sha256=canonical_bundle_sha,
                )
            self.assertTrue(result["production_accepted"])
            loader.assert_called_once_with(
                lock.resolve(),
                device="cuda",
                dtype=None,
                expected_bundle_sha256=canonical_bundle_sha,
            )

    def test_public_preflight_rejects_bundle_and_output_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source = directory / "source.sqlite"
            source.write_bytes(b"source")
            lock, asset = self.make_bundle_lock(directory)
            expected = "c" * 64
            with mock.patch(
                "scripts.build_native_video_retrieval_production._load_encoder"
            ) as loader:
                with self.assertRaisesRegex(ValueError, "outside the verified bundle"):
                    build_production_retrieval_index_copy(
                        source,
                        lock.parent / "output.sqlite",
                        bundle_lock=lock,
                        expected_bundle_sha256=expected,
                    )
                loader.assert_not_called()

            hardlinked_output = directory / "hardlinked.sqlite"
            os.link(asset, hardlinked_output)
            with self.assertRaisesRegex(ValueError, "bundle files must differ"):
                _validate_public_paths(
                    source,
                    hardlinked_output,
                    lock,
                    expected_bundle_sha256=expected,
                    resume=True,
                )

            existing_json = directory / "summary.json"
            existing_json.write_text("preserve", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                _validate_public_paths(
                    source,
                    directory / "output.sqlite",
                    lock,
                    expected_bundle_sha256=expected,
                    resume=False,
                    output_json=existing_json,
                )
            self.assertEqual(existing_json.read_text(encoding="utf-8"), "preserve")

    def test_atomic_text_publish_never_clobbers(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            output = Path(raw) / "result.json"
            _write_new_text_atomic(output, "first\n")
            with self.assertRaises(FileExistsError):
                _write_new_text_atomic(output, "second\n")
            self.assertEqual(output.read_text(encoding="utf-8"), "first\n")

    def test_early_post_copy_failures_leave_canonical_failed_receipt(self) -> None:
        failure_patches = (
            (
                "scripts.build_native_video_retrieval_production."
                "migrate_retrieval_schema",
                mock.DEFAULT,
                RuntimeError("synthetic migration failure"),
            ),
            (
                "scripts.build_native_video_retrieval_production."
                "_retrieval_schema_errors",
                ["synthetic schema failure"],
                None,
            ),
            (
                "scripts.build_native_video_retrieval_production."
                "_upsert_model_contract",
                mock.DEFAULT,
                RuntimeError("synthetic upsert failure"),
            ),
        )
        for patch_target, return_value, side_effect in failure_patches:
            with (
                self.subTest(target=patch_target),
                tempfile.TemporaryDirectory() as raw,
            ):
                directory = Path(raw)
                source, _video, frames = self.make_source(directory)
                output = directory / "retrieval.sqlite"
                patch_kwargs = (
                    {"side_effect": side_effect}
                    if side_effect is not None
                    else {"return_value": return_value}
                )
                with mock.patch(patch_target, **patch_kwargs):
                    with self.assertRaises(RuntimeError):
                        _build_production_retrieval_index_copy(
                            source,
                            output,
                            encoder=RGBOnlyEncoder(),
                            decoder=self.decoder(frames),
                        )
                row = self.build_row(output)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["receipt_sha256"], build_receipt_sha256(row))

    def test_fresh_copy_destination_probe_failure_leaves_failed_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            real_open_readonly = production_module._open_readonly

            def fail_destination_probe(path):
                if Path(path).resolve() == output.resolve():
                    raise RuntimeError("synthetic destination probe failure")
                return real_open_readonly(path)

            with mock.patch.object(
                production_module,
                "_open_readonly",
                side_effect=fail_destination_probe,
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "synthetic destination probe failure",
                ):
                    _build_production_retrieval_index_copy(
                        source,
                        output,
                        encoder=RGBOnlyEncoder(),
                        decoder=self.decoder(frames),
                    )
            row = self.build_row(output)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["receipt_sha256"], build_receipt_sha256(row))
            with closing(sqlite3.connect(output)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM native_video_retrieval_builds "
                        "WHERE status='accepted'"
                    ).fetchone()[0],
                    0,
                )

    def test_probe_recovery_failure_removes_only_the_fresh_copy(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            real_open_readonly = production_module._open_readonly

            def fail_destination_probe(path):
                if Path(path).resolve() == output.resolve():
                    raise RuntimeError("synthetic destination probe failure")
                return real_open_readonly(path)

            with (
                mock.patch.object(
                    production_module,
                    "_open_readonly",
                    side_effect=fail_destination_probe,
                ),
                mock.patch.object(
                    production_module,
                    "_ensure_failed_receipt_after_copy",
                    side_effect=RuntimeError("synthetic recovery failure"),
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "fresh output copy was removed"
                ):
                    _build_production_retrieval_index_copy(
                        source,
                        output,
                        encoder=RGBOnlyEncoder(),
                        decoder=self.decoder(frames),
                    )
            for path in (output,) + tuple(
                Path(str(output) + suffix) for suffix in ("-wal", "-journal", "-shm")
            ):
                self.assertFalse(os.path.lexists(path))

    def test_existing_resume_probe_failure_never_deletes_or_mutates_output(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            _build_production_retrieval_index_copy(
                source,
                output,
                encoder=RGBOnlyEncoder(),
                decoder=self.decoder(frames),
            )
            output_before = output.read_bytes()
            real_open_readonly = production_module._open_readonly

            def fail_destination_probe(path):
                if Path(path).resolve() == output.resolve():
                    raise RuntimeError("synthetic resume probe failure")
                return real_open_readonly(path)

            with mock.patch.object(
                production_module,
                "_open_readonly",
                side_effect=fail_destination_probe,
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "synthetic resume probe failure"
                ):
                    _build_production_retrieval_index_copy(
                        source,
                        output,
                        encoder=RGBOnlyEncoder(),
                        resume=True,
                        decoder=self.decoder(frames),
                    )
            self.assertTrue(output.is_file())
            self.assertEqual(output.read_bytes(), output_before)

    def test_accepted_validation_rejects_bool_int_equivalence(self) -> None:
        mutations = (
            ("foreign_key_errors", False),
            ("pixel_replay_verified", 1),
        )
        for key, invalid_value in mutations:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as raw:
                directory = Path(raw)
                source, _video, frames = self.make_source(directory)
                output = directory / "retrieval.sqlite"
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )
                with closing(sqlite3.connect(output)) as connection:
                    connection.row_factory = sqlite3.Row
                    row = connection.execute(
                        "SELECT * FROM native_video_retrieval_builds"
                    ).fetchone()
                    validation = json.loads(row["validation_json"])
                    validation[key] = invalid_value
                    validation_json = json.dumps(
                        validation,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    candidate = dict(row)
                    candidate["validation_json"] = validation_json
                    candidate["receipt_sha256"] = None
                    receipt = build_receipt_sha256(candidate)
                    connection.execute(
                        """
                        UPDATE native_video_retrieval_builds
                        SET validation_json=?,receipt_sha256=?
                        WHERE build_id=?
                        """,
                        (validation_json, receipt, row["build_id"]),
                    )
                    connection.commit()
                output_before = output.read_bytes()
                with self.assertRaisesRegex(
                    RuntimeError,
                    "accepted production build receipt is invalid",
                ):
                    _build_production_retrieval_index_copy(
                        source,
                        output,
                        encoder=RGBOnlyEncoder(),
                        resume=True,
                        decoder=self.decoder(frames),
                    )
                self.assertEqual(output.read_bytes(), output_before)

    def test_production_rejects_every_sqlite_sidecar_node(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            output = directory / "retrieval.sqlite"
            sidecar = Path(str(source) + "-wal")
            sidecar.write_bytes(b"")
            with self.assertRaisesRegex(RuntimeError, "sidecar node is forbidden"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )
            sidecar.unlink()
            output_sidecar = Path(str(output) + "-journal")
            output_sidecar.mkdir()
            with self.assertRaisesRegex(RuntimeError, "sidecar node is forbidden"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )
            output_sidecar.rmdir()
            broken_sidecar = Path(str(source) + "-shm")
            try:
                os.symlink(directory / "missing-sidecar-target", broken_sidecar)
            except OSError:
                return
            self.assertFalse(broken_sidecar.exists())
            with self.assertRaisesRegex(RuntimeError, "sidecar node is forbidden"):
                _build_production_retrieval_index_copy(
                    source,
                    output,
                    encoder=RGBOnlyEncoder(),
                    decoder=self.decoder(frames),
                )

    def test_output_contract_closes_selftest_delivery_dependency_loop(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source, _video, frames = self.make_source(directory)
            lock, _asset = self.make_bundle_lock(directory)
            output = directory / "retrieval.sqlite"
            output_contract = directory / "RETRIEVAL_CONTRACT.json"
            encoder = RGBOnlyEncoder()
            with (
                mock.patch(
                    "scripts.build_native_video_retrieval_production._load_encoder",
                    return_value=encoder,
                ),
                mock.patch(
                    "scripts.build_native_video_retrieval_production.decode_chunk_frames",
                    self.decoder(frames),
                ),
            ):
                summary = build_production_retrieval_index_copy(
                    source,
                    output,
                    bundle_lock=lock,
                    expected_bundle_sha256="c" * 64,
                    output_contract=output_contract,
                )
            document = load_retrieval_contract_document(output_contract)
            self.assertEqual(
                document["base_database_sha256"],
                summary["source_database_sha256_before"],
            )
            self.assertEqual(document["build_id"], summary["build_id"])
            self.assertEqual(
                document["model"]["model_key"],
                summary["model_contract"]["model_key"],
            )
            with self.assertRaises(FileExistsError):
                _validate_public_paths(
                    source,
                    output,
                    lock,
                    expected_bundle_sha256="c" * 64,
                    resume=True,
                    output_contract=output_contract,
                )

    def test_cli_build_failure_closes_encoder_and_returns_without_traceback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            source = directory / "source.sqlite"
            source.write_bytes(b"source")
            lock, _asset = self.make_bundle_lock(directory)
            encoder = RGBOnlyEncoder()
            encoder.close = mock.Mock()  # type: ignore[attr-defined]
            arguments = [
                "build_native_video_retrieval_production.py",
                str(source),
                "--output-database",
                str(directory / "output.sqlite"),
                "--bundle-lock",
                str(lock),
                "--expected-bundle-sha256",
                "c" * 64,
            ]
            stderr = io.StringIO()
            with (
                mock.patch.object(sys, "argv", arguments),
                mock.patch(
                    "scripts.build_native_video_retrieval_production._load_encoder",
                    return_value=encoder,
                ),
                mock.patch(
                    "scripts.build_native_video_retrieval_production."
                    "_build_production_retrieval_index_copy",
                    side_effect=RuntimeError("synthetic build failure"),
                ),
                redirect_stderr(stderr),
            ):
                status = production_main()
            self.assertEqual(status, 1)
            encoder.close.assert_called_once_with()  # type: ignore[attr-defined]
            self.assertIn("synthetic build failure", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
