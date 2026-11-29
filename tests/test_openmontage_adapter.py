"""Local, fully offline tests for scripts.openmontage_adapter.

No real OpenMontage checkout is ever touched.  Tests use fake pinned
checkouts, an injected runner, and canned probe/analyze envelopes to verify:
pin (git HEAD / marker allowlist), no-shell argv, recursive checkout
immutability, source immutability, env isolation, running cancellation and
output caps in the real runner, exclusive receipt writes, and every
fail-closed boundary.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.openmontage_adapter import (
    DEFAULT_ALLOWED_COMMITS,
    DEFAULT_MARKER_NAME,
    DEFAULT_PINNED_COMMIT,
    UPSTREAM_REFERENCE_SKILL,
    UPSTREAM_REPO_URL,
    OpenMontageAdapterError,
    _ANALYZE_SCRIPT,
    _PROBE_SCRIPT,
    _build_env,
    _canonical_receipt_sha256,
    _open_bound_output,
    _sanitized_excerpt,
    _snapshot_checkout,
    _snapshot_source,
    _subprocess_runner,
    _tree_content_hash,
    _walk_output,
    analyze,
    probe,
)

OTHER_COMMIT = "a" * 40
ALT_COMMIT = "b" * 40


def tmp_root():
    """Temporary dir under a symlink-free prefix (Path.home())."""
    return tempfile.TemporaryDirectory(prefix="om_adapter_test_", dir=Path.home())


def make_checkout(root: Path, *, marker: str | None = DEFAULT_PINNED_COMMIT, git: bool = True) -> Path:
    checkout = root / "checkout"
    checkout.mkdir()
    (checkout / "LICENSE").write_text(
        "GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3, 19 November 2007\n... AGPL notice ...\n",
        encoding="utf-8",
    )
    (checkout / "setup.py").write_text(
        'from setuptools import setup\nsetup(name="openmontage", version="0.1.0")\n', encoding="utf-8"
    )
    (checkout / "skills" / "meta").mkdir(parents=True)
    (checkout / "skills" / "meta" / "video-reference-analyst.md").write_text("# Video Reference Analyst\n", encoding="utf-8")
    (checkout / "tools" / "analysis").mkdir(parents=True)
    (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# upstream file\n", encoding="utf-8")
    if git:
        (checkout / ".git").mkdir()
    if marker is not None:
        (checkout / DEFAULT_MARKER_NAME).write_text(marker + "\n", encoding="utf-8")
    return checkout


def make_video(root: Path) -> Path:
    video = root / "reference.mp4"
    video.write_bytes(b"fake-video-bytes-for-adapter-tests")
    return video


def sha256_file(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_brief(
    video: Path,
    *,
    completed: list[str] | None = None,
    failed: list[str] | None = None,
    local_path: str | None = None,
    keyframes: list[dict] | None = None,
) -> dict:
    return {
        "version": "1.0",
        "source": {
            "type": "local_file",
            "local_path": local_path if local_path is not None else str(video.resolve()),
            "duration_seconds": 12.0,
        },
        "content_analysis": {"summary": "", "topics": [], "target_audience": "general"},
        "structure_analysis": {
            "total_scenes": 1,
            "scenes": [{"scene_index": 0, "start_time": 0.0, "end_time": 12.0, "description": "", "visual_type": "other", "energy_level": "medium"}],
            "pacing_profile": {"avg_scene_duration_seconds": 12.0},
        },
        "keyframes": keyframes if keyframes is not None else [],
        "_analysis_meta": {
            "depth": "standard",
            "steps_completed": completed if completed is not None else ["metadata", "scene_detect", "keyframes"],
            "steps_failed": failed if failed is not None else [],
            "keyframe_count": len(keyframes) if keyframes is not None else 0,
            "scene_count": 1,
            "has_transcript": False,
            "duration_seconds": 3.0,
        },
    }


def write_brief_with_keyframe(out: Path, video: Path) -> dict:
    (out / "keyframes").mkdir()
    frame = out / "keyframes" / "frame_0001.jpg"
    frame.write_bytes(b"jpeg-bytes")
    brief = make_brief(video, keyframes=[{"timestamp": 0.1, "scene_index": 0, "path": str(frame), "description": ""}])
    (out / "video_analysis_brief.json").write_text(json.dumps(brief, sort_keys=True), encoding="utf-8")
    return brief


def simulate_success(argv, cwd):
    write_brief_with_keyframe(Path(cwd), Path(argv[4]))


class CompletedResult:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """Injected runner: records argv/env, simulates upstream side effects."""

    def __init__(
        self,
        *,
        git_head: str = DEFAULT_PINNED_COMMIT,
        git_returncode: int = 0,
        git_status: bytes | object = b"",
        git_status_returncode: int = 0,
        mode: str = "probe",
        probe_stdout: bytes | None = None,
        stderr: bytes = b"",
        returncode: int = 0,
        simulate: object | None = None,
        raise_error: OpenMontageAdapterError | None = None,
    ) -> None:
        self.git_head = git_head
        self.git_returncode = git_returncode
        self.git_status = git_status
        self.git_status_returncode = git_status_returncode
        self.mode = mode
        self.probe_stdout = probe_stdout if probe_stdout is not None else self.default_probe_stdout()
        self.stderr = stderr
        self.returncode = returncode
        self.simulate = simulate
        self.raise_error = raise_error
        self.calls: list[dict] = []

    @staticmethod
    def default_probe_stdout() -> bytes:
        payload = {
            "tool": {
                "name": "video_analyzer",
                "version": "0.1.0",
                "capability": "analysis",
                "provider": "multi",
                "tier": "ToolTier.ANALYZE",
                "stability": "ToolStability.BETA",
                "execution_mode": "ExecutionMode.SYNC",
                "determinism": "Determinism.DETERMINISTIC",
                "runtime": "ToolRuntime.LOCAL",
                "dependencies": ["cmd:ffmpeg"],
                "capabilities": ["analyze_reference_video", "extract_structure"],
                "input_schema": {"type": "object", "required": ["source"]},
                "output_schema": {"type": "object"},
            },
            "tool_error": None,
            "modules": {"tools.base_tool": "ok", "tools.analysis.video_analyzer": "ok"},
            "deps": {"numpy": True, "cv2": False, "ffmpeg": True, "ffprobe": True},
            "cli_surface": {
                "has_tools_main": False,
                "has_console_scripts": False,
                "has_reference_analyst_skill": True,
            },
        }
        return json.dumps(payload, sort_keys=True).encode()

    def __call__(self, argv, *, cwd, env, timeout_seconds, cancel_check=None):
        self.calls.append(
            {"argv": list(argv), "cwd": str(cwd), "env": dict(env), "timeout_seconds": timeout_seconds}
        )
        if any("rev-parse" in arg for arg in argv):
            if self.git_returncode != 0:
                return CompletedResult(self.git_returncode, b"", b"fatal: not a git repository")
            return CompletedResult(0, (self.git_head + "\n").encode(), b"")
        if any(arg == "status" for arg in argv):
            status = self.git_status() if callable(self.git_status) else self.git_status
            return CompletedResult(self.git_status_returncode, status, b"")
        if self.simulate is not None:
            self.simulate(argv, cwd)
        if self.raise_error is not None:
            raise self.raise_error
        return CompletedResult(self.returncode, self.stdout_for(argv, cwd), self.stderr)

    def main_call(self) -> dict:
        """The probe/analyze driver call (not git rev-parse/status)."""
        for call in self.calls:
            argv = call["argv"]
            if len(argv) > 2 and argv[1] == "-c" and argv[2] in (_PROBE_SCRIPT, _ANALYZE_SCRIPT):
                return call
        raise AssertionError("no driver call recorded")

    def stdout_for(self, argv, cwd) -> bytes:
        if self.mode == "analyze":
            brief = Path(cwd) / "video_analysis_brief.json"
            payload = {
                "ok": True,
                "tool_success": True,
                "tool_error": None,
                "duration_seconds": 1.0,
                "artifacts": [str(brief)],
                "brief_sha256": sha256_file(brief) if brief.is_file() else None,
            }
            return json.dumps(payload, sort_keys=True).encode()
        return self.probe_stdout


class ProbeTests(unittest.TestCase):
    def test_probe_ok_git_pin_and_receipt(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner()
            result = probe(checkout=checkout, runner=runner)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["result_class"], "capability_probe")
            self.assertEqual(result["upstream"]["repo_url"], "https://github.com/calesthio/OpenMontage")
            self.assertEqual(result["upstream"]["commit"], DEFAULT_PINNED_COMMIT)
            self.assertEqual(result["upstream"]["identity_sources"], ["git_head"])
            self.assertTrue(result["upstream"]["license_verified"])
            self.assertEqual(result["invocation"]["shell"], False)
            self.assertIn("stdout_sha256", result["run"])
            self.assertIn("stderr_sha256", result["run"])
            self.assertEqual(result["probe"]["tool"]["name"], "video_analyzer")
            self.assertEqual(result["failed_steps"], [])
            json.dumps(result)
            argv = runner.main_call()["argv"]
            self.assertEqual(argv[:3], [sys.executable, "-c", _PROBE_SCRIPT])
            self.assertEqual(argv[3], str(checkout.resolve()))
            self.assertTrue(all(isinstance(a, str) for a in argv))

    def test_probe_env_isolated_home_tmpdir_and_cleaned(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner()
            result = probe(checkout=checkout, runner=runner)
            env = runner.main_call()["env"]
            self.assertNotEqual(env["HOME"], str(Path.home()))
            self.assertTrue(env["HOME"].endswith("/home"))
            self.assertTrue(env["TMPDIR"].endswith("/tmp"))
            self.assertEqual(env.get("PYTHONDONTWRITEBYTECODE"), "1")
            self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")
            self.assertEqual(result["invocation"]["env_home"], env["HOME"])
            self.assertEqual(result["invocation"]["env_tmpdir"], env["TMPDIR"])
            self.assertFalse(Path(env["HOME"]).exists())
            self.assertFalse(Path(env["TMPDIR"]).exists())

    def test_probe_env_allowlist_safe_and_dangerous_rejected(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            with mock.patch.dict(os.environ, {"OM_TEST_SECRET_TOKEN": "super-secret-value-xyz"}):
                runner = FakeRunner()
                probe(checkout=checkout, runner=runner)
                self.assertNotIn("OM_TEST_SECRET_TOKEN", runner.main_call()["env"])
                runner2 = FakeRunner()
                probe(checkout=checkout, runner=runner2, env_allowlist=["OM_TEST_SECRET_TOKEN"])
                self.assertEqual(runner2.main_call()["env"]["OM_TEST_SECRET_TOKEN"], "super-secret-value-xyz")
            for bad in ("HOME", "TMPDIR", "TMP", "TEMP", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
                        "GIT_DIR", "GIT_INDEX_FILE", "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
                        "DYLD_INSERT_LIBRARIES", "BASH_ENV", "ENV", "SHELLOPTS"):
                result = probe(checkout=checkout, runner=FakeRunner(), env_allowlist=[bad])
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["reason"], "invalid_config")

    def test_probe_marker_only_without_trusted_tree_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False)
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "no_trusted_tree_identity")

    def test_probe_marker_with_trusted_tree_ok(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False)
            tree_sha = _tree_content_hash(checkout)
            result = probe(checkout=checkout, runner=FakeRunner(), trusted_tree_sha256=tree_sha)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["upstream"]["identity_sources"], ["marker", "tree_sha256"])
            self.assertEqual(result["upstream"]["commit"], DEFAULT_PINNED_COMMIT)

    def test_probe_marker_wrong_tree_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False)
            result = probe(checkout=checkout, runner=FakeRunner(), trusted_tree_sha256="0" * 64)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "tree_identity_mismatch")

    def test_probe_marker_bad_tree_format_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False)
            result = probe(checkout=checkout, runner=FakeRunner(), trusted_tree_sha256="short")
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "invalid_config")

    def test_probe_dirty_tracked_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner(git_status=b" M tools/analysis/video_analyzer.py")
            result = probe(checkout=checkout, runner=runner)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_dirty")
            self.assertIn(" M tools/analysis/video_analyzer.py", result["details"]["entries"])

    def test_probe_staged_changes_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(git_status=b"M  setup.py"))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_dirty")

    def test_probe_untracked_rejected_by_default(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(git_status=b"?? rogue_analysis.py"))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_dirty")
            self.assertEqual(result["details"]["untracked_disallowed"], ["rogue_analysis.py"])

    def test_probe_untracked_allowlist_explicit_only(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner(git_status=b"?? rogue_analysis.py")
            result = probe(checkout=checkout, runner=runner, untracked_allowlist={"rogue_analysis.py"})
            self.assertEqual(result["status"], "ok")
            result = probe(checkout=checkout, runner=FakeRunner(git_status=b"?? rogue_analysis.py"),
                           untracked_allowlist={"other.py"})
            self.assertEqual(result["reason"], "checkout_dirty")

    def test_probe_replays_clean_check_after_run(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            state = {"calls": 0}

            def status():
                state["calls"] += 1
                return b"" if state["calls"] == 1 else b" M tools/analysis/video_analyzer.py"

            result = probe(checkout=checkout, runner=FakeRunner(git_status=status))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_dirty")
            self.assertEqual(state["calls"], 2)

    def test_probe_no_identity_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False, marker=None)
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "no_commit_identity")

    def test_probe_git_authority_ignores_marker(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), marker=OTHER_COMMIT)
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["upstream"]["identity_sources"], ["git_head"])

    def test_probe_git_mismatch_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(git_head=OTHER_COMMIT))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "commit_mismatch")
            self.assertEqual(result["details"]["source"], "git_head")
            self.assertEqual(result["details"]["found"], OTHER_COMMIT)

    def test_probe_marker_mismatch_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False, marker=OTHER_COMMIT)
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "commit_mismatch")
            self.assertEqual(result["details"]["source"], "marker")

    def test_probe_marker_invalid_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp), git=False, marker="not-a-commit")
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "marker_invalid")

    def test_probe_allowlist_override(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner(git_head=ALT_COMMIT)
            result = probe(checkout=checkout, runner=runner, allowed_commits={ALT_COMMIT})
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["upstream"]["allowed_commits"], [ALT_COMMIT])
            result = probe(checkout=checkout, runner=FakeRunner(git_head=ALT_COMMIT))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "commit_mismatch")

    def test_probe_git_head_unreadable_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(git_returncode=128))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "git_head_unreadable")

    def test_probe_checkout_symlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            real = make_checkout(root)
            link = root / "checkout-link"
            link.symlink_to(real, target_is_directory=True)
            result = probe(checkout=link, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "symlink")

    def test_probe_checkout_parent_symlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            target = root / "real-dir"
            target.mkdir()
            (target / "checkout").mkdir()
            link = root / "parent-link"
            link.symlink_to(target, target_is_directory=True)
            result = probe(checkout=link / "checkout", runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "symlink")

    def test_probe_checkout_internal_symlink_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            (checkout / "tools" / "analysis" / "evil.py").symlink_to("/etc/hosts")
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "symlink")

    def test_probe_checkout_internal_hardlink_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            os.link(checkout / "setup.py", checkout / "setup-hardlink.py")
            result = probe(checkout=checkout, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "hardlink")

    def test_probe_checkout_nested_modification_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)

            def rogue(argv, cwd):
                target = checkout / "tools" / "analysis" / "video_analyzer.py"
                target.write_text(target.read_text(encoding="utf-8") + "# mutated\n", encoding="utf-8")

            result = probe(checkout=checkout, runner=FakeRunner(simulate=rogue))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_modified")
            self.assertIn("tools/analysis/video_analyzer.py", result["details"]["changed"])

    def test_analyze_dirty_tracked_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", git_status=b" M tools/analysis/video_analyzer.py"),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_dirty")

    def test_analyze_both_source_and_checkout_mutated_source_priority(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def rogue(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                Path(argv[4]).write_bytes(Path(argv[4]).read_bytes() + b"MUT")
                (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# changed\n", encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=rogue),
            )
            self.assertEqual(result["reason"], "immutable_source_violation")
            self.assertNotEqual(result["reason"], "checkout_modified")

    def test_analyze_both_mutated_on_timeout_source_priority(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def rogue(argv, cwd):
                Path(argv[4]).write_bytes(Path(argv[4]).read_bytes() + b"MUT")
                (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# changed\n", encoding="utf-8")

            runner = FakeRunner(
                mode="analyze",
                simulate=rogue,
                raise_error=OpenMontageAdapterError("timeout", {"timeout_seconds": 5}),
            )
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            self.assertEqual(result["reason"], "immutable_source_violation")

    def test_analyze_output_root_swap_fails_closed_external_stays_empty(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            external = root / "external"
            external.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                out_real = root / "out_real"
                os.rename(out, out_real)
                os.symlink(external, out)

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "output_root_swapped")
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(result))
            # Nothing may be written into the swapped-in target.
            self.assertEqual(list(external.iterdir()), [])
            self.assertTrue((root / "out_real" / "video_analysis_brief.json").is_file())

    def test_probe_checkout_new_deep_file_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)

            def rogue(argv, cwd):
                (checkout / "tools" / "analysis" / "new_deep.py").write_text("x", encoding="utf-8")

            result = probe(checkout=checkout, runner=FakeRunner(simulate=rogue))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_modified")
            self.assertIn("tools/analysis/new_deep.py", result["details"]["changed"])

    def test_probe_unknown_output_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(probe_stdout=b"not json"))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "unknown_output")

    def test_probe_upstream_exit_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(returncode=7, stderr=b"boom\n"))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "upstream_exit")

    def test_probe_timeout_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner(raise_error=OpenMontageAdapterError("timeout", {"timeout_seconds": 5}))
            result = probe(checkout=checkout, runner=runner)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "timeout")
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(result))

    def test_probe_checkout_modified_on_timeout_priority(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)

            def rogue(argv, cwd):
                (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# changed\n", encoding="utf-8")

            runner = FakeRunner(
                simulate=rogue,
                raise_error=OpenMontageAdapterError("timeout", {"timeout_seconds": 5}),
            )
            result = probe(checkout=checkout, runner=runner)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_modified")
            self.assertIn("tools/analysis/video_analyzer.py", result["details"]["changed"])

    def test_probe_cancelled_fails_closed(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(), cancel_check=lambda: True)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "cancelled")

    def test_probe_stderr_sanitized(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            runner = FakeRunner(stderr=b"Traceback ...\nERROR: API_KEY=leakyvalue123\nHOME=/Users/secretuser\n")
            result = probe(checkout=checkout, runner=runner)
            excerpt = result["run"]["stderr_sanitized_excerpt"]
            self.assertNotIn("leakyvalue123", excerpt)
            self.assertIn("API_KEY=***", excerpt)
            self.assertNotIn("secretuser", excerpt)


class AnalyzeTests(unittest.TestCase):
    def test_analyze_ok_unverified_raw(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            runner = FakeRunner(mode="analyze", simulate=simulate_success)
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["result"]["result_class"], "unverified_raw")
            self.assertEqual(result["upstream"]["commit"], DEFAULT_PINNED_COMMIT)
            brief = out / "video_analysis_brief.json"
            self.assertEqual(result["result"]["brief_sha256"], sha256_file(brief))
            self.assertEqual(result["failed_steps"], [])
            receipt = json.loads((out / "openmontage_adapter_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "ok")
            argv = runner.main_call()["argv"]
            self.assertEqual(argv[:3], [sys.executable, "-c", _ANALYZE_SCRIPT])
            self.assertEqual(argv[3], str(checkout.resolve()))
            self.assertEqual(argv[4], str(video.resolve()))
            self.assertEqual(argv[5], str(out.resolve()))
            self.assertEqual(argv[6], "standard")
            self.assertEqual(argv[7], "20")
            self.assertEqual(runner.main_call()["cwd"], str(out.resolve()))
            self.assertFalse(Path(result["invocation"]["env_home"]).exists())

    def test_analyze_receipt_self_consistent_and_payload_entries(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            runner = FakeRunner(mode="analyze", simulate=simulate_success)
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            # The returned dict equals the on-disk JSON field for field.
            receipt_path = out / "openmontage_adapter_receipt.json"
            on_disk = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(result, on_disk)
            # payload_output_entries covers the upstream payload only; the
            # receipt did not exist when the tree was enumerated, so it is
            # deliberately absent.
            entries = {entry["path"]: entry for entry in result["result"]["payload_output_entries"]}
            self.assertIn("video_analysis_brief.json", entries)
            self.assertIn("keyframes", entries)
            self.assertIn("keyframes/frame_0001.jpg", entries)
            self.assertNotIn("openmontage_adapter_receipt.json", entries)
            self.assertEqual(
                entries["video_analysis_brief.json"]["sha256"],
                sha256_file(out / "video_analysis_brief.json"),
            )
            # Canonical self hash: stripped of receipt_sha256, recomputable
            # identically from the returned dict or the on-disk JSON.
            self.assertEqual(result["receipt_path"], str(receipt_path))
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(result))
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(on_disk))

    def test_analyze_never_claims_verified_or_visual(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate_success),
            )
            text = json.dumps(result)
            self.assertNotIn('"verified"', text)
            self.assertNotIn("frame_review", text)
            self.assertNotIn("visual_description", text)
            self.assertNotIn("clip_search", text)

    def test_analyze_depth_and_max_keyframes_pass_through(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            runner = FakeRunner(mode="analyze", simulate=simulate_success)
            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                analysis_depth="deep", max_keyframes=5, runner=runner,
            )
            self.assertEqual(result["status"], "ok")
            self.assertEqual(runner.main_call()["argv"][6:], ["deep", "5"])

    def test_analyze_url_source_rejected(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            out = root / "out"
            out.mkdir()
            result = analyze(checkout=checkout, input_video="https://example.com/ref.mp4", output_dir=out, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "invalid_source")

    def test_analyze_input_symlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            link = root / "video-link.mp4"
            link.symlink_to(video)
            out = root / "out"
            out.mkdir()
            result = analyze(checkout=checkout, input_video=link, output_dir=out, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "symlink")

    def test_analyze_input_parent_symlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            target = root / "videos-real"
            target.mkdir()
            video = make_video(target)
            link = root / "videos-link"
            link.symlink_to(target, target_is_directory=True)
            out = root / "out"
            out.mkdir()
            result = analyze(checkout=checkout, input_video=link / video.name, output_dir=out, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "symlink")

    def test_analyze_input_hardlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            hard = root / "video-hard.mp4"
            os.link(video, hard)
            out = root / "out"
            out.mkdir()
            result = analyze(checkout=checkout, input_video=hard, output_dir=out, runner=FakeRunner())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "hardlink")

    def test_analyze_source_mutation_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def mutate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                source = Path(argv[4])
                source.write_bytes(source.read_bytes() + b"MUTATED")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=mutate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "immutable_source_violation")
            self.assertIn("sha256", result["details"]["changes"])
            receipt = json.loads((out / "openmontage_adapter_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "failed")

    def test_analyze_source_mutation_on_timeout_priority(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def mutate(argv, cwd):
                source = Path(argv[4])
                source.write_bytes(source.read_bytes() + b"x")

            runner = FakeRunner(
                mode="analyze",
                simulate=mutate,
                raise_error=OpenMontageAdapterError("timeout", {"timeout_seconds": 5}),
            )
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "immutable_source_violation")

    def test_source_snapshot_detects_swap_during_hash(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            video = make_video(root)
            swapped = root / "swapped.bin"
            swapped.write_bytes(b"ATTACKER-CONTENT-REPLACEMENT")
            real_read = os.read
            state = {"calls": 0}

            def swapping_read(fd, n):
                state["calls"] += 1
                if state["calls"] == 2:
                    os.rename(str(swapped), str(video))
                return real_read(fd, n)

            with mock.patch("scripts.openmontage_adapter.os.read", side_effect=swapping_read):
                with self.assertRaises(OpenMontageAdapterError) as ctx:
                    _snapshot_source(video)
            self.assertEqual(ctx.exception.reason, "immutable_source_violation")
            self.assertIn("replaced_during_snapshot", ctx.exception.details["changes"])

    def test_analyze_source_replaced_after_runner_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                victim = Path(argv[4])
                swap = victim.with_name(victim.name + ".swap")
                swap.write_bytes(b"ATTACKER REPLACEMENT CONTENT")
                os.rename(swap, victim)

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["reason"], "immutable_source_violation")
            self.assertIn("inode", result["details"]["changes"])
            self.assertIn("sha256", result["details"]["changes"])

    def test_analyze_output_dir_not_empty_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            (out / "existing.txt").write_text("x", encoding="utf-8")
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=FakeRunner())
            self.assertEqual(result["reason"], "output_dir_not_empty")

    def test_analyze_output_inside_checkout_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = checkout / "out"
            out.mkdir()
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=FakeRunner())
            self.assertEqual(result["reason"], "output_inside_checkout")

    def test_analyze_output_dir_symlink_and_parent_symlink_fail_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            real_out = root / "real-out"
            real_out.mkdir()
            link = root / "out-link"
            link.symlink_to(real_out, target_is_directory=True)
            result = analyze(checkout=checkout, input_video=video, output_dir=link, runner=FakeRunner())
            self.assertEqual(result["reason"], "symlink")

            target = root / "out-parent-real"
            target.mkdir()
            (target / "out").mkdir()
            parent = root / "out-parent-link"
            parent.symlink_to(target, target_is_directory=True)
            result = analyze(checkout=checkout, input_video=video, output_dir=parent / "out", runner=FakeRunner())
            self.assertEqual(result["reason"], "symlink")

    def test_analyze_output_hardlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                target = Path(cwd)
                write_brief_with_keyframe(target, Path(argv[4]))
                os.link(target / "video_analysis_brief.json", target / "extra.bin")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "output_escape")
            self.assertEqual(result["details"]["kind"], "hardlink")

    def test_analyze_upstream_steps_failed_fails_closed_with_receipt(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                brief_path = Path(cwd) / "video_analysis_brief.json"
                brief = json.loads(brief_path.read_text(encoding="utf-8"))
                brief["_analysis_meta"]["steps_failed"] = ["motion_classification: cv2 missing"]
                brief_path.write_text(json.dumps(brief, sort_keys=True), encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "upstream_steps_failed")
            self.assertEqual(result["failed_steps"], ["motion_classification: cv2 missing"])
            self.assertEqual(result["result"]["result_class"], "unverified_raw")
            self.assertIn("payload_output_entries", result["result"])
            self.assertTrue((out / "openmontage_adapter_receipt.json").is_file())

    def test_analyze_partial_brief_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                brief_path = Path(cwd) / "video_analysis_brief.json"
                brief = json.loads(brief_path.read_text(encoding="utf-8"))
                del brief["_analysis_meta"]
                brief_path.write_text(json.dumps(brief, sort_keys=True), encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["reason"], "partial_output")
            self.assertTrue((out / "openmontage_adapter_receipt.json").is_file())

    def test_analyze_brief_source_mismatch_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            other = root / "other.mp4"
            other.write_bytes(b"other")
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                brief_path = Path(cwd) / "video_analysis_brief.json"
                brief = json.loads(brief_path.read_text(encoding="utf-8"))
                brief["source"]["local_path"] = str(other.resolve())
                brief_path.write_text(json.dumps(brief, sort_keys=True), encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["reason"], "partial_output")

    def test_analyze_keyframe_traversal_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                brief = make_brief(
                    Path(argv[4]),
                    keyframes=[{"timestamp": 0.1, "scene_index": 0, "path": "../../etc/passwd", "description": ""}],
                )
                (Path(cwd) / "video_analysis_brief.json").write_text(json.dumps(brief, sort_keys=True), encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["reason"], "path_traversal")

    def test_analyze_keyframe_symlink_in_output_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                (Path(cwd) / "keyframes" / "evil.jpg").symlink_to("/etc/hosts")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertIn(result["reason"], ("partial_output", "output_escape"))

    def test_analyze_keyframe_path_component_symlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                target = Path(cwd)
                (target / "keyframes").mkdir()
                link = target / "keyframes" / "link.jpg"
                link.symlink_to("/etc/hosts")
                brief = make_brief(
                    Path(argv[4]),
                    keyframes=[{"timestamp": 0.1, "scene_index": 0, "path": str(link), "description": ""}],
                )
                (target / "video_analysis_brief.json").write_text(json.dumps(brief, sort_keys=True), encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "symlink")
            self.assertEqual(result["details"]["label"], "keyframe")

    def test_analyze_standalone_symlink_output_escape(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                (Path(cwd) / "extra_link").symlink_to("/etc/hosts")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["reason"], "output_escape")

    def test_analyze_receipt_mismatch_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            class BadEnvelopeRunner(FakeRunner):
                def stdout_for(self, argv, cwd) -> bytes:
                    payload = {"ok": True, "tool_success": True, "tool_error": None, "brief_sha256": "0" * 64}
                    return json.dumps(payload).encode()

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=BadEnvelopeRunner(mode="analyze", simulate=simulate_success),
            )
            self.assertEqual(result["reason"], "receipt_mismatch")

    def test_analyze_receipt_preplanted_regular_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                (Path(cwd) / "openmontage_adapter_receipt.json").write_text("PREPLANTED", encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "receipt_exists")
            self.assertEqual(result["receipt_write_error"], "receipt_exists")
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(result))
            planted = out / "openmontage_adapter_receipt.json"
            self.assertEqual(planted.read_text(encoding="utf-8"), "PREPLANTED")

    def test_analyze_receipt_preplanted_symlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                (Path(cwd) / "openmontage_adapter_receipt.json").symlink_to("/etc/hosts")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertIn(result["reason"], ("output_escape", "receipt_exists"))
            planted = out / "openmontage_adapter_receipt.json"
            self.assertTrue(planted.is_symlink())

    def test_analyze_receipt_preplanted_hardlink_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                os.link(Path(cwd) / "video_analysis_brief.json", Path(cwd) / "openmontage_adapter_receipt.json")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate),
            )
            self.assertEqual(result["status"], "failed")
            self.assertIn(result["reason"], ("output_escape", "receipt_exists"))
            planted = out / "openmontage_adapter_receipt.json"
            self.assertEqual(planted.lstat().st_nlink, 2)

    def test_analyze_timeout_fails_closed_and_receipt_failed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            runner = FakeRunner(raise_error=OpenMontageAdapterError("timeout", {"timeout_seconds": 5}))
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "timeout")
            receipt = json.loads((out / "openmontage_adapter_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "failed")
            # Failure receipts carry the same canonical self hash, and the
            # returned dict matches the on-disk JSON exactly.
            self.assertEqual(result, receipt)
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(result))
            self.assertEqual(result["receipt_sha256"], _canonical_receipt_sha256(receipt))

    def test_analyze_cancelled_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(), cancel_check=lambda: True,
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "cancelled")

    def test_analyze_checkout_modified_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def rogue(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# changed\n", encoding="utf-8")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=rogue),
            )
            self.assertEqual(result["reason"], "checkout_modified")

    def test_analyze_checkout_modified_on_timeout_priority(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def rogue(argv, cwd):
                (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# changed\n", encoding="utf-8")

            runner = FakeRunner(
                mode="analyze",
                simulate=rogue,
                raise_error=OpenMontageAdapterError("timeout", {"timeout_seconds": 5}),
            )
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "checkout_modified")
            self.assertIn("tools/analysis/video_analyzer.py", result["details"]["changed"])

    def test_analyze_checkout_modified_on_overflow_priority(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def rogue(argv, cwd):
                (checkout / "tools" / "analysis" / "video_analyzer.py").write_text("# changed\n", encoding="utf-8")

            runner = FakeRunner(
                mode="analyze",
                simulate=rogue,
                raise_error=OpenMontageAdapterError("output_overflow", {"stream": "stdout"}),
            )
            result = analyze(checkout=checkout, input_video=video, output_dir=out, runner=runner)
            self.assertEqual(result["reason"], "checkout_modified")

    def test_analyze_checkout_same_size_restored_mtime_mutation_fails_closed(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            target = checkout / "tools" / "analysis" / "video_analyzer.py"
            original = target.read_bytes()
            st_before = target.lstat()
            replacement = b"# UPSTREAM FILE\n"
            self.assertEqual(len(replacement), len(original))

            def rogue(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                target.write_bytes(replacement)
                os.utime(target, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=rogue),
            )
            self.assertEqual(result["reason"], "checkout_modified")
            self.assertIn("tools/analysis/video_analyzer.py", result["details"]["changed"])

    def test_analyze_invalid_depth_and_max_keyframes(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            result = analyze(checkout=checkout, input_video=video, output_dir=out, analysis_depth="extreme", runner=FakeRunner())
            self.assertEqual(result["reason"], "invalid_config")
            result = analyze(checkout=checkout, input_video=video, output_dir=out, max_keyframes=0, runner=FakeRunner())
            self.assertEqual(result["reason"], "invalid_config")
            result = analyze(checkout=checkout, input_video=video, output_dir=out, max_keyframes=99, runner=FakeRunner())
            self.assertEqual(result["reason"], "invalid_config")

    def test_analyze_write_receipt_false(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()
            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate_success), write_receipt=False,
            )
            self.assertEqual(result["status"], "ok")
            self.assertFalse((out / "openmontage_adapter_receipt.json").exists())
            entries = {entry["path"]: entry for entry in result["result"]["payload_output_entries"]}
            self.assertIn("video_analysis_brief.json", entries)
            self.assertIn("keyframes/frame_0001.jpg", entries)
            self.assertNotIn("openmontage_adapter_receipt.json", entries)

    def test_analyze_write_receipt_false_still_rejects_symlink_output(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                (Path(cwd) / "evil_link").symlink_to("/etc/hosts")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate), write_receipt=False,
            )
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "output_escape")
            self.assertEqual(result["details"]["kind"], "symlink")

    def test_analyze_write_receipt_false_still_rejects_hardlink_output(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                os.link(Path(cwd) / "video_analysis_brief.json", Path(cwd) / "extra.bin")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate), write_receipt=False,
            )
            self.assertEqual(result["reason"], "output_escape")
            self.assertEqual(result["details"]["kind"], "hardlink")

    def test_analyze_write_receipt_false_still_rejects_special_output(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            video = make_video(root)
            out = root / "out"
            out.mkdir()

            def simulate(argv, cwd):
                write_brief_with_keyframe(Path(cwd), Path(argv[4]))
                os.mkfifo(Path(cwd) / "evil_fifo")

            result = analyze(
                checkout=checkout, input_video=video, output_dir=out,
                runner=FakeRunner(mode="analyze", simulate=simulate), write_receipt=False,
            )
            self.assertEqual(result["reason"], "output_escape")
            self.assertEqual(result["details"]["kind"], "special")


class StableHashBoundaryTests(unittest.TestCase):
    def test_checkout_snapshot_detects_path_swap_during_hash(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            checkout = make_checkout(root)
            target = checkout / ".openmontage-commit"
            replacement = checkout / "replacement"
            replacement.write_bytes(b"REPLACEMENT-CONTENT")
            real_read = os.read
            state = {"calls": 0}

            def swapping_read(fd, n):
                state["calls"] += 1
                if state["calls"] == 2:
                    os.rename(str(replacement), str(target))
                return real_read(fd, n)

            with mock.patch("scripts.openmontage_adapter.os.read", side_effect=swapping_read):
                with self.assertRaises(OpenMontageAdapterError) as ctx:
                    _snapshot_checkout(checkout)
            self.assertEqual(ctx.exception.reason, "checkout_unstable")

    def test_output_walk_detects_path_swap_during_hash(self):
        with tmp_root() as tmp:
            root = Path(tmp)
            out = root / "out"
            out.mkdir()
            payload = out / "payload.bin"
            payload.write_bytes(b"x" * 10)
            replacement = root / "replacement.bin"
            replacement.write_bytes(b"y" * 10)
            bound = _open_bound_output(out)
            self.addCleanup(os.close, bound.fd)
            real_read = os.read
            state = {"calls": 0}

            def swapping_read(fd, n):
                state["calls"] += 1
                if state["calls"] == 2:
                    os.rename(str(replacement), str(payload))
                return real_read(fd, n)

            with mock.patch("scripts.openmontage_adapter.os.read", side_effect=swapping_read):
                with self.assertRaises(OpenMontageAdapterError) as ctx:
                    _walk_output(bound)
            self.assertEqual(ctx.exception.reason, "output_escape")
            self.assertEqual(ctx.exception.details["kind"], "replaced")


class SanitizerTests(unittest.TestCase):
    def test_env_assignment_redacted(self):
        excerpt = _sanitized_excerpt(b"ERROR: OPENAI_API_KEY=sk-live-abcdef\nboom\n")
        self.assertNotIn("sk-live-abcdef", excerpt)
        self.assertIn("OPENAI_API_KEY=***", excerpt)

    def test_env_value_redacted(self):
        with mock.patch.dict(os.environ, {"OM_SANITIZE_TEST": "distinctive-token-9876"}):
            excerpt = _sanitized_excerpt(b"leak distinctive-token-9876 in traceback\n")
            self.assertNotIn("distinctive-token-9876", excerpt)

    def test_excerpt_capped(self):
        self.assertLessEqual(len(_sanitized_excerpt(b"x" * 5000)), 4000 + len("\n...[truncated]"))


class RealRunnerTests(unittest.TestCase):
    def env(self, tmp: Path) -> dict:
        iso = tmp / "iso"
        env = _build_env(iso, None)
        self.addCleanup(shutil.rmtree, iso, ignore_errors=True)
        return env

    def test_real_runner_argv_no_shell(self):
        with tmp_root() as tmp:
            result = _subprocess_runner(
                [sys.executable, "-c", "import sys; print(sys.argv[1])", "hello"],
                cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=10, cancel_check=None,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), b"hello")

    def test_real_runner_timeout(self):
        with tmp_root() as tmp:
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=1, cancel_check=None,
                )
            self.assertEqual(ctx.exception.reason, "timeout")

    def test_real_runner_cancel_while_running_kills_group(self):
        with tmp_root() as tmp:
            pidfile = Path(tmp) / "child.pid"
            state = {"calls": 0}

            def cancel():
                state["calls"] += 1
                return state["calls"] >= 3

            started = time.monotonic()
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c",
                     "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)",
                     str(pidfile)],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=30, cancel_check=cancel,
                )
            self.assertEqual(ctx.exception.reason, "cancelled")
            self.assertLess(time.monotonic() - started, 15)
            pid = int(pidfile.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_real_runner_stdout_overflow_kills(self):
        with tmp_root() as tmp:
            started = time.monotonic()
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * (3 * 1024 * 1024)); sys.stdout.buffer.flush()"],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=30, cancel_check=None,
                )
            self.assertEqual(ctx.exception.reason, "output_overflow")
            self.assertEqual(ctx.exception.details["stream"], "stdout")
            self.assertLess(time.monotonic() - started, 15)

    def test_real_runner_stderr_overflow_kills(self):
        with tmp_root() as tmp:
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c", "import sys; sys.stderr.write('y' * (2 * 1024 * 1024)); sys.stderr.flush()"],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=30, cancel_check=None,
                )
            self.assertEqual(ctx.exception.reason, "output_overflow")
            self.assertEqual(ctx.exception.details["stream"], "stderr")

    def test_real_runner_spawn_failed(self):
        with tmp_root() as tmp:
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [str(Path(tmp) / "does-not-exist")],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=5, cancel_check=None,
                )
            self.assertEqual(ctx.exception.reason, "spawn_failed")

    def test_real_runner_cancel_before_spawn(self):
        with tmp_root() as tmp:
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=30, cancel_check=lambda: True,
                )
            self.assertEqual(ctx.exception.reason, "cancelled")
            self.assertEqual(ctx.exception.details["stage"], "before_spawn")

    def test_real_runner_early_stdout_eof_no_hot_loop(self):
        with tmp_root() as tmp:
            started = time.monotonic()
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c",
                     "import os, time; os.write(1, b'x'); os.close(1); time.sleep(60)"],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=1, cancel_check=None,
                )
            self.assertEqual(ctx.exception.reason, "timeout")
            # EOF'd stdout pipe must be dropped from the poll set, so the
            # loop parks on the still-open stderr pipe instead of spinning.
            self.assertLess(time.monotonic() - started, 10)

    def test_real_runner_close_pipes_then_hang_timeout(self):
        with tmp_root() as tmp:
            pidfile = Path(tmp) / "child.pid"
            started = time.monotonic()
            with self.assertRaises(OpenMontageAdapterError) as ctx:
                _subprocess_runner(
                    [sys.executable, "-c",
                     "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); "
                     "os.close(1); os.close(2); time.sleep(60)",
                     str(pidfile)],
                    cwd=Path(tmp), env=self.env(Path(tmp)), timeout_seconds=1, cancel_check=None,
                )
            self.assertEqual(ctx.exception.reason, "timeout")
            self.assertLess(time.monotonic() - started, 10)
            pid = int(pidfile.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


class ConfigTests(unittest.TestCase):
    def test_default_allowlist_contains_pinned_commit(self):
        self.assertIn(DEFAULT_PINNED_COMMIT, DEFAULT_ALLOWED_COMMITS)
        self.assertEqual(len(DEFAULT_PINNED_COMMIT), 40)

    def test_upstream_identity_is_calesthio_openmontage(self):
        self.assertEqual(UPSTREAM_REPO_URL, "https://github.com/calesthio/OpenMontage")
        source = Path(__file__).resolve().parents[1] / "scripts" / "openmontage_adapter.py"
        self.assertNotIn("Cutroom", source.read_text(encoding="utf-8"))
        self.assertEqual(UPSTREAM_REFERENCE_SKILL, "skills/meta/video-reference-analyst.md")

    def test_invalid_allowed_commits_rejected(self):
        with tmp_root() as tmp:
            checkout = make_checkout(Path(tmp))
            result = probe(checkout=checkout, runner=FakeRunner(), allowed_commits={"short"})
            self.assertEqual(result["reason"], "invalid_config")
            result = probe(checkout=checkout, runner=FakeRunner(), allowed_commits=set())
            self.assertEqual(result["reason"], "invalid_config")


if __name__ == "__main__":
    unittest.main()
