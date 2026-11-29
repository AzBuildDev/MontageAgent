"""Stage A2 tests for the montage-engine MCP server (scripts.montage_engine_mcp).

Coverage required by the Stage A2 acceptance:
* import/startup from a non-cwd directory without PYTHONPATH (``__file__``-based
  sys.path bootstrap);
* real MCP stdio ``initialize`` + ``tools/list`` with the exact 47-tool closed
  set and closed (``additionalProperties=false``) flat input schemas;
* real ``montage_capabilities`` tool call;
* fixed workspace/run-root injection that cannot be overridden;
* closed bridge-command mapping via an injected fake bridge seam;
* governance / arbitrary passthrough entrypoints are never exposed;
* NaN/Inf/boolean durations are rejected before any bridge call;
* symlink / outside-workspace configuration is rejected;
* failures never leak tracebacks or exception text; logs carry no values;
* importing the module has no side effects (no run-root, no cache, no DB).

Only temporary directories and fakes are used; live Resolve is never touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
CODE_ROOT = TESTS_DIR.parent
SCRIPT_PATH = CODE_ROOT / "scripts" / "montage_engine_mcp.py"

sys.path.insert(0, str(CODE_ROOT))
import scripts.montage_engine_mcp as engine  # noqa: E402
from scripts.phase17_contracts import build_reference_mechanical_analysis  # noqa: E402

try:
    from mcp import ClientSession, McpError, StdioServerParameters  # noqa: F401
    from mcp.client.stdio import stdio_client  # noqa: F401

    HAS_MCP_CLIENT = True
except ImportError:  # pragma: no cover - environment without the mcp package
    HAS_MCP_CLIENT = False

_FORBIDDEN_TOOL_NAMES = ("approve", "revoke", "checkpoint", "create_artifact_run", "create_artifact")


class FakeBridge:
    """Fake canonical bridge seam: records requests, returns canned envelopes."""

    RUN_ID_RE = re.compile(r"^run-[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    ANALYSIS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

    def __init__(self, response: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.calls = 0
        self._response = response
        self._error = error

    def handle_line(self, line: str) -> str:
        self.calls += 1
        request = json.loads(line)
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        if self._response is not None:
            return json.dumps(self._response, sort_keys=True, separators=(",", ":"))
        return json.dumps(
            {"ok": True, "result": {"received": request}, "error": None},
            sort_keys=True,
            separators=(",", ":"),
        )


@contextlib.contextmanager
def _fake_bridge(bridge: FakeBridge):
    with mock.patch.object(engine, "_bridge", bridge):
        yield bridge


def _temp_config():
    tmp = tempfile.TemporaryDirectory(prefix="montage-engine-test-")
    workspace = Path(tmp.name)
    return tmp, engine.MontageConfig(workspace_root=workspace, run_root=workspace / ".runs")


def _server_env(workspace: Path, run_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["MONTAGE_AGENT_WORKSPACE"] = str(workspace)
    env["MONTAGE_AGENT_RUN_ROOT"] = str(run_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_script(workspace: Path, run_root: Path, cwd: Path, *, stdin: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=str(cwd),
        env=_server_env(workspace, run_root),
        stdin=subprocess.DEVNULL if stdin is None else stdin,
        capture_output=True,
        timeout=60,
        check=False,
    )


@contextlib.asynccontextmanager
async def _mcp_session(workspace: Path, run_root: Path, cwd: Path):
    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(SCRIPT_PATH)],
        env=_server_env(workspace, run_root),
        cwd=str(cwd),
    )
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def _call(session, name: str, arguments: dict[str, Any]):
    return asyncio.run(session.call_tool(name, arguments))


def _tool_text(result: Any) -> str:
    texts = [item.text for item in result.content if getattr(item, "type", None) == "text"]
    if not texts:
        return json.dumps(result.model_dump() if hasattr(result, "model_dump") else result)
    return "\n".join(texts)


def _call_tool_via_manager(server, name: str, arguments: dict[str, Any]):
    return asyncio.run(server._tool_manager.call_tool(name, arguments))


def _call_tool_fn(server, name: str, **kwargs: Any):
    tool = server._tool_manager.get_tool(name)
    return tool.fn(**kwargs)


class ImportAndStartupTests(unittest.TestCase):
    def test_import_from_non_cwd_without_pythonpath_no_side_effects(self):
        with tempfile.TemporaryDirectory(prefix="montage-cwd-") as cwd_tmp, tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            cwd = Path(cwd_tmp)
            workspace = Path(ws_tmp)
            run_root = workspace / ".runs"
            before = {p.name for p in workspace.iterdir()}
            proc = _run_script(workspace, run_root, cwd)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode())
            self.assertEqual(proc.stdout, b"")
            stderr = proc.stderr.decode()
            self.assertNotIn("Traceback", stderr)
            self.assertNotIn("ModuleNotFoundError", stderr)
            after = {p.name for p in workspace.iterdir()}
            self.assertEqual(after, before, "import/startup must not create files in the workspace")
            self.assertFalse(run_root.exists(), "startup must not create the run root")

    def test_import_only_via_importlib_no_server_no_side_effects(self):
        with tempfile.TemporaryDirectory(prefix="montage-cwd-") as cwd_tmp, tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            cwd = Path(cwd_tmp)
            workspace = Path(ws_tmp)
            run_root = workspace / ".runs"
            env = _server_env(workspace, run_root)
            code = (
                "import importlib.util, sys\n"
                "spec = importlib.util.spec_from_file_location('montage_engine_import_test', sys.argv[1])\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "sys.modules['montage_engine_import_test'] = mod\n"
                "spec.loader.exec_module(mod)\n"
                "print('imported', len(mod.EXPOSED_TOOLS))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code, str(SCRIPT_PATH)],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode())
            self.assertIn(b"imported 53", proc.stdout)
            self.assertFalse(run_root.exists())
            self.assertEqual([p.name for p in workspace.iterdir()], [])

    def test_missing_env_is_config_error_exit_2(self):
        with tempfile.TemporaryDirectory(prefix="montage-cwd-") as cwd_tmp:
            env = _server_env(Path(cwd_tmp), Path(cwd_tmp) / ".runs")
            env.pop("MONTAGE_AGENT_WORKSPACE")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH)],
                cwd=cwd_tmp,
                env=env,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn(b"MONTAGE_AGENT_WORKSPACE", proc.stderr)
            self.assertNotIn(b"Traceback", proc.stderr)


@unittest.skipUnless(HAS_MCP_CLIENT, "mcp client package is unavailable")
class McpProtocolTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="montage-ws-")
        self._cwd_tmp = tempfile.TemporaryDirectory(prefix="montage-cwd-")
        self.workspace = Path(self._tmp.name)
        self.run_root = self.workspace / ".runs"

    def tearDown(self):
        self._cwd_tmp.cleanup()
        self._tmp.cleanup()

    def _session(self):
        return _mcp_session(self.workspace, self.run_root, Path(self._cwd_tmp.name))

    def test_app_cold_start_gate_matches_the_entire_public_directory(self):
        import re
        swift = (Path(__file__).resolve().parents[1] / 'macos/MontageAgent/Sources/MontageAgent/ClaudeSessionClient.swift').read_text()
        gate = swift.split('enum ClaudeMCPReadiness {', 1)[1].split('static func validateInitialization', 1)[0]
        names = set(re.findall(r'"mcp__montage-engine__(montage_[a-z0-9_]+)"', gate))
        self.assertEqual(names, set(engine.EXPOSED_TOOLS))

    def test_initialize_and_tools_list_exact_closed_set(self):
        async def run():
            async with self._session() as session:
                tools = (await session.list_tools()).tools
                return tools

        tools = asyncio.run(run())
        names = sorted(tool.name for tool in tools)
        self.assertEqual(len(names), 53)
        self.assertEqual(names, sorted(engine.EXPOSED_TOOLS))
        self.assertEqual(set(names), set(engine._BRIDGE_COMMANDS))
        for forbidden in _FORBIDDEN_TOOL_NAMES:
            self.assertNotIn(forbidden, names)
        for name, tool in zip(names, sorted(tools, key=lambda t: t.name)):
            schema = tool.inputSchema
            self.assertIsInstance(schema, dict, name)
            self.assertEqual(schema.get("type"), "object", name)
            self.assertIs(schema.get("additionalProperties"), False, f"{name} schema must be closed")
            properties = schema.get("properties", {})
            self.assertNotIn("params", properties, f"{name} must use flat explicit params")
            self.assertNotIn("workspace_root", properties, f"{name} must not accept workspace_root")
            self.assertNotIn("run_root", properties, f"{name} must not accept run_root")
            self.assertNotIn("$defs", schema, f"{name} must not embed nested models")
            for prop_name, prop in properties.items():
                self.assertTrue(
                    "type" in prop or "anyOf" in prop or "items" in prop,
                    f"{name}.{prop_name} must be typed",
                )
            for required in schema.get("required", []):
                self.assertIn(required, properties, f"{name} required field not declared")

    def test_capabilities_real_tool_call(self):
        async def run():
            async with self._session() as session:
                return await session.call_tool("montage_capabilities", {})

        result = asyncio.run(run())
        self.assertFalse(result.isError)
        payload = json.loads(_tool_text(result))
        self.assertTrue(payload["ok"], payload)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["result"]["commands"], sorted(engine.EXPOSED_TOOLS))
        serialized = json.dumps(payload)
        for forbidden in _FORBIDDEN_TOOL_NAMES:
            self.assertNotIn(forbidden, serialized)
        engine_block = payload["result"]["engine"]
        self.assertEqual(engine_block["server"], engine.SERVER_NAME)
        self.assertEqual(engine_block["workspace_root"], str(self.workspace.resolve()))
        self.assertEqual(engine_block["run_root"], str(self.run_root.resolve()))
        self.assertEqual(engine_block["tools"], sorted(engine.EXPOSED_TOOLS))
        self.assertIs(engine_block["governance_exposed"], False)
        self.assertIs(engine_block["shell_passthrough"], False)

    def test_extra_arguments_rejected_over_protocol_no_bridge_side_effects(self):
        async def run():
            outcomes = {}
            async with self._session() as session:
                for label, arguments in (
                    ("workspace_root", {"workspace_root": "/evil/workspace"}),
                    ("run_root", {"run_root": "/evil/runs"}),
                    ("command", {"command": "list_runs"}),
                    ("arbitrary", {"extra": 1, "nested": {"a": 1}}),
                    ("all", {"workspace_root": "/evil/workspace", "run_root": "/evil/runs", "command": "list_runs", "extra": 1}),
                ):
                    try:
                        result = await session.call_tool("montage_list_runs", arguments)
                        outcomes[label] = "rejected" if result.isError else "accepted"
                    except Exception:
                        outcomes[label] = "rejected"
            return outcomes

        outcomes = asyncio.run(run())
        for label in ("workspace_root", "run_root", "command", "arbitrary", "all"):
            self.assertEqual(outcomes[label], "rejected", f"extra {label} must be rejected")
        self.assertFalse(self.run_root.exists(), "rejected calls must not touch the bridge / run root")

    def test_governance_and_arbitrary_entrypoints_rejected(self):
        async def run():
            outcomes = {}
            async with self._session() as session:
                for name in _FORBIDDEN_TOOL_NAMES + ("shell", "run_command", "arbitrary_command"):
                    try:
                        result = await session.call_tool(name, {})
                        outcomes[name] = "rejected" if result.isError else "accepted"
                    except Exception:
                        outcomes[name] = "rejected"
            return outcomes

        outcomes = asyncio.run(run())
        for name in _FORBIDDEN_TOOL_NAMES + ("shell", "run_command", "arbitrary_command"):
            self.assertEqual(outcomes[name], "rejected", f"{name} must be rejected")

    def test_commit_tool_schema_closed_flat_and_exact_two_params(self):
        async def run():
            async with self._session() as session:
                tools = (await session.list_tools()).tools
                return next(tool for tool in tools if tool.name == "montage_commit_reference_frame_review")

        tool = asyncio.run(run())
        schema = tool.inputSchema
        self.assertIsInstance(schema, dict)
        self.assertEqual(schema.get("type"), "object")
        self.assertIs(schema.get("additionalProperties"), False)
        self.assertEqual(set(schema.get("properties", {})), {"mechanical_analysis_path", "interpretations_json"})
        self.assertEqual(set(schema.get("required", [])), {"mechanical_analysis_path", "interpretations_json"})
        self.assertNotIn("$defs", schema)
        self.assertNotIn("params", schema.get("properties", {}))

    def test_retrieval_v2_schemas_are_closed_and_exact(self):
        expected = {
            "montage_search_local_semantic_index": {"database_path", "contract_path", "media_root", "query", "top_k"},
            "montage_inspect_retrieval_v2_delivery": {"delivery_path"},
            "montage_search_retrieval_v2": {
                "database_path", "contract_path", "query", "model_bundle_lock", "top_k"
            },
        }

        async def run():
            async with self._session() as session:
                tools = (await session.list_tools()).tools
                return {tool.name: tool for tool in tools if tool.name in expected}

        tools = asyncio.run(run())
        self.assertEqual(set(tools), set(expected))
        for name, properties in expected.items():
            schema = tools[name].inputSchema
            self.assertEqual(schema.get("type"), "object")
            self.assertIs(schema.get("additionalProperties"), False)
            self.assertEqual(set(schema.get("properties", {})), properties)
            self.assertEqual(set(schema.get("required", [])), properties)
            self.assertNotIn("encoder", schema.get("properties", {}))
            self.assertNotIn("test_only", schema.get("properties", {}))
            self.assertNotIn("editing_authorized", schema.get("properties", {}))
            self.assertNotIn("run_id", schema.get("properties", {}))
            self.assertNotIn("run_root", schema.get("properties", {}))
            for prop_name in properties:
                prop = schema["properties"][prop_name]
                self.assertTrue("type" in prop or "anyOf" in prop, f"{name}.{prop_name} must be typed")

    def test_commit_tool_extra_arguments_rejected_over_protocol_no_bridge_touch(self):
        async def run():
            outcomes = {}
            async with self._session() as session:
                base = {"mechanical_analysis_path": "/tmp/mechanical.json", "interpretations_json": "[]"}
                for label, arguments in (
                    ("reviewer", {**base, "reviewer": "forged_agent"}),
                    ("output_path", {**base, "output_path": "/tmp/forged-output.json"}),
                    ("workspace_root", {**base, "workspace_root": "/evil/workspace"}),
                    ("run_root", {**base, "run_root": "/evil/runs"}),
                    ("command", {**base, "command": "list_runs"}),
                    ("extra", {**base, "extra": 1}),
                ):
                    try:
                        result = await session.call_tool("montage_commit_reference_frame_review", arguments)
                        outcomes[label] = "rejected" if result.isError else "accepted"
                    except Exception:
                        outcomes[label] = "rejected"
            return outcomes

        outcomes = asyncio.run(run())
        for label in ("reviewer", "output_path", "workspace_root", "run_root", "command", "extra"):
            self.assertEqual(outcomes[label], "rejected", f"extra {label} must be rejected")
        self.assertFalse(self.run_root.exists(), "rejected calls must not touch the bridge / run root")

    def test_same_prefix_fake_tools_do_not_exist(self):
        fake_names = (
            "montage_commit_reference_frame_reviewer",
            "montage_commit_reference_frame_review_extra",
            "montage_commit_reference_frame",
            "montage_commit_reference",
            "montage_commit",
        )

        async def run():
            outcomes = {}
            async with self._session() as session:
                tools = (await session.list_tools()).tools
                real = {tool.name for tool in tools}
                for name in fake_names:
                    self.assertNotIn(name, real, f"fake tool {name} must not be advertised")
                    try:
                        result = await session.call_tool(name, {})
                        outcomes[name] = "rejected" if result.isError else "accepted"
                    except Exception:
                        outcomes[name] = "rejected"
            return outcomes

        outcomes = asyncio.run(run())
        for name in fake_names:
            self.assertEqual(outcomes[name], "rejected", f"{name} must not be callable")

    def test_commit_tool_real_stdio_call_returns_canonical_receipt(self):
        container = self.run_root / ".reference-analysis" / "analysis-e2e-1"
        frames = container / "frames"
        frames.mkdir(parents=True)
        source = self.workspace / "source.mov"
        source.write_bytes(b"engine-e2e-source-bytes")
        frame1 = frames / "frame-1.jpg"
        frame1.write_bytes(b"engine-e2e-frame-bytes")
        mechanical = build_reference_mechanical_analysis(
            source,
            detected_shots=[
                {"id": "shot-1", "in_seconds": 0.0, "out_seconds": 1.0, "frames": [{"time_seconds": 0.5, "absolute_path": str(frame1)}]}
            ],
            ffprobe_receipt={"tool": "synthetic", "version": "engine-e2e"},
        )
        mechanical_path = container / "reference_mechanical_analysis.json"
        mechanical_path.write_text(json.dumps(mechanical, ensure_ascii=False), encoding="utf-8")
        interpretations = [
            {
                "shot_id": "shot-1",
                "frame_indices": [1],
                "frame_reads": [{"index": 1, "read": True, "observation": "a red kite lifts off from wet sand in frame 1"}],
                "subject": "kite",
                "action": "lifts off",
                "timing": "early beat",
                "composition": "low angle",
                "movement": "rising",
                "lighting": "overcast",
                "quality_control": "sharp",
                "editorial_use": "opening grammar",
            }
        ]

        async def run():
            async with self._session() as session:
                result = await session.call_tool(
                    "montage_commit_reference_frame_review",
                    {
                        "mechanical_analysis_path": str(mechanical_path),
                        "interpretations_json": json.dumps(interpretations, ensure_ascii=False),
                    },
                )
                return result

        result = asyncio.run(run())
        self.assertFalse(result.isError, _tool_text(result))
        payload = json.loads(_tool_text(result))
        self.assertTrue(payload["ok"], payload)
        self.assertIsNone(payload["error"])
        receipt = payload["result"]
        self.assertEqual(receipt["status"], "verified")
        self.assertEqual(receipt["understanding_status"], "visual_reviewed_strict")
        self.assertEqual(receipt["next_action"], "reference_run_ready")
        self.assertEqual(receipt["audio_status"], "audio_not_reviewed")
        self.assertEqual(receipt["shot_count"], 1)
        self.assertEqual(receipt["frame_count"], 1)
        self.assertIs(receipt["idempotent"], False)
        self.assertTrue(Path(receipt["reference_frame_review_path"]).is_file())
        self.assertTrue(Path(receipt["quality_sidecar_path"]).is_file())
        for forbidden in ("timeline", "delivery"):
            self.assertNotIn(forbidden, json.dumps(receipt))

    def test_nan_duration_rejected_before_bridge_over_protocol(self):
        async def run():
            async with self._session() as session:
                return await session.call_tool(
                    "montage_create_idea_run",
                    {
                        "profile": "story_montage",
                        "idea": "nan test",
                        "target_duration_seconds": float("nan"),
                        "inventory_path": "/tmp/inventory.json",
                    },
                )

        result = asyncio.run(run())
        if result.isError:
            # pydantic rejects the NaN literal before the tool runs (mcp >= 1.28).
            self.assertIn("target_duration_seconds", _tool_text(result))
        else:
            payload = json.loads(_tool_text(result))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "invalid_params")

    def test_bool_duration_rejected_over_protocol(self):
        async def run():
            async with self._session() as session:
                return await session.call_tool(
                    "montage_create_idea_run",
                    {
                        "profile": "story_montage",
                        "idea": "bool test",
                        "target_duration_seconds": True,
                        "inventory_path": "/tmp/inventory.json",
                    },
                )

        try:
            result = asyncio.run(run())
        except McpError:
            return
        self.assertTrue(result.isError)

    def test_bridge_error_envelope_has_no_traceback(self):
        async def run():
            async with self._session() as session:
                return await session.call_tool("montage_inspect_run", {"run_id": "run-deadbeef"})

        result = asyncio.run(run())
        text = _tool_text(result)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("File \"", text)
        payload = json.loads(text)
        self.assertFalse(payload["ok"])
        self.assertIn(payload["error"]["code"], {"bridge_error", "internal_error"})


class ConfigTests(unittest.TestCase):
    def test_valid_config_accepts_missing_and_existing_run_root(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            workspace = Path(ws_tmp)
            run_root = workspace / "missing" / ".runs"
            config = engine._config_from_env(
                {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(run_root)}
            )
            self.assertEqual(config.workspace_root, workspace.resolve())
            self.assertEqual(config.run_root, run_root.resolve())

            existing = workspace / ".runs"
            existing.mkdir()
            config = engine._config_from_env(
                {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(existing)}
            )
            self.assertEqual(config.run_root, existing.resolve())

    def test_workspace_symlink_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp, tempfile.TemporaryDirectory(prefix="montage-real-") as real_tmp:
            real = Path(real_tmp)
            link = Path(ws_tmp) / "workspace-link"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(engine.ConfigError) as ctx:
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(link), "MONTAGE_AGENT_RUN_ROOT": str(real / ".runs")}
                )
            self.assertIn("symlink", str(ctx.exception))

    def test_run_root_symlink_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp, tempfile.TemporaryDirectory(prefix="montage-out-") as out_tmp:
            workspace = Path(ws_tmp)
            outside = Path(out_tmp)
            link = workspace / "run-link"
            link.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(engine.ConfigError) as ctx:
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(link)}
                )
            self.assertIn("symlink", str(ctx.exception))

    def test_symlink_ancestor_escaping_run_root_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp, tempfile.TemporaryDirectory(prefix="montage-out-") as out_tmp:
            workspace = Path(ws_tmp)
            outside = Path(out_tmp)
            link = workspace / "escape"
            link.symlink_to(outside, target_is_directory=True)
            run_root = link / ".runs"
            with self.assertRaises(engine.ConfigError) as ctx:
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(run_root)}
                )
            self.assertIn("symlink", str(ctx.exception))

    def test_run_root_outside_workspace_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp, tempfile.TemporaryDirectory(prefix="montage-out-") as out_tmp:
            workspace = Path(ws_tmp)
            outside = Path(out_tmp) / ".runs"
            outside.mkdir()
            with self.assertRaises(engine.ConfigError):
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(outside)}
                )

    def test_run_root_regular_file_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            workspace = Path(ws_tmp)
            run_root = workspace / ".runs"
            run_root.write_text("not a dir")
            with self.assertRaises(engine.ConfigError):
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(run_root)}
                )

    def test_missing_envs_rejected(self):
        with self.assertRaises(engine.ConfigError):
            engine._config_from_env({})
        with self.assertRaises(engine.ConfigError):
            engine._config_from_env({"MONTAGE_AGENT_WORKSPACE": "/tmp"})
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            with self.assertRaises(engine.ConfigError):
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": ws_tmp, "MONTAGE_AGENT_RUN_ROOT": "/tmp"}
                )

    def test_relative_workspace_rejected(self):
        with self.assertRaises(engine.ConfigError) as ctx:
            engine._config_from_env(
                {"MONTAGE_AGENT_WORKSPACE": "relative/workspace", "MONTAGE_AGENT_RUN_ROOT": "/tmp/.runs"}
            )
        self.assertIn("absolute", str(ctx.exception))

    def test_relative_run_root_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            with self.assertRaises(engine.ConfigError) as ctx:
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": ws_tmp, "MONTAGE_AGENT_RUN_ROOT": "relative/.runs"}
                )
            self.assertIn("absolute", str(ctx.exception))

    def test_run_root_equal_to_workspace_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            workspace = Path(ws_tmp)
            with self.assertRaises(engine.ConfigError) as ctx:
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(workspace)}
                )
            self.assertIn("not equal", str(ctx.exception))

    def test_broken_symlink_ancestor_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            workspace = Path(ws_tmp)
            broken = workspace / "broken-link"
            broken.symlink_to(workspace / "does-not-exist", target_is_directory=True)
            run_root = broken / ".runs"
            with self.assertRaises(engine.ConfigError) as ctx:
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(run_root)}
                )
            self.assertIn("symlink", str(ctx.exception))

    def test_non_directory_ancestor_rejected(self):
        with tempfile.TemporaryDirectory(prefix="montage-ws-") as ws_tmp:
            workspace = Path(ws_tmp)
            regular_file = workspace / "plain-file"
            regular_file.write_text("not a directory")
            run_root = regular_file / ".runs"
            with self.assertRaises(engine.ConfigError):
                engine._config_from_env(
                    {"MONTAGE_AGENT_WORKSPACE": str(workspace), "MONTAGE_AGENT_RUN_ROOT": str(run_root)}
                )


class BridgeMappingTests(unittest.TestCase):
    def test_retrieval_agent_view_keeps_candidate_evidence_without_duplicate_results(self):
        raw = {"ok": True, "result": {"results": [{"raw_report": "duplicate"}], "warning": "recall_only"}, "error": None}
        candidate = {"asset_fields": {"retrieval_evidence": {"conflicts": [{"field": "day_night"}], "semantic_selection": {"report": {"visible_event": "coastal town"}}}}}
        bridge = FakeBridge(response=raw)
        with _fake_bridge(bridge), mock.patch("scripts.openmontage_project.project_candidates", return_value=[candidate]):
            result = _call_tool_via_manager(engine.create_server(self.config), "montage_search_retrieval_v2", self._minimal_args("montage_search_retrieval_v2"))
        self.assertNotIn("results", result["result"])
        self.assertEqual(result["result"]["mac_openmontage_candidates"], [candidate])
        self.assertEqual(result["result"]["warning"], "recall_only")
        self.assertFalse(candidate["asset_fields"]["retrieval_evidence"].get("editing_authorized", False))
        self.assertEqual(raw["result"]["results"], [{"raw_report": "duplicate"}])
        self.assertEqual(bridge.requests[0]["command"], "search_retrieval_v2")

    def test_openmontage_json_stays_string_through_real_fastmcp_argument_parser(self):
        temporary, config = _temp_config()
        self.addCleanup(temporary.cleanup)
        bridge = FakeBridge()
        documents = '{"brief":{"title":"Winter coast"},"scene_plan":{},"asset_manifest":{},"edit_decisions":{}}'
        with _fake_bridge(bridge):
            server = engine.create_server(config)
            _call_tool_via_manager(server, "montage_prepare_openmontage_edit", {"project_json": documents})
        self.assertEqual(bridge.requests[0]["command"], "prepare_openmontage_edit")
        self.assertEqual(bridge.requests[0]["params"]["project_json"], documents)
        self.assertNotIn("project_path", bridge.requests[0]["params"])

    def test_openmontage_compact_json_stays_string_and_exactly_one_input(self):
        bridge = FakeBridge()
        document = '{"reference_binding":{"mechanical_analysis_path":"/workspace/mechanical.json"},"choices":[]}'
        with _fake_bridge(bridge):
            server = engine.create_server(self.config)
            _call_tool_via_manager(server, "montage_prepare_openmontage_edit", {"reference_choices_json": document})
            for arguments in ({}, {"project_json": "{}", "reference_choices_json": document},
                              {"project_path": "/project", "reference_choices_json": document}):
                result = _call_tool_via_manager(server, "montage_prepare_openmontage_edit", arguments)
                self.assertFalse(result["ok"])
        self.assertEqual(len(bridge.requests), 1)
        self.assertEqual(bridge.requests[0]["params"]["reference_choices_json"], document)
        self.assertNotIn("project_json", bridge.requests[0]["params"])

    def test_openmontage_idea_choices_stay_string_and_do_not_mix_inputs(self):
        bridge = FakeBridge()
        document = '{"brief":{"title":"Quiet coast"},"scene_plan":{},"choices":[]}'
        with _fake_bridge(bridge):
            server = engine.create_server(self.config)
            _call_tool_via_manager(server, "montage_prepare_openmontage_edit", {"idea_choices_json": document})
            for key in ("project_json", "project_path", "reference_choices_json"):
                result = _call_tool_via_manager(server, "montage_prepare_openmontage_edit",
                    {"idea_choices_json": document, key: "/project" if key == "project_path" else "{}"})
                self.assertFalse(result["ok"])
        self.assertEqual(len(bridge.requests), 1)
        self.assertEqual(bridge.requests[0]["params"]["idea_choices_json"], document)
        self.assertNotIn("reference_choices_json", bridge.requests[0]["params"])

    def test_local_choices_remain_text_and_reject_mixed_inputs(self):
        bridge = FakeBridge()
        document = '{"database_sha256":"local","contract_sha256":"contract","choices":[]}'
        with _fake_bridge(bridge):
            server = engine.create_server(self.config)
            _call_tool_via_manager(server, "montage_prepare_openmontage_edit", {"local_idea_choices_json": document})
            for key in ("project_path", "project_json", "reference_choices_json", "idea_choices_json"):
                result = _call_tool_via_manager(server, "montage_prepare_openmontage_edit",
                    {"local_idea_choices_json": document, key: "{}"})
                self.assertFalse(result["ok"])
        self.assertEqual(len(bridge.requests), 1)
        self.assertEqual(bridge.requests[0]["params"]["local_idea_choices_json"], document)

    def setUp(self):
        self._tmp, self.config = _temp_config()
        self.addCleanup(self._tmp.cleanup)

    def _minimal_args(self, name: str) -> dict[str, Any]:
        inventory = {"inventory_path": "/tmp/inventory.json"}
        run_bundle = {"run_id": "run-abc123", "bundle_path": "/tmp/bundle.json"}
        common = {
            "montage_search_local_semantic_index": {"database_path": "/tmp/local.sqlite",
                "contract_path": "/tmp/LOCAL_SEMANTIC_INDEX.json", "media_root": "/Volumes/Media",
                "query": "winter coast", "top_k": 10},
            "montage_capabilities": {},
            "montage_list_music_library": {},
            "montage_search_music": {"query": "quiet ambient", "min_duration": 30, "max_duration": 120},
            "montage_read_openmontage_guidance": {"section": "idea"},
            "montage_inspect_run": {"run_id": "run-abc123"},
            "montage_inspect_retrieval_v2_delivery": {"delivery_path": "/tmp/retrieval-v2-delivery"},
            "montage_search_retrieval_v2": {
                "database_path": "/tmp/retrieval-v2.sqlite",
                "contract_path": "/tmp/retrieval-v2-contract.json",
                "query": "a person walking",
                "model_bundle_lock": "/tmp/retrieval-v2-model.lock",
                "top_k": 10,
            },
            "montage_list_runs": {},
            "montage_create_idea_run": {"profile": "story_montage", "idea": "brief", "target_duration_seconds": 30, **inventory},
            "montage_list_discover_directions": {"profile": "story_montage", **inventory},
            "montage_create_discover_run": {
                "profile": "story_montage",
                "direction_id": "direction-1",
                "material_inventory_sha256": "a" * 64,
                "target_duration_seconds": 30,
                **inventory,
            },
            "montage_analyze_reference_video": {"source_path": "/tmp/reference.mp4"},
            "montage_prepare_reference_vision_job": {"mechanical_analysis_path": "/tmp/mechanical.json"},
            "montage_commit_reference_frame_review": {
                "mechanical_analysis_path": "/tmp/mechanical.json",
                "interpretations_json": '[{"shot_id": "shot-1"}]',
            },
            "montage_create_reference_run": {
                "mode": "remake",
                "profile": "story_montage",
                "mechanical_analysis_path": "/tmp/mechanical.json",
                "frame_review_path": "/tmp/frames.json",
                **inventory,
            },
            "montage_preview_candidate_review_plan": {"run_id": "run-abc123"},
            "montage_preview_windows_evidence_review": {"run_id": "run-abc123"},
            "montage_review_windows_evidence_disputes": {"run_id": "run-abc123"},
            "montage_confirm_windows_evidence": {"run_id": "run-abc123", "decisions_json": "[]"},
            "montage_prepare_direct_v2_edit": {"media_root": "/tmp/media", "idea": "winter coast", "candidate_limit": 8},
            "montage_execute_direct_v2_edit": {"plan_path": "/tmp/cut-plan.json", "plan_sha256": "a" * 64},
            "montage_prepare_openmontage_edit": {"project_path": "/tmp/upstream-project"},
            "montage_execute_openmontage_edit": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_inspect_openmontage_picture": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_create_openmontage_capture_continuation": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_execute_openmontage_source_color": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "prepared_receipt_path": "/tmp/prepared.json"},
            "montage_prepare_openmontage_source_color": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "inspection_receipt_path": "/tmp/source-color.json"},
            "montage_inspect_openmontage_source_color": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_prepare_openmontage_style": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_execute_openmontage_style": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "style_receipt_path": "/tmp/style.json"},
            "montage_prepare_openmontage_music": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64,
                "music_path": "/tmp/music.wav", "options_json": json.dumps({"start_mode": "best_window", "offset_seconds": 0,
                    "loop": False, "fade_in_seconds": 1, "fade_out_seconds": 2, "target_lufs": -16})},
            "montage_reconcile_openmontage_music": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_reconcile_openmontage_delivery_settings": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_reconcile_openmontage_completed_delivery": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_reconcile_openmontage_delivery_start": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64},
            "montage_apply_openmontage_music": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "music_receipt_path": "/tmp/music.json"},
            "montage_reinspect_openmontage_music": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "failed_receipt_path": "/tmp/failed.json"},
            "montage_render_openmontage_final": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "audio_mode": "prepared_music"},
            "montage_reinspect_openmontage_final": {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64, "render_receipt_path": "/tmp/render.json"},
            "montage_build_candidate_review_bootstrap_handoff": {"run_id": "run-abc123"},
            "montage_preview_phase17_review": {"run_id": "run-abc123", "review_bundle_path": "/tmp/review.json"},
            "montage_attach_phase17_review": {"run_id": "run-abc123", "review_bundle_path": "/tmp/review.json"},
            "montage_build_phase18a_bootstrap_handoff": {"run_id": "run-abc123"},
            "montage_prepare_phase18a_dry_run": {"run_id": "run-abc123", "media_inventory_path": "/tmp/media.json"},
            "montage_build_phase18a_live_handoff": {"run_id": "run-abc123"},
            "montage_import_phase18a_live_result": {"run_id": "run-abc123", "result_bundle_path": "/tmp/result.json"},
            "montage_preview_phase18b1": dict(run_bundle),
            "montage_import_phase18b1": dict(run_bundle),
            "montage_preview_phase18b2": dict(run_bundle),
            "montage_import_phase18b2": dict(run_bundle),
            "montage_preview_delivery": dict(run_bundle),
            "montage_import_delivery": dict(run_bundle),
        }
        return common[name]

    def test_all_exposed_tools_map_to_closed_bridge_commands(self):
        self.assertEqual(set(engine._BRIDGE_COMMANDS), set(engine.EXPOSED_TOOLS))
        allowed = set(engine._BRIDGE_COMMANDS.values())
        self.assertFalse(allowed & engine._FORBIDDEN_BRIDGE_COMMANDS)
        for forbidden in (
            "approve",
            "revoke",
            "checkpoint",
            "create_artifact_run",
            "inspect_reference_frame_review",
            "build_phase18a_duplicate_handoff",
            "complete_phase18a_live_bootstrap",
            "build_candidate_review_duplicate_handoff",
            "build_candidate_review_assembly_handoff",
            "build_candidate_review_capture_handoff",
            "complete_candidate_review_capture",
            "import_candidate_geometry_result",
            "complete_candidate_review_repairs",
            "import_candidate_vision_result",
            "commit_openmontage_picture_review",
            "commit_openmontage_final_review",
        ):
            self.assertNotIn(forbidden, allowed)
        self.assertNotIn("montage_build_phase18a_duplicate_handoff", engine.EXPOSED_TOOLS)
        self.assertNotIn("montage_complete_phase18a_live_bootstrap", engine.EXPOSED_TOOLS)
        self.assertNotIn("montage_build_candidate_review_duplicate_handoff", engine.EXPOSED_TOOLS)

    def test_every_tool_routes_fixed_command_and_injected_roots(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        with _fake_bridge(bridge):
            for name in sorted(engine.EXPOSED_TOOLS):
                args = self._minimal_args(name)
                result = _call_tool_via_manager(server, name, args)
                self.assertIsInstance(result, dict)
                self.assertTrue(result.get("ok"), f"{name} failed: {result}")
            self.assertEqual(len(bridge.requests), len(engine.EXPOSED_TOOLS))
            for request, name in zip(bridge.requests, sorted(engine.EXPOSED_TOOLS)):
                self.assertEqual(request["command"], engine._BRIDGE_COMMANDS[name])
                params = request["params"]
                self.assertEqual(params["workspace_root"], str(self.config.workspace_root))
                if name in {"montage_inspect_retrieval_v2_delivery", "montage_search_retrieval_v2",
                            "montage_search_local_semantic_index",
                            "montage_prepare_direct_v2_edit", "montage_execute_direct_v2_edit",
                            "montage_prepare_openmontage_edit", "montage_execute_openmontage_edit",
                            "montage_execute_openmontage_source_color",
                            "montage_prepare_openmontage_source_color",
                            "montage_inspect_openmontage_source_color",
                            "montage_prepare_openmontage_style", "montage_execute_openmontage_style",
                            "montage_inspect_openmontage_picture", "montage_prepare_openmontage_music",
                            "montage_apply_openmontage_music", "montage_render_openmontage_final",
                            "montage_reinspect_openmontage_music", "montage_reconcile_openmontage_music", "montage_reconcile_openmontage_delivery_settings", "montage_reconcile_openmontage_delivery_start", "montage_reconcile_openmontage_completed_delivery",
                            "montage_reinspect_openmontage_final",
                            "montage_read_openmontage_guidance", "montage_list_music_library", "montage_search_music"}:
                    self.assertNotIn("run_root", params)
                else:
                    self.assertEqual(params["run_root"], str(self.config.run_root))

    def test_picture_music_final_tools_have_closed_typed_schemas_and_exact_wire_payloads(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        names = ("montage_inspect_openmontage_picture", "montage_prepare_openmontage_music",
                 "montage_apply_openmontage_music", "montage_render_openmontage_final",
                 "montage_reinspect_openmontage_final", "montage_reinspect_openmontage_music", "montage_reconcile_openmontage_music", "montage_reconcile_openmontage_delivery_settings", "montage_reconcile_openmontage_delivery_start", "montage_reconcile_openmontage_completed_delivery")
        with _fake_bridge(bridge):
            for name in names:
                with self.subTest(name=name):
                    args = self._minimal_args(name)
                    tool = server._tool_manager.get_tool(name)
                    schema = tool.parameters
                    self.assertEqual(set(schema["properties"]), set(args))
                    self.assertEqual(set(schema["required"]), set(args))
                    self.assertIs(schema["additionalProperties"], False)
                    self.assertTrue(_call_tool_via_manager(server, name, args)["ok"])
                    expected = dict(args, workspace_root=str(self.config.workspace_root))
                    if "options_json" in expected:
                        expected["options"] = json.loads(expected.pop("options_json"))
                    self.assertEqual(bridge.requests[-1], {"command": engine._BRIDGE_COMMANDS[name], "params": expected})
                    self.assertIn(engine._BRIDGE_COMMANDS[name], engine._NO_RUN_ROOT_BRIDGE_COMMANDS)
                    calls = bridge.calls
                    for key, value in (("workspace_root", "/evil"), ("run_root", "/evil"), ("approved", True),
                                       ("timeline_item", "any"), ("review", {"accepted": True})):
                        with self.assertRaises(Exception):
                            _call_tool_via_manager(server, name, dict(args, **{key: value}))
                    for key in args:
                        for value in (True, 123, {"injected": "object"}):
                            with self.assertRaises(Exception):
                                _call_tool_via_manager(server, name, dict(args, **{key: value}))
                    self.assertEqual(bridge.calls, calls)

    def test_music_options_json_is_closed_object_and_validated_before_bridge(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        name = "montage_prepare_openmontage_music"
        args = self._minimal_args(name)
        options = json.loads(args["options_json"])
        invalid = ["", "not json", "null", "[]", "true", "1", json.dumps({}),
                   json.dumps(dict(options, cloud_url="https://example.test/music")),
                   json.dumps({key: value for key, value in options.items() if key != "loop"}),
                   '{"start_mode":"from_start",' + args["options_json"][1:]]
        for key, value in (("start_mode", "random"), ("start_mode", []), ("loop", "false"), ("loop", 1),
                           ("offset_seconds", -1), ("fade_in_seconds", -1), ("fade_out_seconds", -1),
                           ("target_lufs", -31), ("target_lufs", -9)):
            invalid.append(json.dumps(dict(options, **{key: value})))
        for key in ("offset_seconds", "fade_in_seconds", "fade_out_seconds", "target_lufs"):
            for value in (True, "1", None, float("nan"), float("inf"), -float("inf")):
                invalid.append(json.dumps(dict(options, **{key: value})))
        with _fake_bridge(bridge):
            for document in invalid:
                with self.subTest(document=document):
                    result = _call_tool_via_manager(server, name, dict(args, options_json=document))
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["error"]["code"], "invalid_params")
            self.assertEqual(bridge.calls, 0)
            for mode in ("from_start", "manual", "best_window"):
                value = dict(options, start_mode=mode, loop=True, target_lufs=-30)
                self.assertTrue(_call_tool_via_manager(server, name, dict(args, options_json=json.dumps(value)))["ok"])
                self.assertEqual(bridge.requests[-1]["params"]["options"], value)

    def test_final_audio_mode_is_closed_and_bridge_failure_is_not_retried(self):
        server = engine.create_server(self.config)
        name = "montage_render_openmontage_final"
        args = self._minimal_args(name)
        bridge = FakeBridge()
        with _fake_bridge(bridge):
            for mode in ("", "silent", "reference_audio", "cloud_music"):
                result = _call_tool_via_manager(server, name, dict(args, audio_mode=mode))
                self.assertFalse(result["ok"])
            self.assertEqual(bridge.calls, 0)
            for mode in ("prepared_music", "picture_only"):
                self.assertTrue(_call_tool_via_manager(server, name, dict(args, audio_mode=mode))["ok"])
                self.assertEqual(bridge.requests[-1]["params"]["audio_mode"], mode)
        failure = {"ok": False, "result": None, "error": {"code": "blocked", "message": "receipt changed"}}
        bridge = FakeBridge(response=failure)
        with _fake_bridge(bridge):
            for name in ("montage_inspect_openmontage_picture", "montage_prepare_openmontage_music",
                         "montage_apply_openmontage_music", "montage_render_openmontage_final",
                         "montage_reinspect_openmontage_final", "montage_reinspect_openmontage_music", "montage_reconcile_openmontage_music", "montage_reconcile_openmontage_delivery_settings", "montage_reconcile_openmontage_delivery_start", "montage_reconcile_openmontage_completed_delivery"):
                self.assertEqual(_call_tool_via_manager(server, name, self._minimal_args(name)), failure)
            self.assertEqual(bridge.calls, 10)

    def test_picture_music_final_guidance_separates_execution_from_human_acceptance(self):
        server = engine.create_server(self.config)
        for text in ("human picture and listening acceptance remain separate", "Complete technical source color before music",
                     "Never automatically retry failed capture", "Picture and final review commits are not exposed"):
            self.assertIn(text, engine._INSTRUCTIONS)
        for name in ("montage_inspect_openmontage_picture", "montage_apply_openmontage_music", "montage_render_openmontage_final"):
            self.assertIn("separate live approval", server._tool_manager.get_tool(name).description)
        self.assertIn("Resolve write/capture operation", server._tool_manager.get_tool("montage_inspect_openmontage_picture").description)
        self.assertIn("returned receipt_path as music_receipt_path", server._tool_manager.get_tool("montage_prepare_openmontage_music").description)
        self.assertIn("returned receipt_path as render_receipt_path", server._tool_manager.get_tool("montage_render_openmontage_final").description)
        for forbidden in ("commit_openmontage_picture_review", "commit_openmontage_final_review"):
            self.assertNotIn(forbidden, engine._ALLOWED_BRIDGE_COMMANDS)
            self.assertIsNone(server._tool_manager.get_tool("montage_" + forbidden))
            bridge = FakeBridge()
            with _fake_bridge(bridge):
                self.assertFalse(engine._invoke_bridge(forbidden, {})["ok"])
                self.assertEqual(bridge.calls, 0)

    def test_source_color_inspection_forwarding_schema_and_guidance(self):
        name = "montage_inspect_openmontage_source_color"
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        tool = server._tool_manager.get_tool(name)
        schema = tool.parameters
        self.assertEqual(set(schema["properties"]), {"plan_path", "plan_sha256"})
        self.assertEqual(set(schema["required"]), {"plan_path", "plan_sha256"})
        self.assertIs(schema["additionalProperties"], False)
        self.assertIn("without changing Resolve", tool.description)
        self.assertIn("missing or conflicting", tool.description)
        self.assertIn("never invent input/output", tool.description)
        self.assertIn(name, engine._INSTRUCTIONS)
        self.assertIn("CST mapping and HDR require separate", engine._INSTRUCTIONS)
        args = self._minimal_args(name)
        with _fake_bridge(bridge):
            self.assertTrue(_call_tool_via_manager(server, name, args)["ok"])
            self.assertEqual(bridge.requests[-1]["command"], "inspect_openmontage_source_color")
            self.assertEqual(bridge.requests[-1]["params"], dict(args, workspace_root=str(self.config.workspace_root)))
            for key, value in (("workspace_root", "/evil"), ("run_root", "/evil"), ("timeline_item", "any"),
                               ("input_color_space", "invented"), ("plan_path", True), ("plan_sha256", 123)):
                with self.assertRaises(Exception):
                    _call_tool_via_manager(server, name, dict(args, **{key: value}))
            self.assertEqual(bridge.calls, 1)

    def test_source_color_preparation_closed_wire_schema_and_blocked_guidance(self):
        name = "montage_prepare_openmontage_source_color"
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        tool = server._tool_manager.get_tool(name)
        schema = tool.parameters
        fields = {"plan_path", "plan_sha256", "inspection_receipt_path"}
        self.assertEqual(set(schema["properties"]), fields | {"look"})
        self.assertEqual(set(schema["required"]), fields)
        self.assertIs(schema["additionalProperties"], False)
        for text in ("may return blocked", "Never changes Resolve", "native-verified fixed CST", "geometry and grades"):
            self.assertIn(text, tool.description)
        self.assertIn(name, engine._INSTRUCTIONS)
        args = self._minimal_args(name)
        with _fake_bridge(bridge):
            self.assertTrue(_call_tool_via_manager(server, name, args)["ok"])
            self.assertEqual(bridge.requests[-1]["command"], "prepare_openmontage_source_color")
            self.assertEqual(bridge.requests[-1]["params"], dict(args, workspace_root=str(self.config.workspace_root)))
            for key, value in (("workspace_root", "/evil"), ("run_root", "/evil"), ("registry", "/evil"),
                               ("drx_path", "/evil"), ("profile", "invented"), ("target", "any"),
                               ("look", "arbitrary"), ("inspection_receipt_path", True), ("plan_path", 1), ("plan_sha256", 123)):
                with self.assertRaises(Exception):
                    _call_tool_via_manager(server, name, dict(args, **{key: value}))
            self.assertEqual(bridge.calls, 1)

    def test_source_color_execution_requires_approval_and_closed_wire(self):
        name = "montage_execute_openmontage_source_color"
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        tool = server._tool_manager.get_tool(name)
        fields = {"plan_path", "plan_sha256", "prepared_receipt_path"}
        self.assertEqual(set(tool.parameters["properties"]), fields)
        self.assertEqual(set(tool.parameters["required"]), fields)
        self.assertIs(tool.parameters["additionalProperties"], False)
        for text in ("separate explicit live approval", "mutates Resolve", "preparation is not approval", "Never automatically retry"):
            self.assertIn(text, tool.description)
        args = self._minimal_args(name)
        with _fake_bridge(bridge):
            self.assertTrue(_call_tool_via_manager(server, name, args)["ok"])
            self.assertEqual(bridge.requests[-1]["command"], "execute_openmontage_source_color")
            self.assertEqual(bridge.requests[-1]["params"], dict(args, workspace_root=str(self.config.workspace_root)))
            for key, value in (("drx_path", "/evil"), ("profile", "any"), ("target", "any"),
                               ("workspace_root", "/evil"), ("run_root", "/evil"), ("approved", True),
                               ("prepared_receipt_path", True), ("plan_path", 1), ("plan_sha256", 1)):
                with self.assertRaises(Exception):
                    _call_tool_via_manager(server, name, dict(args, **{key: value}))
            self.assertEqual(bridge.calls, 1)

    def test_style_tools_forward_exact_receipt_and_closed_options(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        base = {"plan_path": "/tmp/assembly-plan.json", "plan_sha256": "a" * 64}
        with _fake_bridge(bridge):
            for framing in ("uniform_16_9", "follow_reference", "follow_reference_animation", "follow_reference_position"):
                args = dict(base, framing_policy=framing, texture_policy="subtle_grain")
                self.assertTrue(_call_tool_via_manager(server, "montage_prepare_openmontage_style", args)["ok"])
                self.assertEqual(bridge.requests[-1]["params"], dict(args, workspace_root=str(self.config.workspace_root)))
            args = dict(base, style_receipt_path="/tmp/style.json")
            self.assertTrue(_call_tool_via_manager(server, "montage_execute_openmontage_style", args)["ok"])
            self.assertEqual(bridge.requests[-1]["params"], dict(args, workspace_root=str(self.config.workspace_root)))
            calls = bridge.calls
            for option in ({"framing_policy": "arbitrary"}, {"texture_policy": "strong"}):
                result = _call_tool_via_manager(server, "montage_prepare_openmontage_style", dict(base, **option))
                self.assertFalse(result["ok"])
            self.assertEqual(bridge.calls, calls)

    def test_style_tool_schemas_and_parser_reject_extra_and_nontext_fields(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        for name in ("montage_prepare_openmontage_style", "montage_execute_openmontage_style"):
            tool = server._tool_manager.get_tool(name)
            schema = tool.parameters
            expected = {"plan_path", "plan_sha256"} | ({"style_receipt_path"} if "execute" in name else {"framing_policy", "texture_policy"})
            self.assertEqual(set(schema["properties"]), expected)
            self.assertIs(schema["additionalProperties"], False)
            required = {"plan_path", "plan_sha256"} | ({"style_receipt_path"} if "execute" in name else set())
            self.assertEqual(set(schema["required"]), required)
            args = self._minimal_args(name)
            with _fake_bridge(bridge):
                for key, value in (("workspace_root", "/evil"), ("timeline_item", "arbitrary"), ("plan_sha256", 123), ("plan_path", True)):
                    with self.assertRaises(Exception):
                        _call_tool_via_manager(server, name, dict(args, **{key: value}))
        self.assertEqual(bridge.calls, 0)

    def test_guidance_section_is_closed_before_bridge_dispatch(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        with _fake_bridge(bridge):
            for section in ("../secret", "/etc/passwd", "", "all"):
                result = _call_tool_via_manager(server, "montage_read_openmontage_guidance", {"section": section})
                self.assertFalse(result["ok"])
            self.assertEqual(bridge.calls, 0)

    def test_guidance_tool_projects_only_mac_sections_with_complete_schemas(self):
        from scripts.openmontage_project import agent_guidance_result
        server = engine.create_server(self.config)
        complete_schema = {"type": "object", "required": ["all"], "properties": {
            "all": {"type": "string", "description": "complete schema description " * 2000}},
            "$defs": {"keep": {"enum": ["first", "last"]}}}
        for section in ("workspace", "pipeline", "idea", "scene"):
            raw = {"section": section, "mac_overrides": ["all original overrides"]}
            if section == "workspace":
                raw["workspace_guidance"] = {"skill": "full original skill", "resolve_safety": "full safety"}
            elif section == "pipeline":
                raw["manifest"] = "full original manifest"
            else:
                raw["stage_guidance"] = "UNSUPPORTED_UPSTREAM_PROSE " * 1000
                raw["artifact_schemas"] = {"brief" if section == "idea" else "scene_plan": complete_schema}
            bridge = FakeBridge(response={"ok": True, "result": raw, "error": None})
            with self.subTest(section=section), _fake_bridge(bridge):
                result = _call_tool_via_manager(server, "montage_read_openmontage_guidance", {"section": section})
                self.assertTrue(result["ok"])
                self.assertEqual(result["result"], agent_guidance_result(section, raw))
                self.assertEqual(result["result"]["response_view"], "mac_compact_view")
                self.assertEqual(result["result"]["view_version"], 1)
                self.assertNotIn("UNSUPPORTED_UPSTREAM", json.dumps(result))
                if "artifact_schemas" in raw:
                    self.assertEqual(result["result"]["artifact_schemas"], raw["artifact_schemas"])
                self.assertEqual(bridge.requests, [{"command": "read_openmontage_guidance", "params": {
                    "workspace_root": str(self.config.workspace_root), "section": section}}])
                self.assertFalse(self.config.run_root.exists())

    def test_guidance_projection_keeps_other_sections_evidence_and_failures_unchanged(self):
        server = engine.create_server(self.config)
        description = "frame-grounded complete visual observation " * 2000 + "ending description preserved"
        for section in ("reference", "asset", "edit", "compose"):
            raw = {"section": section, "stage_guidance": "complete original guide",
                "reference_context": {"shots": [{"description": description}], "next_start": 8},
                "artifact_schemas": {"complete": {"description": description}}}
            envelope = {"ok": True, "result": raw, "error": None}
            bridge = FakeBridge(response=envelope)
            with self.subTest(section=section), _fake_bridge(bridge):
                self.assertEqual(_call_tool_via_manager(server, "montage_read_openmontage_guidance", {"section": section}), envelope)
                self.assertEqual(bridge.calls, 1)
        failure = {"ok": False, "result": None, "error": {"code": "blocked", "message": "missing guide"}}
        bridge = FakeBridge(response=failure)
        with _fake_bridge(bridge), mock.patch("scripts.openmontage_project.agent_guidance_result") as project:
            self.assertEqual(_call_tool_via_manager(server, "montage_read_openmontage_guidance", {"section": "idea"}), failure)
            project.assert_not_called()
            self.assertEqual(bridge.calls, 1)
        raw = {"section": "idea", "mac_overrides": [], "stage_guidance": "complete guide", "artifact_schemas": {}}
        bridge = FakeBridge(response={"ok": True, "result": raw, "error": None})
        with _fake_bridge(bridge):
            result = _call_tool_via_manager(server, "montage_read_openmontage_guidance", {"section": "idea"})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"]["code"], "bridge_error")
            self.assertEqual(bridge.calls, 1)

    def test_guidance_and_recall_budget_are_explicit_stateless_instructions(self):
        server = engine.create_server(self.config)
        for text in ("at most 3 successful recall queries per task", "normally top_k=6",
                     "An ok=true empty result counts", "Read each guidance section once per task",
                     "do not repeat fixed Read calls", "honest coverage gap", "without expanding the authorized root",
                     "complete source visual descriptions", "never solve context pressure by truncating",
                     "not a claim of server counters or cross-task cache"):
            self.assertIn(text, engine._INSTRUCTIONS)
        guidance_tool = server._tool_manager.get_tool("montage_read_openmontage_guidance")
        self.assertIn("each fixed guidance section once per task", guidance_tool.description)
        self.assertIn("every scene_plan_template/shot_queries page", guidance_tool.description)
        description = "full returned source observation " * 3000 + "final observation intact"
        envelope = {"ok": True, "result": {"results": [{"summary": description}], "result_count": 1}, "error": None}
        bridge = FakeBridge(response=envelope)
        for name in ("montage_search_retrieval_v2", "montage_search_local_semantic_index"):
            tool = server._tool_manager.get_tool(name)
            self.assertIn("at most 3 successful recall queries per task", tool.description)
            self.assertIn("normally top_k=6", tool.description)
            self.assertIn("stateless", tool.description)
            self.assertIn("Empty ok results count", tool.description)
        # No hidden per-server counter or top_k/schema restriction is added.
        # Complete descriptions stay intact even for legal callers beyond the
        # model's planning budget; task policy is carried by instructions.
        with _fake_bridge(bridge):
            for _ in range(4):
                args = dict(self._minimal_args("montage_search_local_semantic_index"), top_k=1000)
                result = _call_tool_via_manager(server, "montage_search_local_semantic_index", args)
                self.assertEqual(result, envelope)
                self.assertEqual(bridge.requests[-1]["params"]["top_k"], 1000)
            self.assertEqual(bridge.calls, 4)

    def test_reference_page_uses_typed_parser_and_fixed_workspace(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        arguments = {"section": "reference", "reference_part": "scene_plan_template", "reference_start": 8,
            "mechanical_analysis_path": str(self.config.workspace_root / "mechanical.json"),
            "reference_frame_review_path": str(self.config.workspace_root / "review.json"),
            "target_duration_seconds": 30}
        with _fake_bridge(bridge):
            result = _call_tool_via_manager(server, "montage_read_openmontage_guidance", arguments)
            self.assertTrue(result["ok"])
            self.assertEqual(bridge.requests[-1]["params"], {**arguments, "workspace_root": str(self.config.workspace_root)})
            for invalid in (True, -1, 0.5, "8"):
                with self.assertRaises(Exception):
                    _call_tool_via_manager(server, "montage_read_openmontage_guidance",
                        {**arguments, "reference_start": invalid})
            self.assertEqual(bridge.calls, 1)

    def test_retrieval_v2_routes_exact_bridge_payload_without_run_binding(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        cases = (
            (
                "montage_inspect_retrieval_v2_delivery",
                "inspect_retrieval_v2_delivery",
                {"delivery_path": "/tmp/retrieval-v2-delivery"},
            ),
            (
                "montage_search_retrieval_v2",
                "search_retrieval_v2",
                {
                    "database_path": "/tmp/retrieval-v2.sqlite",
                    "contract_path": "/tmp/retrieval-v2-contract.json",
                    "query": "a person walking",
                    "model_bundle_lock": "/tmp/retrieval-v2-model.lock",
                    "top_k": 10,
                },
            ),
        )
        with _fake_bridge(bridge):
            for tool_name, command, payload in cases:
                result = _call_tool_via_manager(server, tool_name, payload)
                self.assertTrue(result.get("ok"), result)
                request = bridge.requests[-1]
                self.assertEqual(request["command"], command)
                self.assertEqual(
                    request["params"],
                    {**payload, "workspace_root": str(self.config.workspace_root)},
                )
                self.assertNotIn("run_root", request["params"])
                self.assertNotIn("encoder", request["params"])
                self.assertNotIn("test_only", request["params"])
                self.assertNotIn("editing_authorized", request["params"])

    def test_v2_dispatch_drops_injected_run_root(self):
        bridge = FakeBridge()
        with _fake_bridge(bridge):
            result = engine._dispatch(
                self.config,
                "search_retrieval_v2",
                {
                    "database_path": "/tmp/retrieval-v2.sqlite",
                    "contract_path": "/tmp/retrieval-v2-contract.json",
                    "query": "a person walking",
                    "model_bundle_lock": "/tmp/retrieval-v2-model.lock",
                    "top_k": 10,
                    "run_root": "/evil/runs",
                },
            )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(bridge.requests[0]["command"], "search_retrieval_v2")
        self.assertNotIn("run_root", bridge.requests[0]["params"])

    def test_four_mode_three_profile_matrix_routes_exact_typed_create_tools(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        profiles = ("story_montage", "talking_head", "clip_factory")
        expected_commands = {
            "create": "create_idea_run",
            "discover": "create_discover_run",
            "remake": "create_reference_run",
            "hybrid": "create_reference_run",
        }
        with _fake_bridge(bridge):
            for profile in profiles:
                for mode in ("create", "discover", "remake", "hybrid"):
                    run_id = f"run-matrix-{mode}-{profile.replace('_', '-')}"
                    common = {
                        "run_id": run_id,
                        "profile": profile,
                        "target_duration_seconds": 30,
                        "inventory_path": "/tmp/inventory.json",
                    }
                    if mode == "create":
                        tool = "montage_create_idea_run"
                        arguments = {**common, "idea": "matrix idea"}
                    elif mode == "discover":
                        tool = "montage_create_discover_run"
                        arguments = {
                            **common,
                            "direction_id": "direction-1",
                            "material_inventory_sha256": "a" * 64,
                        }
                    else:
                        tool = "montage_create_reference_run"
                        arguments = {
                            **common,
                            "mode": mode,
                            "mechanical_analysis_path": "/tmp/mechanical.json",
                            "frame_review_path": "/tmp/review.json",
                        }
                        if mode == "hybrid":
                            arguments["idea"] = "matrix idea"
                    result = _call_tool_via_manager(server, tool, arguments)
                    self.assertTrue(result.get("ok"), f"{mode}×{profile}: {result}")
                    request = bridge.requests[-1]
                    self.assertEqual(request["command"], expected_commands[mode])
                    params = request["params"]
                    self.assertEqual(params["run_id"], run_id)
                    self.assertEqual(params["profile"], profile)
                    self.assertEqual(params["workspace_root"], str(self.config.workspace_root))
                    self.assertEqual(params["run_root"], str(self.config.run_root))
                    if mode in {"remake", "hybrid"}:
                        self.assertEqual(params["mode"], mode)
                    else:
                        self.assertNotIn("mode", params)
                    if mode == "hybrid":
                        self.assertEqual(params["idea"], "matrix idea")
                    elif mode == "remake":
                        self.assertNotIn("idea", params)
        self.assertEqual(bridge.calls, 12)

    def test_extra_arguments_rejected_by_manager_call(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        with _fake_bridge(bridge):
            for arguments in (
                {"workspace_root": "/evil"},
                {"run_root": "/evil"},
                {"command": "list_runs"},
                {"extra": 1},
                {"workspace_root": "/evil", "run_root": "/evil", "extra": 1},
            ):
                with self.assertRaises(Exception, msg=arguments):
                    _call_tool_via_manager(server, "montage_list_runs", arguments)
            self.assertEqual(bridge.calls, 0)

    def test_fixed_roots_still_injected_on_valid_manager_call(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        with _fake_bridge(bridge):
            result = _call_tool_via_manager(server, "montage_list_runs", {})
            self.assertTrue(result.get("ok"), result)
            self.assertEqual(len(bridge.requests), 1)
            params = bridge.requests[0]["params"]
            self.assertEqual(params["workspace_root"], str(self.config.workspace_root))
            self.assertEqual(params["run_root"], str(self.config.run_root))

    def test_dispatch_overwrites_any_payload_roots(self):
        bridge = FakeBridge()
        with _fake_bridge(bridge):
            result = engine._dispatch(self.config, "list_runs", {"workspace_root": "/evil", "run_root": "/evil"})
        self.assertTrue(result.get("ok"), result)
        params = bridge.requests[0]["params"]
        self.assertEqual(params["workspace_root"], str(self.config.workspace_root))
        self.assertEqual(params["run_root"], str(self.config.run_root))

    def test_forbidden_and_unknown_bridge_commands_refused(self):
        bridge = FakeBridge()
        with _fake_bridge(bridge):
            for command in (
                "approve",
                "revoke",
                "checkpoint",
                "create_artifact_run",
                "inspect_reference_frame_review",
                "build_phase18a_duplicate_handoff",
                "complete_phase18a_live_bootstrap",
                "build_candidate_review_duplicate_handoff",
                "build_candidate_review_assembly_handoff",
                "build_candidate_review_capture_handoff",
                "complete_candidate_review_capture",
                "import_candidate_geometry_result",
                "complete_candidate_review_repairs",
                "import_candidate_vision_result",
                "arbitrary_command",
            ):
                envelope = engine._invoke_bridge(command, {"gate": "intake"})
                self.assertFalse(envelope["ok"])
                self.assertEqual(envelope["error"]["code"], "forbidden")
        self.assertEqual(bridge.calls, 0)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp, self.config = _temp_config()
        self.addCleanup(self._tmp.cleanup)

    def _server_and_bridge(self):
        bridge = FakeBridge()
        server = engine.create_server(self.config)
        return server, bridge

    def test_online_music_schema_and_no_download_tool(self):
        server, bridge = self._server_and_bridge()
        tool = server._tool_manager.get_tool('montage_search_music')
        schema = tool.parameters
        self.assertEqual(set(schema['properties']), {'query', 'min_duration', 'max_duration'})
        self.assertEqual(set(schema['required']), set(schema['properties']))
        self.assertIs(schema['additionalProperties'], False)
        for name in ('min_duration', 'max_duration'):
            self.assertEqual(schema['properties'][name]['minimum'], 1)
            self.assertEqual(schema['properties'][name]['maximum'], 600)
        self.assertFalse(any('download' in name for name in engine.EXPOSED_TOOLS))
        with _fake_bridge(bridge):
            for arguments in [dict(query=q, min_duration=1, max_duration=120) for q in ('', ' ', 'x' * 301)] + [
                    dict(query='piano', min_duration=low, max_duration=high)
                    for low, high in [(True, 120), (1, False), (float('nan'), 120), (1, float('inf')), (0, 120), (1, 601), (121, 120)]]:
                self.assertFalse(_call_tool_fn(server, 'montage_search_music', **arguments)['ok'])
            for key in ('url', 'output_path', 'workspace_root', 'run_root', 'download', 'provider'):
                with self.assertRaises(Exception):
                    _call_tool_via_manager(server, 'montage_search_music', {
                        'query': 'piano', 'min_duration': 1, 'max_duration': 120, key: '/tmp'})
            self.assertEqual(bridge.calls, 0)

    def test_nan_inf_bool_rejected_before_bridge(self):
        server, bridge = self._server_and_bridge()
        with _fake_bridge(bridge):
            for bad in (float("nan"), float("inf"), float("-inf"), True, False, 0, -1, 3601):
                envelope = _call_tool_fn(
                    server,
                    "montage_create_idea_run",
                    profile="story_montage",
                    idea="brief",
                    target_duration_seconds=bad,
                    inventory_path="/tmp/inventory.json",
                )
                self.assertFalse(envelope["ok"], bad)
                self.assertEqual(envelope["error"]["code"], "invalid_params", bad)
            envelope = _call_tool_fn(
                server,
                "montage_create_idea_run",
                profile="story_montage",
                idea="brief",
                target_duration_seconds=30,
                inventory_path="/tmp/inventory.json",
            )
            self.assertTrue(envelope["ok"], envelope)
        self.assertEqual(bridge.calls, 1)

    def test_inventory_database_xor_enforced(self):
        server, bridge = self._server_and_bridge()
        with _fake_bridge(bridge):
            for kwargs in (
                {"inventory_path": None, "database_path": None},
                {"inventory_path": "/tmp/a.json", "database_path": "/tmp/a.db"},
            ):
                envelope = _call_tool_fn(
                    server,
                    "montage_create_idea_run",
                    profile="story_montage",
                    idea="brief",
                    target_duration_seconds=30,
                    **kwargs,
                )
                self.assertFalse(envelope["ok"])
                self.assertEqual(envelope["error"]["code"], "invalid_params")
        self.assertEqual(bridge.calls, 0)

    def test_run_id_and_mode_validated(self):
        server, bridge = self._server_and_bridge()
        with _fake_bridge(bridge):
            envelope = _call_tool_fn(server, "montage_inspect_run", run_id="not-a-run-id")
            self.assertFalse(envelope["ok"])
            self.assertEqual(envelope["error"]["code"], "invalid_params")
            envelope = _call_tool_fn(
                server,
                "montage_create_reference_run",
                mode="other",
                profile="story_montage",
                mechanical_analysis_path="/tmp/m.json",
                frame_review_path="/tmp/f.json",
                inventory_path="/tmp/i.json",
            )
            self.assertFalse(envelope["ok"])
            self.assertEqual(envelope["error"]["code"], "invalid_params")
        self.assertEqual(bridge.calls, 0)

    def test_commit_tool_routes_closed_payload_with_fixed_roots(self):
        server, bridge = self._server_and_bridge()
        interpretations_json = '[{"shot_id": "shot-1", "frame_indices": [1]}]'
        with _fake_bridge(bridge):
            result = _call_tool_via_manager(
                server,
                "montage_commit_reference_frame_review",
                {"mechanical_analysis_path": "/tmp/mechanical.json", "interpretations_json": interpretations_json},
            )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(bridge.requests), 1)
        request = bridge.requests[0]
        self.assertEqual(request["command"], "commit_reference_frame_review")
        self.assertEqual(
            set(request["params"]),
            {"mechanical_analysis_path", "interpretations_json", "workspace_root", "run_root"},
        )
        self.assertEqual(request["params"]["mechanical_analysis_path"], "/tmp/mechanical.json")
        self.assertEqual(request["params"]["interpretations_json"], interpretations_json)
        self.assertEqual(request["params"]["workspace_root"], str(self.config.workspace_root))
        self.assertEqual(request["params"]["run_root"], str(self.config.run_root))

    def test_commit_tool_rejects_non_string_interpretations_before_bridge(self):
        server, bridge = self._server_and_bridge()
        with _fake_bridge(bridge):
            for bad in ({"a": 1}, [1, 2], 42, True, None):
                with self.assertRaises(Exception, msg=bad):
                    _call_tool_via_manager(
                        server,
                        "montage_commit_reference_frame_review",
                        {"mechanical_analysis_path": "/tmp/mechanical.json", "interpretations_json": bad},
                    )
        self.assertEqual(bridge.calls, 0)

    def test_commit_tool_extra_keys_rejected_by_manager_call(self):
        server, bridge = self._server_and_bridge()
        base = {"mechanical_analysis_path": "/tmp/mechanical.json", "interpretations_json": "[]"}
        with _fake_bridge(bridge):
            for arguments in (
                {**base, "reviewer": "forged_agent"},
                {**base, "output_path": "/tmp/forged-output.json"},
                {**base, "workspace_root": "/evil/workspace"},
                {**base, "run_root": "/evil/runs"},
                {**base, "command": "list_runs"},
                {**base, "extra": 1},
            ):
                with self.assertRaises(Exception, msg=arguments):
                    _call_tool_via_manager(server, "montage_commit_reference_frame_review", arguments)
        self.assertEqual(bridge.calls, 0)

    def test_retrieval_v2_rejects_v1_test_only_editing_and_encoder_keys(self):
        server, bridge = self._server_and_bridge()
        bases = {
            "montage_inspect_retrieval_v2_delivery": {"delivery_path": "/tmp/retrieval-v2-delivery"},
            "montage_search_retrieval_v2": {
                "database_path": "/tmp/retrieval-v2.sqlite",
                "contract_path": "/tmp/retrieval-v2-contract.json",
                "query": "a person walking",
                "model_bundle_lock": "/tmp/retrieval-v2-model.lock",
                "top_k": 10,
            },
        }
        forbidden = (
            "encoder",
            "test_only",
            "test_only_allow_synthetic_fixture",
            "editing_authorized",
            "auto_edit",
            "frozen_retrieval_v1_compatible",
            "run_id",
            "run_root",
            "command",
        )
        with _fake_bridge(bridge):
            for tool_name, base in bases.items():
                for key in forbidden:
                    with self.assertRaises(Exception, msg=f"{tool_name}.{key}"):
                        _call_tool_via_manager(server, tool_name, {**base, key: True})
        self.assertEqual(bridge.calls, 0)

    def test_retrieval_v2_top_k_and_query_are_closed_before_bridge(self):
        server, bridge = self._server_and_bridge()
        base = {
            "database_path": "/tmp/retrieval-v2.sqlite",
            "contract_path": "/tmp/retrieval-v2-contract.json",
            "query": "a person walking",
            "model_bundle_lock": "/tmp/retrieval-v2-model.lock",
            "top_k": 10,
        }
        with _fake_bridge(bridge):
            for bad_top_k in (0, 1001, 1.5, True, "10"):
                with self.assertRaises(Exception, msg=bad_top_k):
                    _call_tool_via_manager(
                        server, "montage_search_retrieval_v2", {**base, "top_k": bad_top_k}
                    )
            result = _call_tool_via_manager(
                server, "montage_search_retrieval_v2", {**base, "query": " \n\t"}
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"]["code"], "invalid_params")
        self.assertEqual(bridge.calls, 0)


class ErrorSanitizationTests(unittest.TestCase):
    def test_unknown_bridge_exception_collapses_to_sanitized_envelope(self):
        secret = "SECRET_TOKEN_XYZ_12345"
        bridge = FakeBridge(error=ValueError(secret))
        with _fake_bridge(bridge):
            envelope = engine._invoke_bridge("list_runs", {"workspace_root": "/w", "run_root": "/w/r"})
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["error"], {"code": "internal_error", "message": "request failed"})
        serialized = json.dumps(envelope)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("Traceback", serialized)
        self.assertNotIn("ValueError", serialized)
        self.assertNotIn("handle_line", serialized)

    def test_invalid_bridge_responses_become_bridge_error(self):
        for garbage in ("not json", "42", json.dumps([1, 2]), json.dumps({"ok": "yes"}), json.dumps({})):
            bridge = FakeBridge()
            with _fake_bridge(bridge), mock.patch.object(engine, "_bridge", bridge):
                pass
            with _fake_bridge(bridge):
                if garbage == "not json":
                    bridge._response = None
                    bridge._error = ValueError("not json")
                    envelope = engine._invoke_bridge("list_runs", {})
                    self.assertEqual(envelope["error"]["code"], "internal_error")
                else:
                    bridge._response = json.loads(garbage)
                    envelope = engine._invoke_bridge("list_runs", {})
                    self.assertEqual(envelope["error"]["code"], "bridge_error")
            self.assertNotIn("Traceback", json.dumps(envelope))

    def test_logs_go_to_stderr_without_values_or_tracebacks(self):
        secret = "SUPER_SECRET_PARAM_VALUE"
        bridge = FakeBridge(error=ValueError(secret))
        stream = __import__("io").StringIO()
        handler = logging.StreamHandler(stream)
        logger = engine.logger
        old_level = logger.level
        logger.setLevel(logging.ERROR)
        logger.addHandler(handler)
        try:
            with _fake_bridge(bridge):
                engine._invoke_bridge("list_runs", {"workspace_root": "/w", "run_root": "/w/r", "secret": secret})
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        logs = stream.getvalue()
        self.assertNotIn(secret, logs)
        self.assertNotIn("Traceback", logs)
        self.assertNotIn("/w/r", logs)


if __name__ == "__main__":
    unittest.main()
