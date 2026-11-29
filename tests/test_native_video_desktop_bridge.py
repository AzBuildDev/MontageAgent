from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from scripts.native_video_desktop_bridge import (
    PROTOCOL,
    BridgeError,
    DesktopBridgeService,
    DesktopConfig,
    handle_request,
    run_protocol,
)
from scripts.native_video_retrieval_documents import build_retrieval_contract_document
from scripts.native_video_retrieval_processor import write_bundle_lock
from scripts.native_video_retrieval_v2 import build_retrieval_v2_contract_document
from tests import test_native_video_retrieval_search as _retrieval_support


ROOT = Path(__file__).resolve().parents[1]
# Spell the Chinese fixture by code point so its runtime value is exact even
# when a Windows test runner uses a legacy console code page.
CHINESE_QUERY = "\u96ea\u5c71\u4e0a\u7684\u6ed1\u96ea\u8005"


def make_bundle_config_fixture(root: Path) -> tuple[Path, Path, str]:
    """Create a small complete bundle and matching frozen contract fixture."""

    bundle = root / "bundle"
    (bundle / "processor").mkdir(parents=True)
    (bundle / "config.json").write_text('{"model_type":"fixture"}\n', encoding="utf-8")
    (bundle / "model.safetensors").write_bytes(b"fixture-safe-weights")
    processor_paths = (
        "processor/preprocessor_config.json",
        "tokenizer.json",
    )
    (bundle / processor_paths[0]).write_text('{"size":224}\n', encoding="utf-8")
    (bundle / processor_paths[1]).write_text('{"version":"1"}\n', encoding="utf-8")
    lock_payload = write_bundle_lock(
        bundle,
        model_id="fixture/siglip2",
        model_revision="0123456789abcdef0123456789abcdef01234567",
        processor_paths=processor_paths,
    )
    contract_payload = build_retrieval_contract_document(
        base_database_sha256="a" * 64,
        build_id="fixture-build",
        model_contract={
            "model_id": lock_payload["model_id"],
            "model_revision": lock_payload["model_revision"],
            "processor_sha256": lock_payload["processor_sha256"],
            "embedding_dim": 8,
            "dtype": "float16-le",
            "pooling": "frame_l2_mean_then_l2",
            "l2_normalized": True,
            "language_profile": "zh-en",
            "similarity": "cosine",
        },
    )
    contract = root / "RETRIEVAL_CONTRACT.json"
    contract.write_text(
        json.dumps(contract_payload, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    return bundle / "RETRIEVAL_MODEL_BUNDLE_LOCK.json", contract, str(
        lock_payload["bundle_sha256"]
    )


def make_v2_bundle_contract(root: Path, frozen_contract: Path) -> Path:
    """Build a strict fast-v2 contract with the same locked model identity."""

    model = json.loads(frozen_contract.read_text(encoding="utf-8"))["model"]
    digest = "a" * 64
    segment = {
        "clip_id": "fixture-clip",
        "attempt_id": "fixture-attempt",
        "segment_index": 0,
        "required_roles": ["generator"],
        "completed_roles": ["generator"],
        "run_ids": {"generator": "fixture-run"},
        "role_models": {"generator": {"model_id": "fixture/generator", "model_revision": "revision-1"}},
        "conflict_count": 0,
        "adjudication_reasons": [],
        "adjudicator_required": False,
        "auto_edit_eligible": False,
        "semantic_status": "unverified",
        "editing_status": "index_limited",
    }
    contract = build_retrieval_v2_contract_document(
        base_database_sha256=digest,
        database_sha256="b" * 64,
        build_id="fixture-build",
        review_mode="fast",
        model_contract=model,
        coverage={
            "required_segment_count": 1,
            "completed_segment_count": 1,
            "segments": [segment],
        },
        build={
            "status": "accepted",
            "source_database_sha256_before": digest,
            "source_database_sha256_after": digest,
            "base_content_sha256_before": "c" * 64,
            "base_content_sha256_after": "c" * 64,
            "model_run_count_before": 1,
            "model_run_count_after": 1,
            "parsed_outputs_sha256_before": "d" * 64,
            "parsed_outputs_sha256_after": "d" * 64,
            "expected_segment_count": 1,
            "embedded_segment_count": 1,
            "failed_segment_count": 0,
            "validation": {},
        },
        capabilities={
            "candidate_search": True,
            "auto_edit": False,
            "frozen_retrieval_v1_compatible": False,
            "index_status": "index_limited",
        },
    )
    path = root / "RETRIEVAL_V2_CONTRACT.json"
    path.write_text(json.dumps(contract, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    return path


class FakeEncoder:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeBusyThread:
    def __init__(self) -> None:
        self.join_timeouts: list[float | None] = []

    def is_alive(self) -> bool:
        return True

    def join(self, timeout: float | None = None) -> None:
        self.join_timeouts.append(timeout)


class FakeTimedLock:
    def __init__(self) -> None:
        self.acquire_timeouts: list[float | None] = []
        self.release_count = 0

    def acquire(self, timeout: float | None = None) -> bool:
        self.acquire_timeouts.append(timeout)
        return True

    def release(self) -> None:
        self.release_count += 1


class RecordingService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.closed = False
        self.event_sink = None

    def dispatch(self, method: str, params: object) -> dict[str, object]:
        self.calls.append((method, dict(params)))
        if method == "unknown.method":
            raise BridgeError("method_unknown", "unsupported")
        if method == "shutdown":
            self.closed = True
            return {"state": "closed"}
        return {"accepted": True}

    def set_event_sink(self, sink) -> None:
        self.event_sink = sink

    def close(self) -> None:
        self.closed = True


class NativeVideoDesktopBridgeProtocolTests(unittest.TestCase):
    def test_handler_preserves_unicode_multiline_query_and_request_identity(self) -> None:
        service = RecordingService()
        query = CHINESE_QUERY + "\nwide shot"
        response = handle_request(
            service,
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "search-中文-1",
                "method": "retrieval.search",
                "params": {"query": query, "top_k": 7},
            },
        )
        self.assertEqual(response["protocol"], PROTOCOL)
        self.assertEqual(response["type"], "response")
        self.assertEqual(response["id"], "search-中文-1")
        self.assertTrue(response["ok"])
        self.assertEqual(
            service.calls,
            [("retrieval.search", {"query": query, "top_k": 7})],
        )

    def test_invalid_long_request_id_is_not_reflected(self) -> None:
        service = RecordingService()
        response = handle_request(
            service,
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "private-value-" * 20,
                "method": "system.hello",
                "params": {},
            },
        )
        self.assertFalse(response["ok"])
        self.assertEqual(response["id"], None)
        self.assertEqual(response["error"]["code"], "request_invalid")
        self.assertEqual(service.calls, [])

    def test_handler_rejects_protocol_extensions_and_unknown_methods(self) -> None:
        service = RecordingService()
        invalid = handle_request(
            service,
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "bad",
                "method": "retrieval.search",
                "params": {"query": "street"},
                "unexpected": True,
            },
        )
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["error"]["code"], "request_invalid")
        self.assertEqual(service.calls, [])

        unknown = handle_request(
            service,
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "unknown",
                "method": "unknown.method",
                "params": {},
            },
        )
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"]["code"], "method_unknown")

    def test_jsonl_loop_recovers_from_bad_and_oversized_lines_then_shuts_down(self) -> None:
        service = RecordingService()
        oversized = "x" * (1024 * 1024 + 1)
        shutdown = json.dumps(
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "quit",
                "method": "shutdown",
                "params": {},
            }
        )
        source = io.StringIO("not-json\n" + oversized + "\n" + shutdown + "\n")
        output = io.StringIO()
        self.assertEqual(run_protocol(service, source, output), 0)
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(
            [message.get("error", {}).get("code") for message in messages[:2]],
            ["json_invalid", "request_too_large"],
        )
        self.assertTrue(messages[2]["ok"])
        self.assertEqual(messages[2]["id"], "quit")
        self.assertTrue(service.closed)

    def test_jsonl_loop_rejects_duplicate_keys_before_dispatch(self) -> None:
        service = RecordingService()
        duplicate = json.dumps(
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "dup",
                "method": "retrieval.search",
                "params": {"query": "street"},
            },
            separators=(",", ":"),
        ).replace('"id":"dup"', '"id":"dup","id":"forged"', 1)
        shutdown = json.dumps(
            {
                "protocol": PROTOCOL,
                "type": "request",
                "id": "quit",
                "method": "shutdown",
                "params": {},
            },
            separators=(",", ":"),
        )
        source = io.StringIO(duplicate + "\n" + shutdown + "\n")
        output = io.StringIO()
        self.assertEqual(run_protocol(service, source, output), 0)
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(messages[0]["error"]["code"], "json_invalid")
        self.assertTrue(messages[1]["ok"])
        self.assertEqual([method for method, _params in service.calls], ["shutdown"])

    def test_jsonl_loop_rejects_duplicate_request_id_without_redispatch(self) -> None:
        service = RecordingService()
        request = {
            "protocol": PROTOCOL,
            "type": "request",
            "id": "same-id",
            "method": "retrieval.search",
            "params": {"query": "street"},
        }
        shutdown = {
            "protocol": PROTOCOL,
            "type": "request",
            "id": "quit",
            "method": "shutdown",
            "params": {},
        }
        source = io.StringIO(
            json.dumps(request) + "\n" + json.dumps(request) + "\n" + json.dumps(shutdown) + "\n"
        )
        output = io.StringIO()
        self.assertEqual(run_protocol(service, source, output), 0)
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertTrue(messages[0]["ok"])
        self.assertFalse(messages[1]["ok"])
        self.assertEqual(messages[1]["error"]["code"], "request_duplicate")
        self.assertEqual(
            [method for method, _params in service.calls],
            ["retrieval.search", "shutdown"],
        )

    def test_missing_startup_config_emits_one_utf8_fatal_protocol_line(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "missing.ini"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "native_video_desktop_bridge.py"),
                    "--config",
                    str(missing),
                ],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=10,
            )
        self.assertEqual(completed.returncode, 2)
        rendered = completed.stdout.decode("utf-8", errors="strict")
        lines = rendered.splitlines()
        self.assertEqual(len(lines), 1, rendered)
        fatal = json.loads(lines[0])
        self.assertEqual(fatal["protocol"], PROTOCOL)
        self.assertEqual(fatal["type"], "event")
        self.assertEqual(fatal["event"], "system.fatal")
        self.assertEqual(fatal["data"]["error"]["code"], "path_missing")

    def test_startup_rejects_isolated_model_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            lock, contract, expected = make_bundle_config_fixture(root)
            isolated_root = root / "isolated-lock"
            isolated_root.mkdir()
            isolated_lock = isolated_root / lock.name
            isolated_lock.write_bytes(lock.read_bytes())
            config = root / "isolated.ini"
            database = root / "database.sqlite"
            database.write_bytes(b"fixture")
            config.write_text(
                "[NativeVideoSemantic]\n"
                f"ProjectRoot={ROOT}\n"
                f"PythonExe={ROOT / '.venv' / 'python.exe'}\n"
                f"Database={database}\n"
                f"Contract={contract}\n"
                f"ModelBundleLock={isolated_lock}\n"
                f"ExpectedBundleSha256={expected}\n"
                "Device=cpu\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(BridgeError, "完整本地模型 bundle") as caught:
                DesktopConfig.from_ini(config)
            self.assertEqual(caught.exception.code, "model_bundle_invalid")

    def test_startup_accepts_complete_bundle_and_rejects_hash_or_revision_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            lock, contract, expected = make_bundle_config_fixture(root)
            database = root / "database.sqlite"
            database.write_bytes(b"fixture")

            def write_ini(path: Path, *, digest: str, contract_path: Path = contract) -> None:
                path.write_text(
                    "[NativeVideoSemantic]\n"
                    f"ProjectRoot={ROOT}\n"
                    f"PythonExe={ROOT / '.venv' / 'python.exe'}\n"
                    f"Database={database}\n"
                    f"Contract={contract_path}\n"
                    f"ModelBundleLock={lock}\n"
                    f"ExpectedBundleSha256={digest}\n"
                    "Device=cpu\n",
                    encoding="utf-8",
                )

            write_ini(root / "valid.ini", digest=expected)
            self.assertEqual(
                DesktopConfig.from_ini(root / "valid.ini").model_bundle_lock,
                lock.resolve(),
            )

            write_ini(root / "wrong-sha.ini", digest="b" * 64)
            with self.assertRaisesRegex(BridgeError, "完整本地模型 bundle") as wrong_sha:
                DesktopConfig.from_ini(root / "wrong-sha.ini")
            self.assertEqual(wrong_sha.exception.code, "model_bundle_invalid")

            mismatched_contract_payload = json.loads(contract.read_text(encoding="utf-8"))
            mismatched_contract_payload["model"]["model_revision"] = "f" * 40
            unsigned = dict(mismatched_contract_payload)
            unsigned.pop("retrieval_contract_sha256")
            from scripts.native_video_retrieval_contract import canonical_sha256

            mismatched_contract_payload["retrieval_contract_sha256"] = canonical_sha256(unsigned)
            mismatched_contract = root / "mismatched-contract.json"
            mismatched_contract.write_text(
                json.dumps(mismatched_contract_payload, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
            write_ini(
                root / "wrong-revision.ini",
                digest=expected,
                contract_path=mismatched_contract,
            )
            with self.assertRaisesRegex(BridgeError, "完整本地模型 bundle") as wrong_revision:
                DesktopConfig.from_ini(root / "wrong-revision.ini")
            self.assertEqual(wrong_revision.exception.code, "model_bundle_invalid")

    def test_startup_accepts_locked_v2_contract_and_rejects_tampered_v2(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            lock, frozen_contract, expected = make_bundle_config_fixture(root)
            contract = make_v2_bundle_contract(root, frozen_contract)
            database = root / "database.sqlite"
            database.write_bytes(b"fixture")
            config = root / "v2.ini"
            config.write_text(
                "[NativeVideoSemantic]\n"
                f"ProjectRoot={ROOT}\n"
                f"PythonExe={ROOT / '.venv' / 'python.exe'}\n"
                f"Database={database}\n"
                f"Contract={contract}\n"
                f"ModelBundleLock={lock}\n"
                f"ExpectedBundleSha256={expected}\n"
                "Device=cpu\n",
                encoding="utf-8",
            )
            self.assertEqual(DesktopConfig.from_ini(config).contract, contract.resolve())

            tampered = json.loads(contract.read_text(encoding="utf-8"))
            tampered["capabilities"]["auto_edit"] = True
            contract.write_text(json.dumps(tampered, sort_keys=True), encoding="utf-8")
            with self.assertRaises(BridgeError) as caught:
                DesktopConfig.from_ini(config)
            self.assertEqual(caught.exception.code, "contract_mismatch")

    def test_optional_model_cache_root_is_explicit_and_backward_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "database.sqlite"
            bundle_lock, contract, expected_bundle_sha256 = make_bundle_config_fixture(root)
            model_cache = root / "approved-hf-cache"
            database.write_bytes(b"fixture")
            model_cache.mkdir()

            common = (
                "[NativeVideoSemantic]\n"
                f"ProjectRoot={ROOT}\n"
                f"PythonExe={ROOT / '.venv' / 'python.exe'}\n"
                f"Database={database}\n"
                f"Contract={contract}\n"
                f"ModelBundleLock={bundle_lock}\n"
                f"ExpectedBundleSha256={expected_bundle_sha256}\n"
                "Device=cpu\n"
                f"DataRoot={root / 'app-data'}\n"
            )
            configured = root / "configured.ini"
            configured.write_text(
                common + f"ModelCacheRoot={model_cache}\n",
                encoding="utf-8",
            )
            parsed = DesktopConfig.from_ini(configured)
            self.assertEqual(parsed.model_cache_root, model_cache.resolve())

            legacy = root / "legacy.ini"
            legacy.write_text(common, encoding="utf-8")
            self.assertIsNone(DesktopConfig.from_ini(legacy).model_cache_root)


class NativeVideoDesktopBridgeServiceTests(unittest.TestCase):
    def make_service(
        self,
        root: Path,
        *,
        relative_path: str = "current-clip.mp4",
    ) -> tuple[DesktopBridgeService, Path, Path, FakeEncoder, list[dict[str, object]]]:
        fixture = _retrieval_support.RetrievalSearchTests(
            "test_search_is_readonly_deterministic_and_returns_target"
        )
        _source, database, _model, contract = fixture.make_accepted_fixture(root)

        media_root = root / "media"
        media_root.mkdir()
        if ".." in Path(relative_path).parts:
            media = root / "escaped.mp4"
        else:
            media = media_root / relative_path
            media.parent.mkdir(parents=True, exist_ok=True)
        media_bytes = b"native-video-semantic-fixture"
        media.write_bytes(media_bytes)
        media_sha = hashlib.sha256(media_bytes).hexdigest()

        with closing(sqlite3.connect(database)) as connection:
            connection.execute(
                "UPDATE source_roots SET host_root_path=? WHERE source_root_id='root'",
                (str(media_root),),
            )
            # Keep the synthetic v2 coverage honest: generator and reviewer
            # are distinct model identities even though the fixture is
            # derived from a frozen v1 retrieval candidate.
            connection.execute(
                """
                UPDATE native_video_attempts
                SET primary_model_id='fixture/generator',
                    primary_model_revision='generator-revision',
                    review_model_id='fixture/reviewer',
                    review_model_revision='reviewer-revision'
                WHERE attempt_id='current-attempt'
                """
            )
            connection.execute(
                """
                UPDATE native_video_runs
                SET model_id=CASE WHEN role='generator'
                    THEN 'fixture/generator' ELSE 'fixture/reviewer' END,
                    model_revision=CASE WHEN role='generator'
                    THEN 'generator-revision' ELSE 'reviewer-revision' END
                WHERE attempt_id='current-attempt'
                """
            )
            connection.execute(
                """
                UPDATE native_video_attempts
                SET relative_path=?,source_size=?,source_sha256=?
                WHERE attempt_id='current-attempt'
                """,
                (relative_path, len(media_bytes), media_sha),
            )
            connection.execute(
                """
                UPDATE native_video_editing_segments
                SET stable_facts_json=?,candidate_facts_json=?,
                    disputed_facts_json=?,editor_tags_json=?,motion_json=?,
                    lighting_json=?,quality_json=?
                WHERE attempt_id='current-attempt' AND segment_index=0
                """,
                (
                    '[{"field":"semantic_label","value":"snow"},{"field":"semantic_label","value":"mountain"}]',
                    '[{"field":"subject","value":"fast skier"}]',
                    "[]",
                    '["wide shot"]',
                    '{"type":"tracking"}',
                    '{"time":"day"}',
                    '{"sharp":true}',
                ),
            )
            connection.execute(
                """
                UPDATE native_video_reports SET final_report_json=?
                WHERE attempt_id='current-attempt' AND is_current=1
                """,
                ('{"summary":"A skier crosses a snowy mountain."}',),
            )
            connection.execute(
                """
                UPDATE native_video_runs SET parsed_output_json=?
                WHERE attempt_id='current-attempt' AND role='adjudicator'
                """,
                ('{"summary":"A skier crosses a snowy mountain."}',),
            )
            connection.commit()

        contract_path = root / "RETRIEVAL_CONTRACT.json"
        contract_path.write_text(
            json.dumps(contract, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        bundle_lock = root / "RETRIEVAL_MODEL_BUNDLE_LOCK.json"
        bundle_lock.write_text("{}\n", encoding="utf-8")
        config = DesktopConfig(
            project_root=ROOT,
            python_executable=Path(sys.executable),
            database=database,
            contract=contract_path,
            model_bundle_lock=bundle_lock,
            expected_bundle_sha256="a" * 64,
            device="cpu",
            data_root=root / "app-data",
        )
        encoder = FakeEncoder()
        encoder_factory_calls: list[dict[str, object]] = []

        def encoder_factory(*_args, **kwargs):
            encoder_factory_calls.append(dict(kwargs))
            return encoder

        def fake_search(
            selected_database,
            *,
            contract,
            encoder,
            query,
            top_k,
        ):
            self.assertEqual(Path(selected_database), database)
            self.assertEqual(Path(contract), contract_path)
            self.assertIsInstance(encoder, FakeEncoder)
            digest = hashlib.sha256(database.read_bytes()).hexdigest()
            return {
                "build_id": contract_document["build_id"],
                "model_key": contract_document["model"]["model_key"],
                "query_text_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
                "database_sha256_before": digest,
                "database_sha256_after": digest,
                "results": [
                    {
                        "rank": 1,
                        "clip_id": "current-clip",
                        "attempt_id": "current-attempt",
                        "segment_index": 0,
                        "similarity": 0.875,
                    }
                ][:top_k],
            }

        contract_document = contract
        service = DesktopBridgeService(
            config,
            encoder_factory=encoder_factory,
            search_function=fake_search,
            # This fixture deliberately edits descriptive rows after the
            # accepted-build helper runs so hydration can be asserted.  The
            # production validator itself is covered by retrieval tests; keep
            # this service test focused on the facade's immutable joins.
            library_validator=lambda _connection, _contract: None,
        )
        return service, database, media, encoder, encoder_factory_calls

    @staticmethod
    def _command_option(command: object, name: str) -> Path:
        values = [str(value) for value in command]  # type: ignore[arg-type]
        index = values.index(name)
        return Path(values[index + 1])

    def test_v2_contract_duplicate_key_uses_the_canonical_strict_loader(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, database, _media, _encoder, _calls = self.make_service(root)
            try:
                service.config.contract.write_bytes(
                    b'{"format":"native-video-retrieval-contract-2",'
                    b'"format":"native-video-retrieval-contract-2"}'
                )
                with self.assertRaises(BridgeError) as caught:
                    service._load_contract()
                self.assertEqual(caught.exception.code, "contract_mismatch")
                self.assertTrue(database.is_file())
            finally:
                service.close()

    def _write_fake_v2_artifacts(
        self,
        service: DesktopBridgeService,
        database: Path,
        command: object,
        review_mode: str,
    ) -> None:
        """Publish a contract-valid synthetic v2 candidate for bridge tests.

        The real v2 builder is covered by ``test_native_video_retrieval_v2``;
        this helper keeps bridge tests deterministic while exercising the
        exact candidate/inspect/promotion commit point.
        """

        output = self._command_option(command, "--output-database")
        contract_path = self._command_option(command, "--output-contract")
        summary_path = self._command_option(command, "--output-json")
        shutil.copyfile(database, output)
        with closing(sqlite3.connect(output)) as connection:
            connection.row_factory = sqlite3.Row
            build = connection.execute(
                "SELECT * FROM native_video_retrieval_builds"
            ).fetchone()
            model = connection.execute(
                "SELECT * FROM native_video_retrieval_models"
            ).fetchone()
            chunk = connection.execute(
                """
                SELECT c.*,e.segment_index AS retrieval_segment_index
                FROM native_video_chunks c
                JOIN native_video_segment_embeddings e
                  ON e.clip_id=c.clip_id AND e.attempt_id=c.attempt_id
                 AND e.segment_index=0
                WHERE e.build_id=?
                ORDER BY c.chunk_id LIMIT 1
                """,
                (build["build_id"],),
            ).fetchone()
            if build is None or model is None or chunk is None:
                raise AssertionError("synthetic accepted fixture is incomplete")
            base_sha = str(build["source_database_sha256_before"])
            build_metadata = {
                "status": "accepted",
                "source_database_sha256_before": str(build["source_database_sha256_before"]),
                "source_database_sha256_after": str(build["source_database_sha256_after"]),
                "base_content_sha256_before": str(build["base_content_sha256_before"]),
                "base_content_sha256_after": str(build["base_content_sha256_after"]),
                "model_run_count_before": int(build["model_run_count_before"]),
                "model_run_count_after": int(build["model_run_count_after"]),
                "parsed_outputs_sha256_before": str(build["parsed_outputs_sha256_before"]),
                "parsed_outputs_sha256_after": str(build["parsed_outputs_sha256_after"]),
                "expected_segment_count": int(build["expected_segment_count"]),
                "embedded_segment_count": int(build["embedded_segment_count"]),
                "failed_segment_count": int(build["failed_segment_count"]),
                "validation": json.loads(build["validation_json"]),
            }
            required_roles = ["generator"] if review_mode == "fast" else [
                "generator",
                "blind_reviewer",
            ]
            run_ids = {
                "generator": str(chunk["generator_run_id"]),
            }
            role_models = {}
            for role, column in (("generator", "generator_run_id"), ("blind_reviewer", "reviewer_run_id")):
                if role not in required_roles:
                    continue
                run = connection.execute(
                    "SELECT model_id,model_revision FROM native_video_runs WHERE run_id=?",
                    (chunk[column],),
                ).fetchone()
                if run is None:
                    raise AssertionError(f"missing synthetic {role} run")
                if role == "blind_reviewer":
                    run_ids[role] = str(chunk[column])
                role_models[role] = {
                    "model_id": str(run["model_id"]),
                    "model_revision": str(run["model_revision"]),
                }
            coverage = {
                "required_segment_count": 1,
                "completed_segment_count": 1,
                "segments": [
                    {
                        "clip_id": str(chunk["clip_id"]),
                        "attempt_id": str(chunk["attempt_id"]),
                        "segment_index": int(chunk["retrieval_segment_index"]),
                        "required_roles": required_roles,
                        "completed_roles": list(required_roles),
                        "run_ids": run_ids,
                        "role_models": role_models,
                        "conflict_count": 0,
                        "adjudication_reasons": [],
                        "adjudicator_required": False,
                        "auto_edit_eligible": review_mode != "fast",
                        "semantic_status": "unverified" if review_mode == "fast" else "machine_reviewed",
                        "editing_status": "index_limited" if review_mode == "fast" else "index_ready",
                    }
                ],
            }
            model_contract = json.loads(model["contract_json"])
            contract = build_retrieval_v2_contract_document(
                base_database_sha256=base_sha,
                database_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                build_id=str(build["build_id"]),
                review_mode=review_mode,
                model_contract=model_contract,
                coverage=coverage,
                build=build_metadata,
                capabilities={
                    "candidate_search": True,
                    "auto_edit": review_mode != "fast",
                    "frozen_retrieval_v1_compatible": False,
                    "index_status": "index_limited" if review_mode == "fast" else "index_ready",
                },
            )
        contract_path.write_text(
            json.dumps(contract, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        summary_path.write_text(
            json.dumps(
                {
                    "artifact": "NATIVE_VIDEO_RETRIEVAL_V2_BUILD",
                    "format": contract["format"],
                    "review_mode": review_mode,
                    "v2_accepted": True,
                    "production_accepted": True,
                    "build_id": contract["build_id"],
                    "database": str(output),
                    "database_sha256": contract["database_sha256"],
                    "retrieval_contract": str(contract_path),
                    "retrieval_contract_sha256": contract["retrieval_contract_sha256"],
                    "retrieval_contract_file_sha256": hashlib.sha256(contract_path.read_bytes()).hexdigest(),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def test_search_hydrates_result_reuses_encoder_and_keeps_database_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, database, _media, encoder, factory_calls = self.make_service(root)
            before = database.read_bytes()
            query = "  雪山上的滑雪者\nwide shot  "
            try:
                first = service.dispatch(
                    "retrieval.search",
                    {"query": query, "top_k": 1},
                )
                second = service.dispatch(
                    "retrieval.search",
                    {"query": "snowy mountain", "top_k": 1},
                )
                result = first["results"][0]
                self.assertEqual(first["result_count"], 1)
                self.assertEqual(result["file_name"], "current-clip.mp4")
                self.assertEqual(result["relative_path"], "current-clip.mp4")
                self.assertEqual((result["start_seconds"], result["end_seconds"]), (0.0, 1.0))
                self.assertEqual(result["summary"], "semantic_label=mountain; semantic_label=snow")
                self.assertEqual(result["candidate_description"], "A skier crosses a snowy mountain.")
                self.assertEqual(len(result["stable_facts"]), 2)
                self.assertEqual(result["semantic_status"], "machine_reviewed")
                self.assertEqual(result["editing_status"], "index_ready")
                self.assertEqual(result["conflicts"], [])
                self.assertEqual(result["tags"], ["wide shot"])
                self.assertEqual(result["media_state"], "ready")
                self.assertAlmostEqual(result["similarity"], 0.875)
                # Query identity belongs to the frozen core receipt, but the
                # desktop DTO intentionally does not expose or persist it.
                self.assertNotIn("query_text_sha256", first)
                self.assertEqual(second["result_count"], 1)
                self.assertEqual(len(factory_calls), 1, "encoder must be reused for the session")
                self.assertEqual(database.read_bytes(), before)
                self.assertFalse(
                    any(Path(str(database) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
                )
                self.assertNotIn(query.strip().encode("utf-8"), database.read_bytes())
            finally:
                service.close()
            self.assertTrue(encoder.closed)

    def test_v2_search_uses_per_segment_contract_status_not_clip_level_index_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, database, _media, _encoder, _calls = self.make_service(root)
            try:
                frozen = json.loads(service.config.contract.read_text(encoding="utf-8"))
                digest = hashlib.sha256(database.read_bytes()).hexdigest()
                segment = {
                    "clip_id": "current-clip",
                    "attempt_id": "current-attempt",
                    "segment_index": 0,
                    "required_roles": ["generator", "blind_reviewer", "adjudicator"],
                    "completed_roles": ["generator", "blind_reviewer", "adjudicator"],
                    "run_ids": {
                        "generator": "generator-run",
                        "blind_reviewer": "reviewer-run",
                        "adjudicator": "adjudicator-run",
                    },
                    "role_models": {
                        "generator": {"model_id": "fixture/generator", "model_revision": "g1"},
                        "blind_reviewer": {"model_id": "fixture/reviewer", "model_revision": "r1"},
                        "adjudicator": {"model_id": "fixture/reviewer", "model_revision": "r1"},
                    },
                    "conflict_count": 0,
                    "adjudication_reasons": [
                        "report_completeness",
                        "structured_list_asymmetry",
                    ],
                    "adjudicator_required": True,
                    "auto_edit_eligible": False,
                    "semantic_status": "unverified",
                    "editing_status": "index_limited",
                }
                v2 = build_retrieval_v2_contract_document(
                    base_database_sha256=digest,
                    database_sha256=digest,
                    build_id=frozen["build_id"],
                    review_mode="conflict_review",
                    model_contract=frozen["model"],
                    coverage={
                        "required_segment_count": 1,
                        "completed_segment_count": 1,
                        "segments": [segment],
                    },
                    build={
                        "status": "accepted",
                        "source_database_sha256_before": digest,
                        "source_database_sha256_after": digest,
                        "base_content_sha256_before": "c" * 64,
                        "base_content_sha256_after": "c" * 64,
                        "model_run_count_before": 3,
                        "model_run_count_after": 3,
                        "parsed_outputs_sha256_before": "d" * 64,
                        "parsed_outputs_sha256_after": "d" * 64,
                        "expected_segment_count": 1,
                        "embedded_segment_count": 1,
                        "failed_segment_count": 0,
                        "validation": {},
                    },
                    capabilities={
                        "candidate_search": True,
                        "auto_edit": False,
                        "frozen_retrieval_v1_compatible": False,
                        "index_status": "index_limited",
                    },
                )
                service.config.contract.write_text(
                    json.dumps(v2, ensure_ascii=False, sort_keys=True),
                    encoding="utf-8",
                )

                result = service.dispatch(
                    "retrieval.search",
                    {"query": "buildings and roads", "top_k": 1},
                )["results"][0]
                self.assertEqual(result["semantic_status"], "unverified")
                self.assertEqual(result["editing_status"], "index_limited")
                self.assertFalse(result["auto_edit_eligible"])
                self.assertEqual(
                    result["adjudication_reasons"],
                    ["report_completeness", "structured_list_asymmetry"],
                )
                self.assertEqual(result["conflicts"], [])
            finally:
                service.close()

    def test_media_resolve_verifies_identity_content_and_rejects_path_escape(self) -> None:
        identity = {
            "clip_id": "current-clip",
            "attempt_id": "current-attempt",
            "segment_index": 0,
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, _database, media, _encoder, _calls = self.make_service(root)
            try:
                resolved = service.dispatch("media.resolve", identity)
                self.assertEqual(Path(resolved["path"]), media.resolve())
                self.assertEqual((resolved["start_seconds"], resolved["end_seconds"]), (0.0, 1.0))
                media.write_bytes(b"changed")
                with self.assertRaises(BridgeError) as caught:
                    service.dispatch("media.resolve", identity)
                self.assertEqual(caught.exception.code, "media_changed")
            finally:
                service.close()

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, _database, _media, _encoder, _calls = self.make_service(
                root,
                relative_path="../escaped.mp4",
            )
            try:
                with self.assertRaises(BridgeError) as caught:
                    service.dispatch("media.resolve", identity)
                self.assertEqual(caught.exception.code, "media_path_unsafe")
            finally:
                service.close()

    def test_dispatch_rejects_hello_params_and_unrelated_product_functions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            service, _database, _media, _encoder, _calls = self.make_service(Path(temp))
            try:
                with self.assertRaises(BridgeError) as caught:
                    service.dispatch("system.hello", {"unexpected": True})
                self.assertEqual(caught.exception.code, "params_invalid")
                for method in (
                    "reviews.list",
                    "acceptance.run",
                    "delivery.build",
                    "admin.settings",
                ):
                    with self.subTest(method=method), self.assertRaises(BridgeError) as caught:
                        service.dispatch(method, {})
                    self.assertEqual(caught.exception.code, "method_unknown")
            finally:
                service.close()

    def test_instance_lock_rejects_a_second_service_for_the_same_data_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            service, _database, _media, _encoder, _calls = self.make_service(Path(temp))
            try:
                with self.assertRaises(BridgeError) as caught:
                    DesktopBridgeService(
                        service.config,
                        library_validator=lambda _connection, _contract: None,
                    )
                self.assertEqual(caught.exception.code, "app_already_running")
            finally:
                service.close()

    def test_close_uses_bounded_waits_for_worker_and_gpu_lane(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            service, _database, _media, encoder, _calls = self.make_service(Path(temp))
            busy_thread = FakeBusyThread()
            timed_lock = FakeTimedLock()
            fake_child = object()
            terminated: list[object] = []
            service._analysis_thread = busy_thread
            service._active_child = fake_child
            service._analysis_operation_id = None
            service._gpu_lock = timed_lock
            service._encoder = encoder
            service._terminate_process_tree = terminated.append

            service.close()

            self.assertEqual(busy_thread.join_timeouts, [5, 2])
            self.assertEqual(timed_lock.acquire_timeouts, [2])
            self.assertEqual(timed_lock.release_count, 1)
            self.assertEqual(terminated, [fake_child])
            self.assertTrue(encoder.closed)
            self.assertTrue(service._closed)

    def test_analysis_promotion_accepts_path_candidate_and_writes_hashed_manifest(self) -> None:
        """Exercise the locked promotion point without running model children."""

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, database, _media, _encoder, _calls = self.make_service(root)
            media_root = root / "promotion-media"
            media_root.mkdir()
            (media_root / "candidate.mp4").write_bytes(b"promotion-fixture")
            database_before = database.read_bytes()

            def option(command: object, name: str) -> Path:
                values = [str(value) for value in command]  # type: ignore[arg-type]
                index = values.index(name)
                return Path(values[index + 1])

            stages: list[str] = []

            def fake_run_child(
                command,
                *,
                operation_id,
                stage,
                message,
                completed,
                total,
            ) -> None:
                del operation_id, message, completed, total
                stages.append(stage)
                if stage == "semantic_analysis":
                    self.assertIn("-LegacyFull", command)
                    self.assertNotIn("-ReviewMode", command)
                    option(command, "-OutputDatabase").write_bytes(b"v8")
                    return
                if stage == "editing_index":
                    shutil.copyfile(database, option(command, "--output-database"))
                    option(command, "--output-json").write_text(
                        '{"acceptance_passed":true}\n', encoding="utf-8"
                    )
                    return
                if stage == "retrieval_index":
                    shutil.copyfile(database, option(command, "--output-database"))
                    shutil.copyfile(
                        service.config.contract,
                        option(command, "--output-contract"),
                    )
                    option(command, "--output-json").write_text(
                        '{"production_accepted":true}\n', encoding="utf-8"
                    )
                    return
                raise AssertionError(f"unexpected stage: {stage}")

            events: list[dict[str, object]] = []
            service.set_event_sink(events.append)
            service._run_child = fake_run_child  # type: ignore[method-assign]
            try:
                started = service.start_analysis(str(media_root))
                self.assertEqual(started["state"], "started")
                thread = service._analysis_thread
                self.assertIsNotNone(thread)
                assert thread is not None
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(
                    stages,
                    ["semantic_analysis", "editing_index", "retrieval_index"],
                )
                completed_events = [
                    event
                    for event in events
                    if event.get("event") == "analysis.completed"
                ]
                self.assertEqual(len(completed_events), 1)

                active_path = service.config.data_root / "active-library.json"
                self.assertTrue(active_path.is_file())
                active = json.loads(active_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    set(active),
                    {
                        "artifact",
                        "schema_version",
                        "generation_id",
                        "media_root",
                        "database",
                        "contract",
                        "database_sha256",
                        "contract_file_sha256",
                        "build_id",
                        "model_id",
                    },
                )
                self.assertEqual(active["artifact"], "NATIVE_VIDEO_SEMANTIC_ACTIVE_LIBRARY")
                promoted_database = Path(active["database"])
                promoted_contract = Path(active["contract"])
                self.assertTrue(promoted_database.is_file())
                self.assertTrue(promoted_contract.is_file())
                self.assertEqual(
                    promoted_database.parent.parent.parent.parent.parent,
                    service.config.data_root.resolve(),
                )
                self.assertEqual(
                    active["database_sha256"],
                    hashlib.sha256(promoted_database.read_bytes()).hexdigest(),
                )
                self.assertEqual(
                    active["contract_file_sha256"],
                    hashlib.sha256(promoted_contract.read_bytes()).hexdigest(),
                )
                self.assertEqual(
                    service._library.database,
                    promoted_database.resolve(),
                )
                self.assertEqual(
                    service._library.contract,
                    promoted_contract.resolve(),
                )
                self.assertEqual(database.read_bytes(), database_before)
            finally:
                service.close()

    def test_selectable_review_mode_promotes_independent_v2_without_touching_v1(self) -> None:
        """Selectable modes use the additive v2 candidate-promotion path."""

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service, database, _media, _encoder, _calls = self.make_service(root)
            media_root = root / "limited-media"
            media_root.mkdir()
            (media_root / "candidate.mp4").write_bytes(b"limited-fixture")
            stages: list[str] = []

            def option(command: object, name: str) -> Path:
                values = [str(value) for value in command]  # type: ignore[arg-type]
                index = values.index(name)
                return Path(values[index + 1])

            def fake_run_child(
                command,
                *,
                operation_id,
                stage,
                message,
                completed,
                total,
            ) -> None:
                del operation_id, message, completed, total
                stages.append(stage)
                if stage == "semantic_analysis":
                    option(command, "-OutputDatabase").write_bytes(b"v8")
                    return
                if stage == "editing_index":
                    shutil.copyfile(database, option(command, "--output-database"))
                    option(command, "--output-json").write_text(
                        '{"acceptance_passed":true}\n', encoding="utf-8"
                    )
                    return
                if stage == "retrieval_index":
                    self.assertIn("build_native_video_retrieval_v2.py", str(command))
                    self.assertIn("--review-mode", command)
                    self.assertEqual(
                        command[command.index("--review-mode") + 1], "standard"
                    )
                    self._write_fake_v2_artifacts(
                        service, database, command, "standard"
                    )
                    return
                raise AssertionError(f"unexpected stage: {stage}")

            events: list[dict[str, object]] = []
            service.set_event_sink(events.append)
            service._run_child = fake_run_child  # type: ignore[method-assign]
            active_path = service.config.data_root / "active-library.json"
            self.assertFalse(active_path.exists())
            try:
                started = service.start_analysis(
                    str(media_root),
                    review_mode="standard",
                )
                self.assertEqual(started["review_mode"], "standard")
                thread = service._analysis_thread
                self.assertIsNotNone(thread)
                assert thread is not None
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(
                    stages,
                    ["semantic_analysis", "editing_index", "retrieval_index"],
                )
                completed_events = [
                    event for event in events if event.get("event") == "analysis.completed"
                ]
                failed_events = [
                    event for event in events if event.get("event") == "analysis.failed"
                ]
                self.assertEqual(len(completed_events), 1)
                self.assertEqual(failed_events, [])
                data = completed_events[0]["data"]
                self.assertIsInstance(data, dict)
                assert isinstance(data, dict)
                self.assertEqual(data["stage"], "ready")
                self.assertEqual(data["review_mode"], "standard")
                self.assertTrue(data["library_published"])
                self.assertEqual(data["library"]["retrieval_format"], "native-video-retrieval-contract-2")
                self.assertTrue(active_path.exists())
                self.assertNotEqual(service._library.database, database.resolve())
            finally:
                service.close()

    def test_each_selectable_mode_promotes_v2_and_keeps_v1_unchanged(self) -> None:
        """Exercise all selectable modes through the v2 promotion point."""

        for review_mode in ("fast", "standard", "conflict_review"):
            with self.subTest(review_mode=review_mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                service, database, _media, _encoder, _calls = self.make_service(root)
                database_before = database.read_bytes()
                media_root = root / "limited-media"
                media_root.mkdir()
                (media_root / "candidate.mp4").write_bytes(b"limited-fixture")
                stages: list[str] = []

                def option(command: object, name: str) -> Path:
                    values = [str(value) for value in command]  # type: ignore[arg-type]
                    index = values.index(name)
                    return Path(values[index + 1])

                def fake_run_child(
                    command,
                    *,
                    operation_id,
                    stage,
                    message,
                    completed,
                    total,
                ) -> None:
                    del operation_id, message, completed, total
                    stages.append(stage)
                    if stage == "semantic_analysis":
                        self.assertIn("-ReviewMode", command)
                        self.assertEqual(
                            command[command.index("-ReviewMode") + 1],
                            review_mode,
                        )
                        option(command, "-OutputDatabase").write_bytes(b"v8")
                        return
                    if stage == "editing_index":
                        shutil.copyfile(database, option(command, "--output-database"))
                        option(command, "--output-json").write_text(
                            '{"acceptance_passed":true}\n',
                            encoding="utf-8",
                        )
                        return
                    if stage == "retrieval_index":
                        self.assertIn("build_native_video_retrieval_v2.py", str(command))
                        self.assertIn("--review-mode", command)
                        self.assertEqual(
                            command[command.index("--review-mode") + 1],
                            review_mode,
                        )
                        self._write_fake_v2_artifacts(
                            service, database, command, review_mode
                        )
                        return
                    raise AssertionError(f"unexpected stage: {stage}")

                events: list[dict[str, object]] = []
                service.set_event_sink(events.append)
                service._run_child = fake_run_child  # type: ignore[method-assign]
                try:
                    started = service.start_analysis(
                        str(media_root),
                        review_mode=review_mode,
                    )
                    self.assertEqual(started["review_mode"], review_mode)
                    thread = service._analysis_thread
                    self.assertIsNotNone(thread)
                    assert thread is not None
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(
                        stages,
                        ["semantic_analysis", "editing_index", "retrieval_index"],
                    )

                    completed_events = [
                        event
                        for event in events
                        if event.get("event") == "analysis.completed"
                    ]
                    self.assertEqual(len(completed_events), 1)
                    data = completed_events[0]["data"]
                    self.assertIsInstance(data, dict)
                    assert isinstance(data, dict)
                    self.assertEqual(data["review_mode"], review_mode)
                    self.assertTrue(data["library_published"])
                    self.assertEqual(
                        data["library"]["retrieval_format"],
                        "native-video-retrieval-contract-2",
                    )

                    self.assertTrue(
                        (service.config.data_root / "active-library.json").is_file()
                    )
                    self.assertEqual(database.read_bytes(), database_before)
                    self.assertNotEqual(service._library.database, database.resolve())
                finally:
                    service.close()


if __name__ == "__main__":
    unittest.main()
