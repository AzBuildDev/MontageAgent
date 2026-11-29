#!/usr/bin/env python3
"""Validate the local Claude/Resolve workflow wiring and visual-analysis gates."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEGACY_PATH = Path(
    os.environ.get("MONTAGE_LEGACY_WORKSPACE", str(PROJECT_ROOT.with_name("MontageAgent-legacy")))
)
ANALYSIS_ROOT = Path(
    os.environ.get(
        "MONTAGE_ANALYSIS_ROOT",
        str(Path.home() / "Documents" / "davinci-resolve-mcp-analysis"),
    )
)
GLOBAL_ANALYSIS_REGISTRY = ANALYSIS_ROOT.parent / "analysis_registry.json"
AUDIT_DIR = PROJECT_ROOT / "content_analysis_runs/visual_quality_strict_v2_20260715"
AUDIT_JSON = AUDIT_DIR / "visual_quality_audit.json"
REVIEW_BATCHES_DIR = AUDIT_DIR / "review_batches"
SEMANTIC_SPOT_CHECK = AUDIT_DIR / "semantic_spot_check.json"
SETTINGS_JSON = PROJECT_ROOT / ".claude/settings.local.json"
START_SCRIPT = PROJECT_ROOT / "start_resolve_agent.sh"
OFFICIAL_VISION_START_SCRIPT = PROJECT_ROOT / "start_resolve_agent_official_vision.sh"
MCP_CONFIG = PROJECT_ROOT / ".claude" / "montage-mcp.json"
SEMANTIC_MATCH_SCRIPT = PROJECT_ROOT / "scripts/check_semantic_resolve_match.py"
CHECK_SCRIPT = PROJECT_ROOT / "check_resolve_pro_connection.py"
PYTHON_BIN = PROJECT_ROOT / "vendor/davinci-resolve-mcp/venv/bin/python"
OFFICIAL_CLAUDE_WRAPPER = PROJECT_ROOT / "scripts/with_official_claude_env.sh"
LOCAL_VISION_CHECK = PROJECT_ROOT / "scripts/check_local_vision.py"
LOCAL_VISION_HOOK = PROJECT_ROOT / ".claude/hooks/require_local_vision.py"
GENERATOR_MODEL = "qwen3-vl:8b-instruct"
REVIEW_MODEL = "gemma4:12b"
TARGETED_REPAIR_CLIPS = {
    "DJI_20260112151149_0230_D.MP4",
    "ZJN_1671.MP4",
}
FLOW_TEST_CLIPS = {
    "A001_01111543_C038.mov",
    "ZJN_1797.MP4",
}
REQUIRED_VERIFIED_CLIPS = TARGETED_REPAIR_CLIPS | FLOW_TEST_CLIPS
CLAUDE_VISION_CANARY_FRAME = (
    ANALYSIS_ROOT
    / "clips/zjn_1797.mp4-08b10b1bae5a/frames/review_1920/sampled_0007.jpg"
)
CLAUDE_VISION_CANARY_EXPECTED = (
    "snow",
    "night",
    "headlight",
    "utility",
    "lb-1801",
)
CLAUDE_VISION_CANARY_FORBIDDEN = (
    "indoor",
    "person",
    "people",
    "greenery",
    "daylight",
    "interior",
)


class CheckResult:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.notes: list[str] = []

    def ok(self, message: str) -> None:
        self.notes.append(f"OK: {message}")

    def warn(self, message: str) -> None:
        self.warnings.append(f"WARN: {message}")

    def fail(self, message: str) -> None:
        self.errors.append(f"FAIL: {message}")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def run_command(args: list[str], cwd: Path) -> tuple[int, str]:
    proc = subprocess.run(args, cwd=cwd, text=True, capture_output=True, check=False)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def run_command_with_timeout(args: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        output = ((exc.stdout or "") + (exc.stderr or "")).strip()
        return 124, output or f"timed out after {timeout}s"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def check_paths(result: CheckResult) -> None:
    if PROJECT_ROOT.is_dir():
        result.ok(f"project root exists: {PROJECT_ROOT}")
    else:
        result.fail(f"project root missing: {PROJECT_ROOT}")

    if LEGACY_PATH.is_symlink() and LEGACY_PATH.resolve() == PROJECT_ROOT:
        result.ok(f"legacy symlink points to project root: {LEGACY_PATH}")
    else:
        result.fail(f"legacy path is not the expected symlink: {LEGACY_PATH}")

    if ANALYSIS_ROOT.is_dir():
        result.ok(f"analysis root exists: {ANALYSIS_ROOT}")
    else:
        result.fail(f"analysis root missing: {ANALYSIS_ROOT}")

    if not GLOBAL_ANALYSIS_REGISTRY.is_file():
        result.fail(f"global analysis registry missing: {GLOBAL_ANALYSIS_REGISTRY}")
    else:
        registry = read_json(GLOBAL_ANALYSIS_REGISTRY)
        entries = registry.get("entries") if isinstance(registry, dict) else None
        roots = {
            str(Path(str(entry.get("project_root"))).expanduser().resolve())
            for entry in entries or []
            if isinstance(entry, dict) and entry.get("project_root")
        }
        if roots == {str(ANALYSIS_ROOT)}:
            result.ok(f"global analysis registry has one current project root: {ANALYSIS_ROOT}")
        else:
            result.fail(f"global analysis registry contains unexpected project roots: {sorted(roots)}")


def check_start_script(result: CheckResult) -> None:
    if not START_SCRIPT.is_file():
        result.fail(f"start script missing: {START_SCRIPT}")
        return
    text = START_SCRIPT.read_text(encoding="utf-8")
    required = [
        "check_local_vision.py",
        GENERATOR_MODEL,
        REVIEW_MODEL,
        "--permission-mode dontAsk",
        "--setting-sources project,local",
        "--mcp-config",
        "--strict-mcp-config",
        "montage-mcp.json",
        "不支持的参数",
        "创建剪辑（create）",
        "素材发现（discover）",
        "参考复刻（remake）",
        "混合剪辑（hybrid）",
        "story_montage",
        "talking_head",
        "clip_factory",
        "显式要求维护本地语义索引",
    ]
    missing = [needle for needle in required if needle not in text]
    if missing:
        result.fail(f"start script missing required launch fragments: {missing}")
    else:
        result.ok("start script launches the four-entry Montage Agent chooser")
    forbidden = [
        "基于目录素材剪辑",
        "仅建立素材语义索引",
        "请回复 1 或 2",
        "--dangerously-skip-permissions",
        "bypassPermissions",
        '"$@"',
        "MONTAGE_PYTHON_BIN",
        "MONTAGE_VISION_CHECK_SCRIPT",
    ]
    hits = [needle for needle in forbidden if needle in text]
    if hits:
        result.fail(f"start script still contains forbidden routing or bypass fragments: {hits}")
    else:
        result.ok("start script has no legacy routing or permission-bypass fragments")
    if MCP_CONFIG.is_file():
        result.ok(f"dedicated Montage MCP config exists: {MCP_CONFIG}")
    else:
        result.fail(f"dedicated Montage MCP config missing: {MCP_CONFIG}")
    if "check_resolve_pro_connection.py" in text and "--launch-resolve" in text:
        result.ok("start script keeps optional Resolve launch compatibility")
    else:
        result.fail("start script does not expose optional Resolve launch compatibility")
    if SEMANTIC_MATCH_SCRIPT.is_file():
        result.ok(f"semantic index / Resolve match checker exists: {SEMANTIC_MATCH_SCRIPT}")
    else:
        result.fail(f"semantic index / Resolve match checker missing: {SEMANTIC_MATCH_SCRIPT}")
    if START_SCRIPT.stat().st_mode & 0o111:
        result.ok("start script is executable")
    else:
        result.fail("start script is not executable")


def check_official_vision_start_script(result: CheckResult) -> None:
    if not OFFICIAL_VISION_START_SCRIPT.is_file():
        result.fail(f"official vision start script missing: {OFFICIAL_VISION_START_SCRIPT}")
        return
    text = OFFICIAL_VISION_START_SCRIPT.read_text(encoding="utf-8")
    required = [
        "--model sonnet",
        "--permission-mode dontAsk",
        "--setting-sources project,local",
        "--mcp-config",
        "--strict-mcp-config",
        "montage-mcp.json",
        'exec "$CLAUDE_WRAPPER"',
        "该入口不接受参数",
    ]
    missing = [needle for needle in required if needle not in text]
    if missing:
        result.fail(f"official vision start script missing required launch fragments: {missing}")
    else:
        result.ok("official vision start script binds the safe fixed Claude args")
    forbidden = [
        "--dangerously-skip-permissions",
        "bypassPermissions",
        "eval ",
        '"$@"',
        "MONTAGE_PYTHON_BIN",
        "MONTAGE_VISION_CHECK_SCRIPT",
    ]
    hits = [needle for needle in forbidden if needle in text]
    if hits:
        result.fail(f"official vision start script contains forbidden permission-bypass fragments: {hits}")
    else:
        result.ok("official vision start script has no permission-bypass fragments")
    if MCP_CONFIG.is_file():
        result.ok(f"official vision entry uses the dedicated Montage MCP config: {MCP_CONFIG}")
    else:
        result.fail(f"dedicated Montage MCP config missing: {MCP_CONFIG}")
    if OFFICIAL_VISION_START_SCRIPT.stat().st_mode & 0o111:
        result.ok("official vision start script is executable")
    else:
        result.fail("official vision start script is not executable")


def check_claude_settings(result: CheckResult) -> None:
    if not SETTINGS_JSON.is_file():
        result.warn(f"Claude local settings not found: {SETTINGS_JSON}")
        return
    settings_text = SETTINGS_JSON.read_text(encoding="utf-8")
    try:
        settings = json.loads(settings_text)
    except json.JSONDecodeError as exc:
        result.fail(f"Claude settings JSON is invalid: {exc}")
        return
    allow = settings.get("permissions", {}).get("allow", [])
    if not isinstance(allow, list):
        result.fail("Claude settings permissions.allow is not a list")
        return
    legacy_hits = [entry for entry in allow if "mcp__davinci-resolve__" in str(entry)]
    old_path_hits = [entry for entry in allow if str(LEGACY_PATH) in str(entry)]
    if legacy_hits:
        result.fail(f"Claude settings still allow legacy MCP tools: {legacy_hits}")
    else:
        result.ok("Claude settings do not allow legacy davinci-resolve MCP tools")
    if old_path_hits:
        result.fail(f"Claude settings still contain old path commands: {old_path_hits}")
    else:
        result.ok("Claude settings do not contain old-path commands")
    for required in (
        "mcp__davinci-resolve-pro__resolve_control",
        "mcp__davinci-resolve-pro__media_analysis",
    ):
        if required in allow:
            result.ok(f"Claude settings allow current tool: {required}")
        else:
            result.warn(f"Claude settings do not explicitly allow current tool: {required}")
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    hook_text = json.dumps(hooks, ensure_ascii=False)
    if "PreToolUse" in hooks and "require_local_vision.py" in hook_text and '"Read"' in hook_text:
        result.ok("Claude settings block direct image Read and route pixels through local vision")
    else:
        result.fail("Claude settings are missing the Read -> local vision guard")
    if LOCAL_VISION_HOOK.is_file():
        result.ok(f"local vision Read guard exists: {LOCAL_VISION_HOOK}")
    else:
        result.fail(f"local vision Read guard missing: {LOCAL_VISION_HOOK}")


def check_claude_route(result: CheckResult) -> None:
    environment = dict(os.environ)
    if SETTINGS_JSON.is_file():
        settings = json.loads(SETTINGS_JSON.read_text(encoding="utf-8"))
        environment.update(settings.get("env", {}))
    base_url = environment.get("ANTHROPIC_BASE_URL", "")
    model = environment.get("ANTHROPIC_MODEL", "")
    sonnet = environment.get("ANTHROPIC_DEFAULT_SONNET_MODEL", "")
    if (
        base_url.rstrip("/") == "https://api.deepseek.com/anthropic"
        and model == "deepseek-flash"
        and environment.get("MONTAGE_NATIVE_VISION") == "deepseek-flash"
    ):
        result.ok(
            "DeepSeek V4.1 Flash native supplemental vision is configured; "
            "reuse indexed evidence first; canonical local review gates remain unchanged"
        )
        return
    if "deepseek" in base_url.lower() or "deepseek" in model.lower() or "deepseek" in sonnet.lower():
        result.ok(
            "Claude Code is routed through DeepSeek; treat it as text/code orchestration only, "
            "not as a trusted visual-analysis worker"
        )
        return
    if base_url:
        result.warn(f"Claude Code uses a custom Anthropic-compatible route: {base_url}")
    else:
        result.ok("Claude Code does not expose a custom ANTHROPIC_BASE_URL in this shell")


def check_mcp(result: CheckResult, skip_mcp: bool) -> None:
    if skip_mcp:
        result.warn("skipped Claude MCP health check")
        return
    code, output = run_command(["claude", "mcp", "list"], PROJECT_ROOT)
    if code != 0:
        result.fail(f"claude mcp list failed: {output}")
        return
    pro = f"davinci-resolve-pro: {PYTHON_BIN} {PROJECT_ROOT}/vendor/davinci-resolve-mcp/src/server.py"
    advanced = f"davinci-resolve-advanced: node {PROJECT_ROOT}/vendor/davinci-resolve-mcp/bin/davinci-resolve-advanced-mcp.mjs"
    if pro in output and "✔ Connected" in output:
        result.ok("davinci-resolve-pro MCP is connected from the project path")
    else:
        result.fail("davinci-resolve-pro MCP is not connected from the expected project path")
    if advanced in output and "✔ Connected" in output:
        result.ok("davinci-resolve-advanced MCP is connected from the project path")
    else:
        result.fail("davinci-resolve-advanced MCP is not connected from the expected project path")


def check_local_vision(result: CheckResult, run_canary: bool) -> None:
    if not LOCAL_VISION_CHECK.is_file():
        result.fail(f"local vision readiness script missing: {LOCAL_VISION_CHECK}")
        return
    payloads: dict[str, dict[str, Any]] = {}
    for model in (GENERATOR_MODEL, REVIEW_MODEL):
        args = [str(PYTHON_BIN), str(LOCAL_VISION_CHECK), "--model", model]
        timeout = 20
        if run_canary and model == GENERATOR_MODEL:
            if not CLAUDE_VISION_CANARY_FRAME.is_file():
                result.fail(f"local vision canary frame missing: {CLAUDE_VISION_CANARY_FRAME}")
                return
            args.extend([
                "--probe-image",
                str(CLAUDE_VISION_CANARY_FRAME),
                "--prompt",
                "Describe only visible pixels. Pay special attention to weather, time of day, road objects, lights, utility structures, and legible text.",
            ])
            timeout = 360
        code, output = run_command_with_timeout(args, PROJECT_ROOT, timeout=timeout)
        if code != 0:
            result.fail(f"local Ollama vision check failed for {model}: {output[:1200]}")
            continue
        try:
            payload = json.loads(output)
        except json.JSONDecodeError as exc:
            result.fail(f"local vision check returned non-JSON output for {model}: {exc}: {output[:500]}")
            continue
        if payload.get("local_only") is not True:
            result.fail(f"local vision endpoint is not proven loopback-only for {model}: {payload}")
            continue
        payloads[model] = payload
        result.ok(f"local Ollama vision ready: model={model}, endpoint={payload.get('endpoint')}")
    if len(payloads) != 2 or not run_canary:
        return
    payload = payloads[GENERATOR_MODEL]
    observation = payload.get("observation") if isinstance(payload.get("observation"), dict) else {}
    text = json.dumps(observation, ensure_ascii=False).lower()
    expected_hits = [needle for needle in CLAUDE_VISION_CANARY_EXPECTED if needle in text]
    forbidden_hits = [needle for needle in CLAUDE_VISION_CANARY_FORBIDDEN if needle in text]
    if len(expected_hits) < 2:
        result.fail(
            "local vision canary missed expected frame evidence "
            f"{CLAUDE_VISION_CANARY_EXPECTED}; hits={expected_hits}; observation={observation}"
        )
    if forbidden_hits:
        result.fail(
            f"local vision canary hallucinated contradictory content {forbidden_hits}: {observation}"
        )
    if len(expected_hits) >= 2 and not forbidden_hits:
        metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
        result.ok(
            f"local vision canary passed: evidence={expected_hits}, wall_time_ms={metrics.get('wall_time_ms')}"
        )


def check_resolve_api(result: CheckResult, skip_resolve: bool) -> None:
    if skip_resolve:
        result.warn("skipped Resolve scripting API check")
        return
    if not PYTHON_BIN.is_file() or not CHECK_SCRIPT.is_file():
        result.fail("Resolve check dependencies are missing")
        return
    code, output = run_command([str(PYTHON_BIN), str(CHECK_SCRIPT)], PROJECT_ROOT)
    if code != 0:
        result.fail(f"Resolve scripting API check failed: {output}")
        return
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        result.fail(f"Resolve scripting API returned non-JSON output: {output}")
        return
    if payload.get("ok") is True:
        result.ok(
            "Resolve scripting API connected: "
            f"{payload.get('product_name')} {payload.get('version')}, "
            f"project={payload.get('current_project')!r}, timeline={payload.get('current_timeline')!r}"
        )
    else:
        result.fail(f"Resolve scripting API is not ready: {payload}")


def audit_clip_rows(audit: dict[str, Any]) -> list[dict[str, Any]]:
    rows = audit.get("clips")
    return rows if isinstance(rows, list) else []


def check_audit(result: CheckResult, story_ready: bool) -> None:
    if not AUDIT_JSON.is_file():
        result.fail(f"audit JSON missing: {AUDIT_JSON}")
        return
    audit = read_json(AUDIT_JSON)
    rows = audit_clip_rows(audit)
    counts = audit.get("counts") if isinstance(audit.get("counts"), dict) else {}
    clip_count = audit.get("clip_count")
    if len(rows) == clip_count == sum(int(value) for value in counts.values()):
        result.ok(f"audit count is internally consistent: {clip_count} clips")
    else:
        result.fail(f"audit count mismatch: clip_count={clip_count}, rows={len(rows)}, counts={counts}")
    result.ok(f"audit counts: {counts}")

    by_name = {str(row.get("clip_name")): row for row in rows}
    missing_targets = REQUIRED_VERIFIED_CLIPS - set(by_name)
    if missing_targets:
        result.fail(f"targeted repair clips missing from audit: {sorted(missing_targets)}")

    blocked_rows = []
    for row in rows:
        quality = row.get("quality") if isinstance(row.get("quality"), dict) else {}
        if quality.get("status") == "semantic_mismatch":
            blocked_rows.append(row)
    blocked_names = {str(row.get("clip_name")) for row in blocked_rows}
    verified_targets = []
    still_blocked_targets = []
    for name in sorted(REQUIRED_VERIFIED_CLIPS & set(by_name)):
        quality = by_name[name].get("quality") if isinstance(by_name[name].get("quality"), dict) else {}
        status = quality.get("status")
        if status == "verified":
            verified_targets.append(name)
        elif status == "semantic_mismatch":
            still_blocked_targets.append(name)
        else:
            result.warn(f"targeted repair clip is not verified yet: {name} status={status}")
    if verified_targets:
        result.ok(f"targeted repair clips verified: {verified_targets}")
    if still_blocked_targets:
        result.ok(f"targeted repair clips still explicitly blocked: {still_blocked_targets}")

    for row in blocked_rows:
        clip_dir = Path(str(row.get("clip_dir") or ""))
        sidecar = clip_dir / "quality_verification.json"
        if not sidecar.is_file():
            result.fail(f"blocked clip has no sidecar: {row.get('clip_name')}")
            continue
        sidecar_payload = read_json(sidecar)
        if sidecar_payload.get("status") == "semantic_mismatch" and sidecar_payload.get("passed") is False:
            result.ok(f"sidecar preserves semantic_mismatch: {row.get('clip_name')}")
        else:
            result.fail(f"sidecar does not preserve semantic_mismatch: {sidecar}")

    if story_ready and any(status != "verified" for status in counts):
        result.fail(f"story-ready gate failed; non-verified statuses remain: {counts}")
    elif not story_ready and counts.get("semantic_mismatch", 0):
        result.warn("story/edit-outline gate remains blocked by semantic_mismatch clips")


def check_review_batches(result: CheckResult) -> None:
    batches_dir = REVIEW_BATCHES_DIR
    if not batches_dir.is_dir():
        result.fail(f"review batch directory missing: {batches_dir}")
        return
    queued_dirs: dict[str, str] = {}
    duplicate_dirs: set[str] = set()
    for path in sorted(batches_dir.glob("batch_*.json")):
        payload = read_json(path)
        clips = payload.get("clips")
        if not isinstance(clips, list):
            result.fail(f"review batch has no clips list: {path}")
            continue
        if payload.get("clip_count") != len(clips) or not 1 <= len(clips) <= 15:
            result.fail(f"review batch clip_count is invalid: {path}")
        for clip in clips:
            if not isinstance(clip, dict):
                result.fail(f"review batch contains a non-object clip entry: {path}")
                continue
            clip_dir = str(clip.get("clip_dir") or "").strip()
            frame_paths = clip.get("frame_paths")
            if not clip_dir:
                result.fail(f"review batch entry has no clip_dir: {path}")
                continue
            if clip_dir in queued_dirs:
                duplicate_dirs.add(clip_dir)
            queued_dirs[clip_dir] = str(path)
            if not isinstance(frame_paths, list) or not frame_paths:
                result.fail(f"review batch entry has no frame_paths: {clip.get('clip_name')} in {path}")
                continue
            missing_frames = [frame_path for frame_path in frame_paths if not Path(str(frame_path)).is_file()]
            if missing_frames:
                result.fail(f"review batch entry references missing frames: {clip.get('clip_name')} in {path}")
    if duplicate_dirs:
        result.fail(f"review batches contain duplicate clip directories: {len(duplicate_dirs)}")
    audit = read_json(AUDIT_JSON) if AUDIT_JSON.is_file() else {}
    rows = audit_clip_rows(audit) if isinstance(audit, dict) else []
    expected_dirs = {
        str(row.get("clip_dir") or "")
        for row in rows
        if isinstance(row.get("quality"), dict)
        and (row.get("quality") or {}).get("status") not in {"verified", "requires_resample"}
    }
    expected_dirs.discard("")
    queued = set(queued_dirs)
    missing = expected_dirs - queued
    extra = queued - expected_dirs
    if missing:
        result.fail(f"non-verified clips missing from review batches: {len(missing)}")
    if extra:
        result.fail(f"verified/resample clips incorrectly present in review batches: {len(extra)}")
    if not missing and not extra and not duplicate_dirs:
        result.ok(f"review batches cover every queued non-verified clip exactly once: {len(queued)} clips")

    status_by_name = {
        str(row.get("clip_name")): (row.get("quality") or {}).get("status")
        for row in rows
        if isinstance(row.get("quality"), dict)
    }
    for name in sorted(REQUIRED_VERIFIED_CLIPS):
        if status_by_name.get(name) == "verified":
            result.ok(f"required verified clip is excluded from review batches: {name}")
        else:
            result.fail(f"required verified clip lost verified status: {name}")


def check_semantic_spot_check(result: CheckResult) -> None:
    if not SEMANTIC_SPOT_CHECK.is_file():
        result.fail(f"independent semantic spot check missing: {SEMANTIC_SPOT_CHECK}")
        return
    payload = read_json(SEMANTIC_SPOT_CHECK)
    if payload.get("status") != "passed" or payload.get("semantic_mismatch") is not False:
        result.fail(f"independent semantic spot check did not pass: {SEMANTIC_SPOT_CHECK}")
        return
    selection = payload.get("selection") if isinstance(payload.get("selection"), dict) else {}
    selected_name = str(selection.get("clip_name") or "")
    audit = read_json(AUDIT_JSON) if AUDIT_JSON.is_file() else {}
    verified_names = {
        str(row.get("clip_name"))
        for row in audit_clip_rows(audit) if isinstance(audit, dict)
        if isinstance(row.get("quality"), dict) and (row.get("quality") or {}).get("status") == "verified"
    }
    if not selected_name or selected_name not in verified_names:
        result.fail(f"semantic spot check target is not currently verified: {selected_name!r}")
        return
    frames = payload.get("frames")
    if not isinstance(frames, list) or len(frames) < 3:
        result.fail("semantic spot check must contain at least three independently reviewed frames")
        return
    frame_paths = [Path(str(frame.get("frame_path") or "")) for frame in frames if isinstance(frame, dict)]
    if len(frame_paths) != len(frames) or any(not path.is_file() for path in frame_paths):
        result.fail("semantic spot check references missing or malformed frame paths")
        return
    checks = payload.get("checks") if isinstance(payload.get("checks"), dict) else {}
    if not checks or any(value != "pass" for value in checks.values()):
        result.fail(f"semantic spot check contains a failed or incomplete dimension: {checks}")
        return
    result.ok(f"independent semantic spot check passed: {selected_name}, {len(frames)} frames")


def check_stale_reports(result: CheckResult) -> None:
    audit_status: dict[str, Any] = {}
    if AUDIT_JSON.is_file():
        audit = read_json(AUDIT_JSON)
        if isinstance(audit, dict):
            for row in audit_clip_rows(audit):
                quality = row.get("quality") if isinstance(row.get("quality"), dict) else {}
                audit_status[str(row.get("clip_name"))] = quality.get("status")
    stale_paths = [
        ANALYSIS_ROOT / "visual_quality_audit.md",
        ANALYSIS_ROOT / "verified_visual_report.md",
    ]
    root_audit_path = ANALYSIS_ROOT / "visual_quality_audit.json"
    if root_audit_path.is_file() and AUDIT_JSON.is_file():
        root_audit = read_json(root_audit_path)
        current_audit = read_json(AUDIT_JSON)
        root_signature = (root_audit.get("clip_count"), root_audit.get("counts"))
        current_signature = (current_audit.get("clip_count"), current_audit.get("counts"))
        if root_signature == current_signature:
            result.ok("analysis-root and project audit counts are synchronized")
        else:
            result.fail(
                "analysis-root audit is stale: "
                f"root={root_signature}, current={current_signature}"
            )
    for path in stale_paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        suspicious = [
            name for name in TARGETED_REPAIR_CLIPS
            if audit_status.get(name) != "verified" and f"| {name} | verified |" in text
        ]
        if suspicious:
            result.warn(f"stale analysis-root report marks blocked clips as verified: {path} -> {suspicious}")


def check_claude_vision_canary(result: CheckResult) -> None:
    """Probe whether Claude Code can actually read local image pixels.

    This is intentionally not part of the default infrastructure check because
    it spends model budget and can take a minute or two. Run it before assigning
    Claude Code as the visual-analysis worker for a review batch.
    """
    if not CLAUDE_VISION_CANARY_FRAME.is_file():
        result.fail(f"Claude vision canary frame missing: {CLAUDE_VISION_CANARY_FRAME}")
        return
    if not OFFICIAL_CLAUDE_WRAPPER.is_file() or not (OFFICIAL_CLAUDE_WRAPPER.stat().st_mode & 0o111):
        result.fail(f"official Claude wrapper missing or not executable: {OFFICIAL_CLAUDE_WRAPPER}")
        return
    prompt = (
        "视觉能力 canary：必须实际读取这张本地图片的像素，不允许根据路径、文件名、目录或元数据猜测。"
        "只输出 JSON：{\"saw_image\": true/false, \"visible_facts\": [\"...\"], "
        "\"uncertainty\": \"...\"}。如果不能看到图片像素，saw_image=false。"
        f"图片路径：{CLAUDE_VISION_CANARY_FRAME}"
    )
    code, output = run_command_with_timeout(
        [
            str(OFFICIAL_CLAUDE_WRAPPER),
            "-p",
            "--model",
            "sonnet",
            "--permission-mode",
            "bypassPermissions",
            "--dangerously-skip-permissions",
            "--allowedTools",
            "Read",
            "--output-format",
            "json",
            prompt,
        ],
        PROJECT_ROOT,
        timeout=210,
    )
    if code != 0:
        result.fail(f"Claude vision canary command failed: {output}")
        return
    try:
        envelope = json.loads(output)
    except json.JSONDecodeError as exc:
        result.fail(f"Claude vision canary returned non-JSON output: {exc}: {output[:500]}")
        return
    model_usage = envelope.get("modelUsage") if isinstance(envelope, dict) else {}
    model_names = sorted(model_usage.keys()) if isinstance(model_usage, dict) else []
    if model_names and not any("claude" in name.lower() or "sonnet" in name.lower() for name in model_names):
        result.fail(f"Claude vision canary did not run on a Claude/Sonnet model: {model_names}")

    raw_result = str(envelope.get("result") or "") if isinstance(envelope, dict) else ""
    parseable_result = raw_result.strip()
    if parseable_result.startswith("```"):
        lines = parseable_result.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        parseable_result = "\n".join(lines).strip()
    try:
        payload = json.loads(parseable_result)
    except json.JSONDecodeError:
        payload = {"raw_result": raw_result}
    text = json.dumps(payload, ensure_ascii=False).lower()
    expected_hits = [needle for needle in CLAUDE_VISION_CANARY_EXPECTED if needle in text]
    forbidden_hits = [needle for needle in CLAUDE_VISION_CANARY_FORBIDDEN if needle in text]
    saw_image = payload.get("saw_image") if isinstance(payload, dict) else None
    if saw_image is not True:
        result.fail(f"Claude vision canary did not claim image visibility: {payload}")
    if len(expected_hits) < 2:
        result.fail(
            "Claude vision canary missed expected frame evidence "
            f"{CLAUDE_VISION_CANARY_EXPECTED}; hits={expected_hits}; output={raw_result[:800]}"
        )
    if forbidden_hits:
        result.fail(
            "Claude vision canary hallucinated contradictory content "
            f"{forbidden_hits}; output={raw_result[:800]}"
        )
    if len(expected_hits) >= 2 and not forbidden_hits and saw_image is True:
        result.ok(f"Claude vision canary passed with expected evidence: {expected_hits}")


def print_result(result: CheckResult) -> int:
    for line in result.notes:
        print(line)
    for line in result.warnings:
        print(line)
    for line in result.errors:
        print(line)
    if result.errors:
        print(f"SUMMARY: failed with {len(result.errors)} error(s), {len(result.warnings)} warning(s)")
        return 1
    print(f"SUMMARY: passed infrastructure checks with {len(result.warnings)} warning(s)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-mcp", action="store_true", help="Do not run `claude mcp list`.")
    parser.add_argument("--skip-resolve", action="store_true", help="Do not check the Resolve scripting API.")
    parser.add_argument(
        "--story-ready",
        action="store_true",
        help="Fail if any clip in the audit is not trusted verified.",
    )
    parser.add_argument(
        "--claude-vision-canary",
        action="store_true",
        help="Run a costly known-frame probe that fails if Claude Code cannot actually read local image pixels.",
    )
    parser.add_argument(
        "--local-vision-canary",
        action="store_true",
        help="Run a known-frame pixel probe through local Ollama Qwen3-VL.",
    )
    args = parser.parse_args()

    result = CheckResult()
    check_paths(result)
    check_start_script(result)
    check_official_vision_start_script(result)
    check_claude_settings(result)
    check_claude_route(result)
    check_mcp(result, args.skip_mcp)
    check_local_vision(result, args.local_vision_canary)
    check_resolve_api(result, args.skip_resolve)
    check_audit(result, args.story_ready)
    check_review_batches(result)
    check_semantic_spot_check(result)
    check_stale_reports(result)
    if args.claude_vision_canary:
        check_claude_vision_canary(result)
    return print_result(result)


if __name__ == "__main__":
    raise SystemExit(main())
