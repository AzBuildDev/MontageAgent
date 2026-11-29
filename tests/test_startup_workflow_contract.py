from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
START_SCRIPT = PROJECT_ROOT / "start_resolve_agent.sh"
OFFICIAL_VISION_SCRIPT = PROJECT_ROOT / "start_resolve_agent_official_vision.sh"
CLAUDE_RULES = PROJECT_ROOT / "CLAUDE.md"
CANONICAL_SKILL = (
    PROJECT_ROOT / ".agents" / "skills" / "resolve-agent-editor" / "SKILL.md"
)
CLAUDE_DISCOVERY_SKILL = (
    PROJECT_ROOT / ".claude" / "skills" / "resolve-agent-editor" / "SKILL.md"
)

FOUR_ENTRY_LABELS = (
    "创建剪辑（create）",
    "素材发现（discover）",
    "参考复刻（remake）",
    "混合剪辑（hybrid）",
)
PRODUCTION_PROFILES = ("story_montage", "talking_head", "clip_factory")
LEGACY_TWO_CHOICE_FRAGMENTS = ("基于目录素材剪辑", "仅建立素材语义索引", "请回复 1 或 2")
REFERENCE_LOOP_TOOLS = (
    "montage_analyze_reference_video",
    "montage_commit_reference_frame_review",
    "montage_create_reference_run",
)
ADVERSARIAL_ARGS = (
    ["--permission-mode", "bypassPermissions"],
    ["--mcp-config", "/tmp/evil.json"],
    ["--setting-sources", "user"],
    ["--dangerously-skip-permissions"],
    ["--launch-resolve", "--launch-resolve"],
    ["--launch-resolve", "extra"],
    ["--version"],
)
FAKE_CAPTURE_SOURCE = (
    "#!/usr/bin/env python3\n"
    "import json, os, sys\n"
    "with open(os.environ['FAKE_CLAUDE_CAPTURE'], 'w', encoding='utf-8') as fh:\n"
    "    json.dump(sys.argv[1:], fh, ensure_ascii=False)\n"
)


def startup_prompt(text: str) -> str:
    return text.split("STARTUP_PROMPT='", 1)[1].split("'\n", 1)[0]


class StartupWorkflowContractTests(unittest.TestCase):
    def _make_workspace_fixture(self, script_name: str) -> tuple[Path, Path, Path]:
        tmp = Path(tempfile.mkdtemp(prefix="montage_fixture_"))
        ws = tmp / "workspace"
        bin_dir = ws / "bin"
        bin_dir.mkdir(parents=True)
        vendor_bin = ws / "vendor" / "davinci-resolve-mcp" / "venv" / "bin"
        vendor_bin.mkdir(parents=True)
        (ws / "scripts").mkdir()
        (ws / ".claude").mkdir()

        fake_python = vendor_bin / "python"
        fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_python.chmod(0o755)
        (ws / "scripts" / "check_local_vision.py").write_text(
            "# fake\n", encoding="utf-8"
        )
        (ws / "check_resolve_pro_connection.py").write_text(
            "# fake\n", encoding="utf-8"
        )
        (ws / ".claude" / "montage-mcp.json").write_text(
            '{"mcpServers": {}}\n', encoding="utf-8"
        )
        fake_wrapper = ws / "scripts" / "with_official_claude_env.sh"
        fake_wrapper.write_text(FAKE_CAPTURE_SOURCE, encoding="utf-8")
        fake_wrapper.chmod(0o755)
        fake_claude = bin_dir / "claude"
        fake_claude.write_text(FAKE_CAPTURE_SOURCE, encoding="utf-8")
        fake_claude.chmod(0o755)

        capture = tmp / "capture.json"
        shutil.copy2(PROJECT_ROOT / script_name, ws / script_name)
        return ws, capture, bin_dir

    def _run_script(
        self,
        ws: Path,
        script_name: str,
        capture: Path,
        bin_dir: Path,
        args: list[str],
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_CLAUDE_CAPTURE": str(capture),
        }
        return subprocess.run(
            [str(ws / script_name), *args],
            cwd=ws,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def _captured_argv(self, capture: Path) -> list[str]:
        return json.loads(capture.read_text(encoding="utf-8"))

    def _expected_main_argv(self, ws: Path, prompt: str) -> list[str]:
        return [
            "--permission-mode",
            "dontAsk",
            "--setting-sources",
            "project,local",
            "--mcp-config",
            str(ws / ".claude" / "montage-mcp.json"),
            "--strict-mcp-config",
            prompt,
        ]

    def _expected_official_argv(self, ws: Path) -> list[str]:
        return [
            "--model",
            "sonnet",
            "--permission-mode",
            "dontAsk",
            "--setting-sources",
            "project,local",
            "--mcp-config",
            str(ws / ".claude" / "montage-mcp.json"),
            "--strict-mcp-config",
        ]

    def test_start_script_has_valid_zsh_syntax(self) -> None:
        for script in (START_SCRIPT, OFFICIAL_VISION_SCRIPT):
            result = subprocess.run(
                ["zsh", "-n", str(script)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_startup_preflight_requires_both_local_models(self) -> None:
        text = START_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('GENERATOR_MODEL="qwen3-vl:8b-instruct"', text)
        self.assertIn('REVIEW_MODEL="gemma4:12b"', text)
        self.assertIn('for model in "$GENERATOR_MODEL" "$REVIEW_MODEL"', text)

    def test_main_script_uses_fixed_safe_claude_args_and_closed_parsing(self) -> None:
        text = START_SCRIPT.read_text(encoding="utf-8")
        for fragment in (
            "--permission-mode dontAsk",
            "--setting-sources project,local",
            "--mcp-config",
            "--strict-mcp-config",
            "montage-mcp.json",
            "不支持的参数",
            'exec claude "${CLAUDE_ARGS[@]}" "$STARTUP_PROMPT"',
        ):
            self.assertIn(fragment, text)
        for fragment in (
            "--dangerously-skip-permissions",
            "bypassPermissions",
            '"$@"',
            "MONTAGE_PYTHON_BIN",
            "MONTAGE_VISION_CHECK_SCRIPT",
            "eval ",
        ):
            self.assertNotIn(fragment, text)
        self.assertEqual(text.count("exec claude"), 1)
        self.assertIn('MCP_CONFIG="$SCRIPT_DIR/.claude/montage-mcp.json"', text)
        self.assertIn('if [[ ! -f "$MCP_CONFIG" ]]', text)

    def test_official_vision_script_is_fixed_and_closed(self) -> None:
        text = OFFICIAL_VISION_SCRIPT.read_text(encoding="utf-8")
        for fragment in (
            "--model sonnet",
            "--permission-mode dontAsk",
            "--setting-sources project,local",
            "--mcp-config",
            "--strict-mcp-config",
            "montage-mcp.json",
            "该入口不接受参数",
            'exec "$CLAUDE_WRAPPER"',
        ):
            self.assertIn(fragment, text)
        for fragment in (
            "--dangerously-skip-permissions",
            "bypassPermissions",
            '"$@"',
            "MONTAGE_PYTHON_BIN",
            "MONTAGE_VISION_CHECK_SCRIPT",
            "eval ",
        ):
            self.assertNotIn(fragment, text)

    def test_fixture_captures_fixed_argv_with_prompt_last_no_user_args(self) -> None:
        ws, capture, bin_dir = self._make_workspace_fixture("start_resolve_agent.sh")
        proc = self._run_script(ws, "start_resolve_agent.sh", capture, bin_dir, [])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(capture.is_file(), proc.stdout + proc.stderr)
        prompt = startup_prompt((ws / "start_resolve_agent.sh").read_text(encoding="utf-8"))
        argv = self._captured_argv(capture)
        self.assertEqual(argv, self._expected_main_argv(ws, prompt))
        for token in ("--permission-mode", "--setting-sources", "--mcp-config", "--strict-mcp-config"):
            self.assertEqual(argv.count(token), 1)
        self.assertEqual(argv[-1], prompt)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("bypassPermissions", argv)

    def test_fixture_launch_resolve_keeps_claude_argv_unchanged(self) -> None:
        ws, capture, bin_dir = self._make_workspace_fixture("start_resolve_agent.sh")
        proc = self._run_script(ws, "start_resolve_agent.sh", capture, bin_dir, [])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv_no_args = self._captured_argv(capture)
        proc = self._run_script(
            ws, "start_resolve_agent.sh", capture, bin_dir, ["--launch-resolve"]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv_resolve = self._captured_argv(capture)
        self.assertEqual(argv_resolve, argv_no_args)
        prompt = startup_prompt((ws / "start_resolve_agent.sh").read_text(encoding="utf-8"))
        self.assertEqual(argv_resolve[-1], prompt)

    def test_fixture_rejects_adversarial_flags_without_calling_claude(self) -> None:
        for args in ADVERSARIAL_ARGS:
            with self.subTest(args=args):
                ws, capture, bin_dir = self._make_workspace_fixture(
                    "start_resolve_agent.sh"
                )
                proc = self._run_script(
                    ws, "start_resolve_agent.sh", capture, bin_dir, list(args)
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(
                    capture.is_file(), f"claude was called for {args}: {proc.stdout}"
                )
                self.assertIn("不支持的参数", proc.stderr)

    def test_fixture_official_vision_fixed_argv_and_rejects_args(self) -> None:
        script_name = "start_resolve_agent_official_vision.sh"
        ws, capture, bin_dir = self._make_workspace_fixture(script_name)
        proc = self._run_script(ws, script_name, capture, bin_dir, [])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(capture.is_file(), proc.stdout + proc.stderr)
        self.assertEqual(self._captured_argv(capture), self._expected_official_argv(ws))
        for args in (
            ["--permission-mode", "bypassPermissions"],
            ["--dangerously-skip-permissions"],
            ["--mcp-config", "/tmp/evil.json"],
        ):
            with self.subTest(args=args):
                ws2, capture2, bin_dir2 = self._make_workspace_fixture(script_name)
                proc = self._run_script(ws2, script_name, capture2, bin_dir2, list(args))
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(capture2.is_file(), f"claude was called for {args}")
                self.assertIn("该入口不接受参数", proc.stderr)

    def test_first_user_message_routes_four_entries_exactly_once(self) -> None:
        prompt = startup_prompt(START_SCRIPT.read_text(encoding="utf-8"))
        for label in FOUR_ENTRY_LABELS:
            self.assertEqual(prompt.count(label), 1)
        self.assertIn("请回复 1、2、3 或 4", prompt)
        for fragment in LEGACY_TWO_CHOICE_FRAGMENTS:
            self.assertNotIn(fragment, prompt)
        self.assertNotIn("Codex", prompt)
        self.assertNotIn("DeepSeek", prompt)

    def test_first_user_message_exposes_three_production_profiles(self) -> None:
        prompt = startup_prompt(START_SCRIPT.read_text(encoding="utf-8"))
        for profile in PRODUCTION_PROFILES:
            self.assertIn(profile, prompt)
        self.assertIn("不承诺生产执行", prompt)

    def test_first_user_message_keeps_windows_read_only_and_mac_primary_edit_side(self) -> None:
        prompt = startup_prompt(START_SCRIPT.read_text(encoding="utf-8"))
        self.assertIn("Windows 只读索引提供语义证据", prompt)
        self.assertIn("Mac 是主剪辑端", prompt)

    def test_first_user_message_keeps_local_index_as_explicit_maintenance_only(self) -> None:
        prompt = startup_prompt(START_SCRIPT.read_text(encoding="utf-8"))
        self.assertIn("显式要求维护本地语义索引", prompt)
        self.assertIn("这不是默认剪辑入口", prompt)
        self.assertNotIn("5.", prompt)

    def test_claude_rules_ask_input_directory_only_inside_explicit_index_maintenance(self) -> None:
        text = CLAUDE_RULES.read_text(encoding="utf-8")
        self.assertIn(
            "When the user explicitly asks to build or maintain a local semantic index, ask\n"
            "for the input directory",
            text,
        )
        self.assertIn("After the user\nprovides that directory, ask whether still images should be included", text)
        self.assertIn("Then ask\nfor frame sampling strength", text)
        self.assertIn("`快速` -> `economy`", text)
        self.assertIn("`标准` -> `standard`", text)
        self.assertIn("`深度` -> `deep`", text)
        self.assertIn("Do not choose on the\nuser's behalf", text)
        self.assertNotIn("After the user chooses a mode, ask for the input directory", text)

    def test_claude_rules_map_explicit_index_maintenance_to_the_dual_model_pipeline(self) -> None:
        text = CLAUDE_RULES.read_text(encoding="utf-8")
        for fragment in (
            "--sampling-intensity standard",
            "--vision required",
            "--model qwen3-vl:8b-instruct",
            "--machine-review required",
            "--review-model gemma4:12b",
            "--review-frame-policy all",
            "--review-escalation original",
            "--required-status machine_reviewed",
        ):
            self.assertIn(fragment, text)

    def test_claude_rules_keep_windows_read_only_and_mac_primary_edit_side(self) -> None:
        text = CLAUDE_RULES.read_text(encoding="utf-8")
        self.assertIn("read-only producer of semantic evidence", text)
        self.assertIn("primary\nediting side", text)
        self.assertIn("Do not rebuild or mutate this database on the Mac", text)

    def test_claude_rules_keep_local_index_as_explicit_maintenance_only(self) -> None:
        text = CLAUDE_RULES.read_text(encoding="utf-8")
        self.assertIn("## Local semantic index maintenance (explicit request only)", text)
        self.assertIn("not a default entry for ambiguous editing requests", text)
        for fragment in LEGACY_TWO_CHOICE_FRAGMENTS + ("present exactly two workflow choices",):
            self.assertNotIn(fragment, text)

    def test_claude_rules_lock_reference_commit_loop_and_order(self) -> None:
        text = CLAUDE_RULES.read_text(encoding="utf-8")
        for tool in REFERENCE_LOOP_TOOLS:
            self.assertIn(tool, text)
        positions = [text.index(tool) for tool in REFERENCE_LOOP_TOOLS]
        self.assertEqual(positions, sorted(positions))
        for fragment in (
            "mechanical_analysis_path",
            "interpretations_json",
            "reference_frame_review_path",
            "frame_review_path",
            "await_approval:intake",
        ):
            self.assertIn(fragment, text)

    def test_claude_rules_reference_commit_negative_boundaries(self) -> None:
        text = CLAUDE_RULES.read_text(encoding="utf-8")
        for fragment in (
            "not asking the user to hand-write or pick a",
            "structure_coverage_hash_gate_only",
            "not a second vision model",
            "not a human review",
            "audio_not_reviewed",
            "montage_attach_phase17_review",
            "advanced/recovery-compatibility",
            "no longer the main path",
            "Resolve safety rules still apply",
        ):
            self.assertIn(fragment, text)

    def test_canonical_skill_branches_visual_path_and_locks_gates(self) -> None:
        text = CANONICAL_SKILL.read_text(encoding="utf-8")
        positions = [text.index(tool) for tool in REFERENCE_LOOP_TOOLS]
        self.assertEqual(positions, sorted(positions))
        lowered = text.lower()
        for fragment in (
            "inspect_local_frame",
            "inspect_local_frames",
            "8-15",
            "structure_coverage_hash_gate_only",
            "await_approval:intake",
            "audio_not_reviewed",
            "montage_attach_phase17_review",
            "not a second vision model",
            "never claim image visibility",
            "not permission to copy protected footage",
        ):
            self.assertIn(fragment, text)
        self.assertIn("qwen", lowered)
        self.assertIn("gemma", lowered)

    def test_claude_discovery_skill_keeps_reference_commit_primary_path(self) -> None:
        text = CLAUDE_DISCOVERY_SKILL.read_text(encoding="utf-8")
        positions = [text.index(tool) for tool in REFERENCE_LOOP_TOOLS]
        self.assertEqual(positions, sorted(positions))
        for fragment in (
            "await_approval:intake",
            "structure_coverage_hash_gate_only",
            "montage_attach_phase17_review",
            "recovery-compatibility only",
        ):
            self.assertIn(fragment, text)


if __name__ == "__main__":
    unittest.main()
