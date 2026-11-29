"""Thin, optional, pinned-checkout adapter for OpenMontage (fail-closed).

OpenMontage (canonical upstream: https://github.com/calesthio/OpenMontage,
AGPL-3.0) is an optional external dependency.  Its AGPL source is NOT copied
into this repository.  This adapter only *calls* a caller-provided local
checkout through subprocess argv (never a shell); it never clones, downloads,
pip-installs, or rewrites upstream.

Declared upstream entry at pinned commit c36e41223e819441748817105635ac4036d41b10
----------------------------------------------------------------------------
The upstream reference skill ``skills/meta/video-reference-analyst.md``
declares: ``video_analyzer.execute({source, analysis_depth, max_keyframes})``
and states the tool only provides structured data -- the Agent must personally
read extracted keyframes.  ``clip_search``/``corpus_builder`` are footage
retrieval, NOT the reference-analysis entry, and are never used here.  At this
commit upstream has no analysis CLI (no console_scripts, no tools/__main__.py),
so this adapter is a capability probe + fail-closed adapter: it returns
upstream's own mechanical metadata/brief plus a receipt, classified only as
``capability_probe`` or ``unverified_raw`` -- never a strict frame review and
never ``verified``.

Boundaries (all fail closed)
----------------------------
* Checkout must be a plain directory whose every path component is a
  non-symlink; its git HEAD must equal a full 40-hex commit in the allowlist
  (default ``c36e41223e819441748817105635ac4036d41b10``, explicitly
  overridable).  For git checkouts the working tree and index must be clean
  (``git status --porcelain`` through the restricted runner) and every
  untracked entry must be in the explicit minimal ``untracked_allowlist``
  (default: none); the clean check is replayed after every run.
* Marker-only checkouts (no ``.git``) are NOT trusted from the marker text
  alone: execution requires an explicit ``trusted_tree_sha256`` equal to the
  canonical content hash of the checkout tree; otherwise they fail with
  ``no_trusted_tree_identity``.
* The checkout tree must contain no symlinks, special files, or hardlinks;
  every regular file is content-hashed (sha256) through a single stable fd
  (fstat-before/hash/fstat-after + path-identity check), so same-size edits
  with restored mtimes are still detected.
* Input video: local regular file, no symlink components, no hardlinks,
  never URL-shaped; it is snapshotted (device/inode/size/mtime/mode/sha256)
  via one O_RDONLY|O_NOFOLLOW fd with fstat-before/after and path-identity
  checks (no path-reopen TOCTOU) before any action and re-verified the same
  way after every run; any mutation yields ``immutable_source_violation``
  and never a success.
* All outputs land only in the caller-provided new, empty output directory
  (all path components non-symlink, not inside the checkout).  Output tree
  rejects symlinks, special files, and hardlinked files.
* The output root is pinned to an O_DIRECTORY|O_NOFOLLOW fd plus dev/ino;
  the public path must keep naming that inode before/after every walk and
  receipt write (``output_root_swapped`` otherwise).  The receipt is written
  exclusively via openat on the bound fd -- never through the public path --
  and read back through the same bound root to verify bytes/JSON/self-hash.
* Each run gets a private temporary HOME/TMPDIR; the subprocess environment
  is minimal and ``env_allowlist`` cannot override dangerous variables.
* stderr is persisted only as SHA-256 plus a sanitized excerpt.
* Timeout/cancellation kill the whole process group; stdout/stderr are read
  incrementally with hard caps and overflow kills immediately.
* The full output tree (including symlink/hardlink/special rejection) is
  validated and enumerated as ``result.payload_output_entries`` before any
  receipt exists -- also when ``write_receipt=False`` -- so the manifest
  never claims to include the receipt itself.
* The single final receipt is written exclusively
  (O_CREAT|O_EXCL|O_NOFOLLOW via the bound dirfd, full write loop, fsync,
  post-write fstat regular+nlink=1, durable read-back); a pre-existing
  receipt (regular/hardlink/symlink) is never overwritten.  The receipt
  records its own path and a canonical ``receipt_sha256`` (hash of the
  receipt with that self field removed); the returned dict equals the
  on-disk JSON exactly, and any appended write error is reflected in a
  recomputed self hash.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

ADAPTER_NAME = "openmontage_adapter"
ADAPTER_VERSION = "2.0.0"

UPSTREAM_NAME = "OpenMontage"
UPSTREAM_REPO_URL = "https://github.com/calesthio/OpenMontage"
UPSTREAM_LICENSE = "AGPL-3.0"
UPSTREAM_LICENSE_FILES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING")
UPSTREAM_REFERENCE_SKILL = "skills/meta/video-reference-analyst.md"

DEFAULT_PINNED_COMMIT = "c36e41223e819441748817105635ac4036d41b10"
DEFAULT_ALLOWED_COMMITS = frozenset({DEFAULT_PINNED_COMMIT})
DEFAULT_MARKER_NAME = ".openmontage-commit"
RECEIPT_NAME = "openmontage_adapter_receipt.json"

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ANALYSIS_DEPTHS = frozenset({"transcript_only", "standard", "deep"})
MAX_CAPTURE_STDOUT = 2 * 1024 * 1024
MAX_CAPTURE_STDERR = 1024 * 1024
MAX_STDERR_EXCERPT = 4000
_ENV_ASSIGN_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})=(?P<value>[^\s'=]+)")
_DANGEROUS_ENV = frozenset({
    "HOME", "TMPDIR", "TMP", "TEMP",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONSAFEPATH",
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "LD_LIBRARY_PATH", "LD_PRELOAD", "BASH_ENV", "ENV", "SHELLOPTS",
})

__all__ = [
    "ADAPTER_NAME", "ADAPTER_VERSION", "UPSTREAM_NAME", "UPSTREAM_REPO_URL",
    "UPSTREAM_LICENSE", "UPSTREAM_REFERENCE_SKILL", "DEFAULT_PINNED_COMMIT",
    "DEFAULT_ALLOWED_COMMITS", "DEFAULT_MARKER_NAME",
    "OpenMontageAdapterError", "probe", "analyze",
]


class OpenMontageAdapterError(Exception):
    """Structured adapter failure; ``reason`` is a stable machine code."""

    def __init__(self, reason: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = dict(details or {})


@dataclass
class CompletedResult:
    returncode: int
    stdout: bytes
    stderr: bytes


# ---------------------------------------------------------------------------
# Path / file boundary helpers
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_symlink_components(path: Path, label: str) -> None:
    """Reject symlinks in EVERY path component (not just the final one)."""
    absolute = Path(os.path.abspath(str(path)))
    probe = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        probe = probe / part
        if probe.is_symlink():
            raise OpenMontageAdapterError("symlink", {"label": label, "path": str(probe)})


def _check_plain_dir(path: Path, label: str) -> None:
    try:
        ok = path.is_dir() and not path.is_symlink()
    except OSError:
        ok = False
    if not ok:
        raise OpenMontageAdapterError(
            "invalid_path", {"label": label, "path": str(path), "expect": "plain directory"}
        )


def _check_plain_file(path: Path, label: str, *, check_nlink: bool = True) -> None:
    try:
        st = path.lstat()
    except OSError as exc:
        raise OpenMontageAdapterError("invalid_path", {"label": label, "path": str(path)}) from exc
    if not stat.S_ISREG(st.st_mode):
        raise OpenMontageAdapterError(
            "invalid_path", {"label": label, "path": str(path), "expect": "regular file"}
        )
    if check_nlink and st.st_nlink > 1:
        raise OpenMontageAdapterError("hardlink", {"label": label, "path": str(path), "nlink": st.st_nlink})


def _require_within(root: Path, candidate: Path, label: str) -> Path:
    resolved_root = root.resolve()
    resolved = candidate.resolve()
    inside = resolved.is_relative_to(resolved_root)
    if not inside:
        raise OpenMontageAdapterError(
            "path_traversal", {"label": label, "path": str(candidate), "root": str(root)}
        )
    return resolved


def _validate_allowed_commits(allowed_commits: set[str] | None) -> frozenset[str]:
    if allowed_commits is None:
        return DEFAULT_ALLOWED_COMMITS
    if not isinstance(allowed_commits, (set, frozenset, list, tuple)):
        raise OpenMontageAdapterError("invalid_config", {"field": "allowed_commits"})
    normalized = {str(c) for c in allowed_commits}
    if not normalized:
        raise OpenMontageAdapterError("invalid_config", {"field": "allowed_commits", "detail": "empty"})
    bad = sorted(c for c in normalized if not SHA_RE.fullmatch(c))
    if bad:
        raise OpenMontageAdapterError("invalid_config", {"field": "allowed_commits", "not_40_hex": bad})
    return frozenset(normalized)


# ---------------------------------------------------------------------------
# Immutability snapshots
# ---------------------------------------------------------------------------


def _open_no_follow(path: Path) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(str(path), flags)


def _snapshot_source(path: Path) -> dict[str, Any]:
    """Single-fd, no-reopen snapshot of the input video (no TOCTOU window).

    Opens O_RDONLY|O_NOFOLLOW once, fstats before hashing, hashes through the
    same fd, fstats after, and verifies the path still names that exact inode.
    """
    try:
        fd = _open_no_follow(path)
    except OSError as exc:
        raise OpenMontageAdapterError("invalid_path", {"label": "input_video", "path": str(path)}) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OpenMontageAdapterError(
                "invalid_path", {"label": "input_video", "path": str(path), "expect": "regular file"}
            )
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        st_after = os.fstat(fd)
    finally:
        os.close(fd)
    try:
        st_path = path.lstat()
    except OSError:
        raise OpenMontageAdapterError("immutable_source_violation", {"changes": ["replaced_during_snapshot"]})
    if (st.st_dev, st.st_ino) != (st_after.st_dev, st_after.st_ino) or (
        st.st_dev, st.st_ino
    ) != (st_path.st_dev, st_path.st_ino):
        raise OpenMontageAdapterError("immutable_source_violation", {"changes": ["replaced_during_snapshot"]})
    return {
        "device": st.st_dev,
        "inode": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "mode": st.st_mode,
        "sha256": digest.hexdigest(),
    }


def _source_changes(path: Path, before: dict[str, Any]) -> list[str]:
    try:
        fd = _open_no_follow(path)
    except OSError:
        return ["missing"]
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ["not_regular"]
        digest = hashlib.sha256()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                digest.update(chunk)
        except OSError:
            return ["unreadable"]
        st_after = os.fstat(fd)
    finally:
        os.close(fd)
    try:
        st_path = path.lstat()
    except OSError:
        return ["replaced_during_verification"]
    if (st.st_dev, st.st_ino) != (st_after.st_dev, st_after.st_ino) or (
        st.st_dev, st.st_ino
    ) != (st_path.st_dev, st_path.st_ino):
        return ["replaced_during_verification"]
    changed = []
    for key, attr in (
        ("device", "st_dev"),
        ("inode", "st_ino"),
        ("size", "st_size"),
        ("mtime_ns", "st_mtime_ns"),
        ("mode", "st_mode"),
    ):
        if before[key] != getattr(st, attr):
            changed.append(key)
    if before["sha256"] != digest.hexdigest():
        changed.append("sha256")
    return changed


class _PathReplacedDuringHash(Exception):
    """Internal: a path stopped naming the inode that was being hashed."""

    def __init__(self, rel: str) -> None:
        super().__init__(rel)
        self.rel = rel


def _hash_regular_file_stable(path: Path, rel: str, lstat_st: os.stat_result) -> str | None:
    """Content hash via one fd with full stability checks.

    * fstat before hashing and fstat after hashing (same fd identity);
    * the fd must match the caller's lstat (same inode we validated);
    * after hashing, the path is lstat'd again and must still name that
      exact inode (no swap while hashing).

    Returns ``None`` when the file cannot be opened (the caller decides how
    to fail closed); raises ``_PathReplacedDuringHash`` on identity breaks.
    """
    try:
        fd = _open_no_follow(path)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        st_after = os.fstat(fd)
    finally:
        os.close(fd)
    try:
        st_path = path.lstat()
    except OSError:
        raise _PathReplacedDuringHash(rel)
    if (
        (st.st_dev, st.st_ino) != (lstat_st.st_dev, lstat_st.st_ino)
        or (st_after.st_dev, st_after.st_ino) != (lstat_st.st_dev, lstat_st.st_ino)
        or (st_path.st_dev, st_path.st_ino) != (st.st_dev, st.st_ino)
    ):
        raise _PathReplacedDuringHash(rel)
    return digest.hexdigest()


def _snapshot_checkout(root: Path) -> dict[str, tuple[int, int, int, str | None]]:
    """Recursive snapshot; rejects symlink/special/hardlink anywhere in tree.

    Regular files carry a sha256 content hash (stable single-fd read), so
    same-size edits with restored mtimes are detected.
    """
    snapshot: dict[str, tuple[int, int, int, str | None]] = {}
    for path in sorted(root.rglob("*"), key=lambda p: str(p)):
        try:
            st = path.lstat()
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        if stat.S_ISLNK(st.st_mode):
            raise OpenMontageAdapterError("symlink", {"label": "checkout entry", "path": rel})
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            raise OpenMontageAdapterError("special", {"label": "checkout entry", "path": rel})
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            raise OpenMontageAdapterError("hardlink", {"label": "checkout entry", "path": rel, "nlink": st.st_nlink})
        if stat.S_ISREG(st.st_mode):
            try:
                content_sha = _hash_regular_file_stable(path, rel, st)
            except _PathReplacedDuringHash as exc:
                raise OpenMontageAdapterError("checkout_unstable", {"path": exc.rel}) from exc
        else:
            content_sha = None
        snapshot[rel] = (stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, content_sha)
    return snapshot


def _checkout_changes(
    before: dict[str, tuple[int, int, int, str | None]], root: Path
) -> list[str]:
    after = _snapshot_checkout(root)
    changed = [name for name in set(before) | set(after) if before.get(name) != after.get(name)]
    return sorted(changed)


# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------


def _is_dangerous_env(name: str) -> bool:
    return (
        name in _DANGEROUS_ENV
        or name.startswith("PYTHON")
        or name.startswith("DYLD_")
        or name.startswith("LD_")
        or name.startswith("GIT_")
    )


def _build_env(isolation: Path, env_allowlist: list[str] | None) -> dict[str, str]:
    isolation.mkdir(parents=True, exist_ok=True)
    home = isolation / "home"
    tmp = isolation / "tmp"
    home.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    for name in (env_allowlist or []):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise OpenMontageAdapterError("invalid_config", {"field": "env_allowlist", "name": name})
        if _is_dangerous_env(name):
            raise OpenMontageAdapterError(
                "invalid_config", {"field": "env_allowlist", "name": name, "detail": "dangerous override"}
            )
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    return env


def _env_token_values() -> list[str]:
    values = set()
    for value in os.environ.values():
        if isinstance(value, str) and len(value) >= 6 and not any(ch.isspace() for ch in value):
            values.add(value)
    return sorted(values, key=len, reverse=True)


def _sanitize_text(text: str) -> str:
    home = str(Path.home())
    tokens = _env_token_values()
    lines = []
    for line in text.splitlines():
        if _ENV_ASSIGN_RE.search(line):
            lines.append(_ENV_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=***", line))
            continue
        for token in tokens:
            if token in line:
                line = line.replace(token, "<redacted>")
        if home and home in line:
            line = line.replace(home, "<home>")
        lines.append(line)
    return "\n".join(lines)


def _sanitized_excerpt(stderr: bytes) -> str:
    text = _sanitize_text(stderr.decode("utf-8", errors="replace"))
    if len(text) > MAX_STDERR_EXCERPT:
        text = text[:MAX_STDERR_EXCERPT] + "\n...[truncated]"
    return text


# ---------------------------------------------------------------------------
# Subprocess runner: select-loop, caps, process-group kill
# ---------------------------------------------------------------------------


def _subprocess_runner(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: float,
    cancel_check: Callable[[], bool] | None,
) -> CompletedResult:
    if cancel_check is not None and cancel_check():
        raise OpenMontageAdapterError("cancelled", {"stage": "before_spawn"})
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )
    except OSError as exc:
        raise OpenMontageAdapterError("spawn_failed", {"argv": argv, "error": str(exc)}) from exc

    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    out_buf = bytearray()
    err_buf = bytearray()
    deadline = time.monotonic() + timeout_seconds
    live_fds = [out_fd, err_fd]

    def kill_group() -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            try:
                proc.kill()
            except OSError:
                pass
        proc.wait()

    def fail(reason: str, details: dict[str, Any]) -> None:
        kill_group()
        raise OpenMontageAdapterError(reason, details)

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fail("timeout", {"argv": argv, "timeout_seconds": timeout_seconds, "returncode": proc.poll()})
            if cancel_check is not None and cancel_check():
                fail("cancelled", {"stage": "running", "returncode": proc.poll()})
            if proc.poll() is not None and not live_fds:
                break
            if not live_fds:
                # Both pipes are EOF but the child is still alive (e.g. it
                # closed its streams and hung): keep polling the process
                # under the same deadline/cancel discipline; never block in
                # an unbounded wait.
                time.sleep(min(0.05, remaining))
                continue
            try:
                readable, _, _ = select.select(live_fds, [], [], min(0.1, remaining))
            except OSError:
                readable = []
            for fd in readable:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    # EOF: drop the fd from the poll set so an early-closed
                    # pipe cannot create a select hot-loop.
                    live_fds.remove(fd)
                    continue
                if fd == out_fd:
                    out_buf.extend(chunk)
                    if len(out_buf) > MAX_CAPTURE_STDOUT:
                        fail("output_overflow", {"stream": "stdout"})
                else:
                    err_buf.extend(chunk)
                    if len(err_buf) > MAX_CAPTURE_STDERR:
                        fail("output_overflow", {"stream": "stderr"})
        proc.wait()
    finally:
        proc.stdout.close()
        proc.stderr.close()
    return CompletedResult(proc.returncode, bytes(out_buf), bytes(err_buf))


# ---------------------------------------------------------------------------
# Driver scripts (this adapter's API-client code executed in the upstream
# process; NOT copies of upstream source).
# ---------------------------------------------------------------------------


_PROBE_SCRIPT = r"""
import importlib.util
import json
import shutil
import sys
from pathlib import Path

checkout = sys.argv[1]
sys.path.insert(0, checkout)

out = {"tool": None, "tool_error": None, "modules": {}, "deps": {}, "cli_surface": {}}


def probe_module(name):
    try:
        __import__(name)
        out["modules"][name] = "ok"
    except Exception as exc:
        out["modules"][name] = "error:%s:%s" % (type(exc).__name__, str(exc))


probe_module("tools.base_tool")
probe_module("tools.analysis.video_analyzer")
try:
    from tools.analysis.video_analyzer import VideoAnalyzer

    cls = VideoAnalyzer
    out["tool"] = {
        "name": cls.name,
        "version": cls.version,
        "capability": cls.capability,
        "provider": cls.provider,
        "tier": str(getattr(cls, "tier", None)),
        "stability": str(getattr(cls, "stability", None)),
        "execution_mode": str(getattr(cls, "execution_mode", None)),
        "determinism": str(getattr(cls, "determinism", None)),
        "runtime": str(getattr(cls, "runtime", None)),
        "dependencies": list(getattr(cls, "dependencies", []) or []),
        "capabilities": list(getattr(cls, "capabilities", []) or []),
        "input_schema": getattr(cls, "input_schema", None),
        "output_schema": getattr(cls, "output_schema", None),
    }
except Exception as exc:
    out["tool_error"] = "%s:%s" % (type(exc).__name__, str(exc))

for dep in ("numpy", "cv2", "scenedetect", "faster_whisper"):
    out["deps"][dep] = importlib.util.find_spec(dep) is not None
out["deps"]["ffmpeg"] = shutil.which("ffmpeg") is not None
out["deps"]["ffprobe"] = shutil.which("ffprobe") is not None

setup_py = Path(checkout) / "setup.py"
out["cli_surface"] = {
    "has_tools_main": importlib.util.find_spec("tools.__main__") is not None,
    "has_console_scripts": (
        "console_scripts" in setup_py.read_text(encoding="utf-8", errors="replace")
        if setup_py.is_file() else None
    ),
    "has_reference_analyst_skill": (Path(checkout) / "skills/meta/video-reference-analyst.md").is_file(),
}

print(json.dumps(out, sort_keys=True))
"""

_ANALYZE_SCRIPT = r"""
import hashlib
import json
import sys
from pathlib import Path

checkout, source, output_dir, depth, max_keyframes = sys.argv[1:6]
sys.path.insert(0, checkout)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


try:
    from tools.analysis.video_analyzer import VideoAnalyzer

    tool = VideoAnalyzer()
    result = tool.execute({
        "source": source,
        "analysis_depth": depth,
        "max_keyframes": int(max_keyframes),
        "output_dir": output_dir,
    })
    brief_path = Path(output_dir) / "video_analysis_brief.json"
    payload = {
        "ok": True,
        "tool_success": bool(getattr(result, "success", False)),
        "tool_error": getattr(result, "error", None),
        "duration_seconds": getattr(result, "duration_seconds", None),
        "artifacts": list(getattr(result, "artifacts", None) or []),
        "brief_sha256": sha256_file(brief_path) if brief_path.is_file() else None,
    }
except Exception as exc:
    payload = {"ok": False, "tool_success": False, "tool_error": "%s:%s" % (type(exc).__name__, str(exc))}

print(json.dumps(payload, sort_keys=True))
"""


# ---------------------------------------------------------------------------
# Identity (pin) resolution
# ---------------------------------------------------------------------------


def _git_head_commit(
    checkout: Path, env: dict[str, str], cancel_check: Callable[[], bool] | None,
    runner: Callable[..., CompletedResult],
) -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise OpenMontageAdapterError("git_unavailable", {"checkout": str(checkout)})
    result = runner(
        [git_bin, "-C", str(checkout), "rev-parse", "HEAD"],
        cwd=checkout,
        env=env,
        timeout_seconds=30.0,
        cancel_check=cancel_check,
    )
    if result.returncode != 0:
        raise OpenMontageAdapterError(
            "git_head_unreadable",
            {"checkout": str(checkout), "returncode": result.returncode, "stderr_sha256": _sha256_bytes(result.stderr)},
        )
    head = result.stdout.decode("utf-8", errors="replace").strip()
    if not SHA_RE.fullmatch(head):
        raise OpenMontageAdapterError("git_head_unreadable", {"checkout": str(checkout), "head": head[:80]})
    return head


def _read_marker(marker: Path) -> str:
    _check_plain_file(marker, "marker")
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise OpenMontageAdapterError("marker_unreadable", {"path": str(marker)}) from exc
    tokens = text.strip().split()
    if len(tokens) != 1 or not SHA_RE.fullmatch(tokens[0]):
        raise OpenMontageAdapterError("marker_invalid", {"path": str(marker), "content": text[:80]})
    return tokens[0]


def _tree_content_hash(root: Path) -> str:
    """Canonical tree-content SHA over the full recursive snapshot.

    Content-only binding (type/size/sha per regular file, names included);
    used to authorize marker-only checkouts that have no git history.
    """
    snapshot = _snapshot_checkout(root)
    digest = hashlib.sha256()
    for rel in sorted(snapshot):
        ftype, size, _mtime_ns, content_sha = snapshot[rel]
        digest.update(("%s\0%s\0%d\0%s\n" % (rel, ftype, size, content_sha or "-")).encode("utf-8"))
    return digest.hexdigest()


def _validate_untracked_allowlist(untracked_allowlist: set[str] | None) -> frozenset[str]:
    """Explicit minimal allowlist for untracked checkout entries; default none."""
    if untracked_allowlist is None:
        return frozenset()
    if not isinstance(untracked_allowlist, (set, frozenset, list, tuple)):
        raise OpenMontageAdapterError("invalid_config", {"field": "untracked_allowlist"})
    normalized: set[str] = set()
    for item in untracked_allowlist:
        text = str(item)
        path = Path(text)
        if (
            not text
            or text.startswith("/")
            or path.is_absolute()
            or ".." in path.parts
            or "\x00" in text
        ):
            raise OpenMontageAdapterError(
                "invalid_config", {"field": "untracked_allowlist", "path": text}
            )
        normalized.add(text.rstrip("/"))
    return frozenset(normalized)


def _git_checkout_clean(
    checkout: Path,
    env: dict[str, str],
    cancel_check: Callable[[], bool] | None,
    runner: Callable[..., CompletedResult],
    untracked_allowlist: frozenset[str],
) -> None:
    """The checkout must exactly match the pinned commit: no tracked/index
    diffs and no untracked entries outside the explicit minimal allowlist.

    Runs through the same restricted runner; ``GIT_OPTIONAL_LOCKS=0`` in the
    isolated env prevents git from mutating the index during the check.
    """
    git_bin = shutil.which("git")
    if git_bin is None:
        raise OpenMontageAdapterError("git_unavailable", {"checkout": str(checkout)})
    result = runner(
        [git_bin, "-C", str(checkout), "status", "--porcelain", "--untracked-files=all", "-z"],
        cwd=checkout,
        env=env,
        timeout_seconds=30.0,
        cancel_check=cancel_check,
    )
    if result.returncode != 0:
        raise OpenMontageAdapterError(
            "git_status_unreadable",
            {"checkout": str(checkout), "returncode": result.returncode,
             "stderr_sha256": _sha256_bytes(result.stderr)},
        )
    lines = [ln for ln in result.stdout.decode("utf-8", errors="replace").split("\0") if ln]
    if not lines:
        return
    non_untracked = [ln for ln in lines if not ln.startswith("??")]
    untracked = [ln[3:].rstrip("/") for ln in lines if ln.startswith("??")]
    disallowed = sorted(u for u in untracked if u not in untracked_allowlist)
    if non_untracked or disallowed:
        raise OpenMontageAdapterError(
            "checkout_dirty",
            {
                "entries": lines,
                "untracked_entries": untracked,
                "untracked_disallowed": disallowed,
            },
        )


def _checkout_identity(
    checkout: Path,
    allowed_commits: frozenset[str],
    marker_name: str | None,
    trusted_tree_sha256: str | None,
    env: dict[str, str],
    cancel_check: Callable[[], bool] | None,
    runner: Callable[..., CompletedResult],
) -> tuple[str, list[str], bool]:
    _reject_symlink_components(checkout, "checkout")
    _check_plain_dir(checkout, "checkout")
    _snapshot_checkout(checkout)  # tree-safety validation (symlink/special/hardlink)

    git_marker = checkout / ".git"
    has_git = git_marker.exists()
    if has_git and git_marker.is_symlink():
        raise OpenMontageAdapterError("symlink", {"label": "checkout .git", "path": str(git_marker)})
    if has_git:
        head = _git_head_commit(checkout, env, cancel_check, runner)
        if head not in allowed_commits:
            raise OpenMontageAdapterError(
                "commit_mismatch",
                {"source": "git_head", "found": head, "allowed": sorted(allowed_commits), "checkout": str(checkout)},
            )
        return head, ["git_head"], True

    if marker_name is None:
        raise OpenMontageAdapterError("no_commit_identity", {"checkout": str(checkout)})
    marker_rel = Path(marker_name)
    if marker_rel.is_absolute() or ".." in marker_rel.parts:
        raise OpenMontageAdapterError("invalid_config", {"field": "marker_name", "value": marker_name})
    marker = _require_within(checkout, checkout / marker_rel, "marker")
    if not marker.exists():
        raise OpenMontageAdapterError(
            "no_commit_identity",
            {"checkout": str(checkout), "detail": "no .git and no marker file"},
        )
    commit = _read_marker(marker)
    if commit not in allowed_commits:
        raise OpenMontageAdapterError(
            "commit_mismatch",
            {"source": "marker", "found": commit, "allowed": sorted(allowed_commits), "path": str(marker)},
        )
    if trusted_tree_sha256 is None:
        raise OpenMontageAdapterError(
            "no_trusted_tree_identity",
            {"checkout": str(checkout), "detail": "marker-only checkout needs trusted_tree_sha256"},
        )
    if not re.fullmatch(r"[0-9a-f]{64}", trusted_tree_sha256):
        raise OpenMontageAdapterError("invalid_config", {"field": "trusted_tree_sha256"})
    tree_sha = _tree_content_hash(checkout)
    if tree_sha != trusted_tree_sha256:
        raise OpenMontageAdapterError(
            "tree_identity_mismatch",
            {"expected": trusted_tree_sha256, "found": tree_sha, "checkout": str(checkout)},
        )
    return commit, ["marker", "tree_sha256"], False


def _license_status(checkout: Path) -> dict[str, Any]:
    for name in UPSTREAM_LICENSE_FILES:
        candidate = checkout / name
        if candidate.is_file() and not candidate.is_symlink():
            try:
                head = candidate.read_text(encoding="utf-8", errors="replace")[:200]
            except OSError:
                head = ""
            return {"license": UPSTREAM_LICENSE, "license_verified": "AGPL" in head.upper(), "license_file": name}
    return {"license": UPSTREAM_LICENSE, "license_verified": False, "license_file": None}


# ---------------------------------------------------------------------------
# Output dir validation, walking, exclusive receipt write
# ---------------------------------------------------------------------------


def _validate_output_dir(output_dir: Path, checkout: Path) -> None:
    _reject_symlink_components(output_dir, "output_dir")
    _check_plain_dir(output_dir, "output_dir")
    try:
        entries = list(output_dir.iterdir())
    except OSError as exc:
        raise OpenMontageAdapterError("invalid_path", {"label": "output_dir", "error": str(exc)}) from exc
    if entries:
        raise OpenMontageAdapterError("output_dir_not_empty", {"path": str(output_dir)})
    if output_dir.resolve().is_relative_to(checkout.resolve()):
        raise OpenMontageAdapterError(
            "output_inside_checkout", {"output_dir": str(output_dir), "checkout": str(checkout)}
        )


@dataclass
class _BoundOutput:
    """Output root pinned to an O_DIRECTORY|O_NOFOLLOW fd + dev/ino."""

    fd: int
    path: Path
    dev: int
    ino: int


def _open_bound_output(output_dir: Path) -> _BoundOutput:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(output_dir), flags)
    except OSError as exc:
        raise OpenMontageAdapterError("invalid_path", {"label": "output_dir", "error": str(exc)}) from exc
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise OpenMontageAdapterError("invalid_path", {"label": "output_dir", "error": str(exc)}) from exc
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        raise OpenMontageAdapterError("invalid_path", {"label": "output_dir", "expect": "directory"})
    return _BoundOutput(fd=fd, path=output_dir, dev=st.st_dev, ino=st.st_ino)


def _verify_output_binding(bound: _BoundOutput) -> None:
    """The public path must still name the bound inode with no symlink
    components; otherwise the root was swapped and everything fails closed."""
    try:
        st = bound.path.lstat()
    except OSError as exc:
        raise OpenMontageAdapterError("output_root_swapped", {"path": str(bound.path)}) from exc
    if (st.st_dev, st.st_ino) != (bound.dev, bound.ino):
        raise OpenMontageAdapterError("output_root_swapped", {"path": str(bound.path)})
    _reject_symlink_components(bound.path, "output_dir")


def _walk_output(bound: _BoundOutput) -> list[dict[str, Any]]:
    """Validate and enumerate the output tree under the bound root.

    Runs with the public path but is bracketed by root-binding checks and
    hashes every regular file through a stable fd with a final path-identity
    check, so a root swap or in-place replacement fails closed.
    """
    _verify_output_binding(bound)
    entries: list[dict[str, Any]] = []
    for path in sorted(bound.path.rglob("*"), key=lambda p: str(p)):
        rel = path.relative_to(bound.path)
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise OpenMontageAdapterError("output_escape", {"path": rel.as_posix(), "kind": "symlink"})
        if stat.S_ISDIR(st.st_mode):
            entries.append({"path": rel.as_posix(), "type": "dir"})
        elif stat.S_ISREG(st.st_mode):
            if st.st_nlink > 1:
                raise OpenMontageAdapterError(
                    "output_escape", {"path": rel.as_posix(), "kind": "hardlink", "nlink": st.st_nlink}
                )
            try:
                sha = _hash_regular_file_stable(path, rel.as_posix(), st)
            except _PathReplacedDuringHash as exc:
                raise OpenMontageAdapterError(
                    "output_escape", {"path": exc.rel, "kind": "replaced"}
                ) from exc
            if sha is None:
                raise OpenMontageAdapterError(
                    "output_escape", {"path": rel.as_posix(), "kind": "replaced"}
                )
            entries.append(
                {
                    "path": rel.as_posix(),
                    "type": "file",
                    "size_bytes": st.st_size,
                    "sha256": sha,
                }
            )
        else:
            raise OpenMontageAdapterError("output_escape", {"path": rel.as_posix(), "kind": "special"})
    _verify_output_binding(bound)
    return entries


def _serialize_receipt(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _unlink_receipt_if_ours(bound: _BoundOutput, st_fd: os.stat_result | None) -> None:
    """Best-effort removal of a receipt we created, guarded by inode identity
    so a replaced path is never unlinked."""
    if st_fd is None:
        return
    try:
        st_now = os.stat(RECEIPT_NAME, dir_fd=bound.fd, follow_symlinks=False)
    except OSError:
        return
    if (st_now.st_dev, st_now.st_ino) == (st_fd.st_dev, st_fd.st_ino):
        try:
            os.unlink(RECEIPT_NAME, dir_fd=bound.fd)
        except OSError:
            pass


def _write_receipt_bound(bound: _BoundOutput, payload: dict[str, Any]) -> None:
    """Exclusive, fsynced receipt write via the bound dirfd (openat), never
    through the public path, followed by a durable read-back verifying
    bytes/JSON/self-hash exactly."""
    _verify_output_binding(bound)
    data = _serialize_receipt(payload)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(RECEIPT_NAME, flags, 0o600, dir_fd=bound.fd)
    except FileExistsError as exc:
        raise OpenMontageAdapterError(
            "receipt_exists", {"path": str(bound.path / RECEIPT_NAME), "kind": "file"}
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OpenMontageAdapterError(
                "receipt_exists", {"path": str(bound.path / RECEIPT_NAME), "kind": "symlink"}
            ) from exc
        raise OpenMontageAdapterError("receipt_write_failed", {"error": str(exc)}) from exc
    st_fd: os.stat_result | None = None
    try:
        try:
            st_fd = os.fstat(fd)
            view = memoryview(data)
            written = 0
            while written < len(view):
                try:
                    n = os.write(fd, view[written:])
                except OSError as exc:
                    raise OpenMontageAdapterError("receipt_write_failed", {"error": str(exc)}) from exc
                if n is None or n <= 0:
                    raise OpenMontageAdapterError(
                        "receipt_write_failed", {"detail": "short write", "written": written}
                    )
                written += n
            os.fsync(fd)
            st_fd_after = os.fstat(fd)
            st_path = os.stat(RECEIPT_NAME, dir_fd=bound.fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(st_fd_after.st_mode)
                or st_fd_after.st_nlink != 1
                or not stat.S_ISREG(st_path.st_mode)
                or st_path.st_nlink != 1
                or (st_fd_after.st_dev, st_fd_after.st_ino) != (st_path.st_dev, st_path.st_ino)
            ):
                raise OpenMontageAdapterError(
                    "receipt_write_failed",
                    {"detail": "receipt not a plain nlink=1 file at its path", "nlink": st_fd_after.st_nlink},
                )
        except OSError as exc:
            raise OpenMontageAdapterError("receipt_write_failed", {"error": str(exc)}) from exc
    except OpenMontageAdapterError:
        _unlink_receipt_if_ours(bound, st_fd)
        raise
    finally:
        os.close(fd)

    # Durable read-back through the bound dirfd.
    try:
        rfd = os.open(
            RECEIPT_NAME,
            os.O_RDONLY | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0),
            dir_fd=bound.fd,
        )
    except OSError as exc:
        _unlink_receipt_if_ours(bound, st_fd)
        raise OpenMontageAdapterError("receipt_verify_failed", {"error": str(exc)}) from exc
    try:
        try:
            st_rfd = os.fstat(rfd)
            read_back = b""
            while True:
                chunk = os.read(rfd, 65536)
                if not chunk:
                    break
                read_back += chunk
        except OSError as exc:
            raise OpenMontageAdapterError("receipt_verify_failed", {"error": str(exc)}) from exc
        if (st_rfd.st_dev, st_rfd.st_ino) != (st_fd.st_dev, st_fd.st_ino):
            raise OpenMontageAdapterError("receipt_verify_failed", {"detail": "read-back inode mismatch"})
        if read_back != data:
            raise OpenMontageAdapterError("receipt_verify_failed", {"detail": "bytes mismatch"})
        try:
            parsed = json.loads(read_back.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise OpenMontageAdapterError("receipt_verify_failed", {"detail": "not JSON"}) from exc
        if parsed != payload:
            raise OpenMontageAdapterError("receipt_verify_failed", {"detail": "json mismatch"})
        if parsed.get("receipt_sha256") != _canonical_receipt_sha256(parsed):
            raise OpenMontageAdapterError("receipt_verify_failed", {"detail": "self hash mismatch"})
    except OpenMontageAdapterError:
        _unlink_receipt_if_ours(bound, st_fd)
        raise
    finally:
        os.close(rfd)
    _verify_output_binding(bound)


def _canonical_receipt_sha256(payload: dict[str, Any]) -> str:
    """Canonical self hash: SHA-256 of the receipt with the self-referential
    ``receipt_sha256`` field removed.  Consumers recompute it identically."""
    stripped = dict(payload)
    stripped.pop("receipt_sha256", None)
    return _sha256_bytes(_serialize_receipt(stripped))


# ---------------------------------------------------------------------------
# Shared plumbing
# ---------------------------------------------------------------------------


def _parse_json_stdout(stdout: bytes, stage: str) -> dict[str, Any]:
    try:
        value = json.loads(stdout.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OpenMontageAdapterError("unknown_output", {"stage": stage, "error": str(exc)}) from exc
    if not isinstance(value, dict):
        raise OpenMontageAdapterError("unknown_output", {"stage": stage, "detail": "stdout not a JSON object"})
    return value


def _checkout_ctx(
    checkout: str | Path,
    marker_name: str | None,
    allowed_commits: set[str] | None,
    trusted_tree_sha256: str | None,
    untracked_allowlist: set[str] | None,
    python_bin: str | Path | None,
    env: dict[str, str],
    cancel_check: Callable[[], bool] | None,
    runner: Callable[..., CompletedResult],
) -> dict[str, Any]:
    allowed = _validate_allowed_commits(allowed_commits)
    untracked_allowed = _validate_untracked_allowlist(untracked_allowlist)
    checkout_path = Path(checkout)
    commit, sources, git_mode = _checkout_identity(
        checkout_path, allowed, marker_name, trusted_tree_sha256, env, cancel_check, runner
    )
    if git_mode:
        _git_checkout_clean(checkout_path, env, cancel_check, runner, untracked_allowed)
    python = Path(python_bin if python_bin is not None else sys.executable)
    if not python.is_file() or not os.access(str(python), os.X_OK):
        raise OpenMontageAdapterError("invalid_entry", {"path": str(python)})
    return {
        "checkout": checkout_path.resolve(),
        "python": python,
        "commit": commit,
        "identity_sources": sources,
        "git_mode": git_mode,
        "untracked_allowlist": untracked_allowed,
        "allowed": allowed,
        "license": _license_status(checkout_path),
    }


def _failure_receipt(exc: OpenMontageAdapterError, operation: str, start: float) -> dict[str, Any]:
    receipt = {
        "adapter": {"name": ADAPTER_NAME, "version": ADAPTER_VERSION, "operation": operation},
        "status": "failed",
        "reason": exc.reason,
        "details": exc.details,
        "failed_steps": [],
        "duration_seconds": round(time.monotonic() - start, 3),
    }
    receipt["receipt_sha256"] = _canonical_receipt_sha256(receipt)
    return receipt


def _receipt_base(ctx: dict[str, Any], operation: str, argv: list[str], cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    return {
        "adapter": {"name": ADAPTER_NAME, "version": ADAPTER_VERSION, "operation": operation},
        "upstream": {
            "name": UPSTREAM_NAME,
            "repo_url": UPSTREAM_REPO_URL,
            "license": ctx["license"]["license"],
            "license_verified": ctx["license"]["license_verified"],
            "license_file": ctx["license"]["license_file"],
            "commit": ctx["commit"],
            "identity_sources": ctx["identity_sources"],
            "allowed_commits": sorted(ctx["allowed"]),
        },
        "invocation": {
            "argv": list(argv),
            "cwd": str(cwd),
            "shell": False,
            "env_keys": sorted(env),
            "env_home": env.get("HOME"),
            "env_tmpdir": env.get("TMPDIR"),
        },
        "failed_steps": [],
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def probe(
    *,
    checkout: str | Path,
    marker_name: str | None = DEFAULT_MARKER_NAME,
    allowed_commits: set[str] | None = None,
    trusted_tree_sha256: str | None = None,
    untracked_allowlist: set[str] | None = None,
    python_bin: str | Path | None = None,
    timeout_seconds: float = 60.0,
    cancel_check: Callable[[], bool] | None = None,
    runner: Callable[..., CompletedResult] | None = None,
    env_allowlist: list[str] | None = None,
) -> dict[str, Any]:
    """Capability probe of the pinned upstream checkout (fail-closed).

    Runs upstream's in-process tool metadata surface and reports which
    mechanical sub-tools and runtime dependencies are importable.  Structured
    diagnostic only: never a visual analysis, never a ``verified`` claim.
    """
    start = time.monotonic()
    isolation: Path | None = None
    ctx: dict[str, Any] | None = None
    before: dict[str, tuple[int, int, int, str | None]] | None = None
    try:
        if timeout_seconds is None or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise OpenMontageAdapterError("invalid_config", {"field": "timeout_seconds"})
        real_runner = runner or _subprocess_runner
        isolation = Path(tempfile.mkdtemp(prefix="om_probe_"))
        env = _build_env(isolation, env_allowlist)
        ctx = _checkout_ctx(
            checkout, marker_name, allowed_commits, trusted_tree_sha256, untracked_allowlist,
            python_bin, env, cancel_check, real_runner,
        )
        before = _snapshot_checkout(ctx["checkout"])
        argv = [str(ctx["python"]), "-c", _PROBE_SCRIPT, str(ctx["checkout"])]
        if cancel_check and cancel_check():
            raise OpenMontageAdapterError("cancelled", {"stage": "before_probe"})
        result = real_runner(
            argv, cwd=isolation, env=env, timeout_seconds=timeout_seconds, cancel_check=cancel_check
        )
        if ctx["git_mode"]:
            _git_checkout_clean(
                ctx["checkout"], env, cancel_check, real_runner, ctx["untracked_allowlist"]
            )
        changed = _checkout_changes(before, ctx["checkout"])
        if changed:
            raise OpenMontageAdapterError("checkout_modified", {"changed": changed})
        if result.returncode != 0:
            raise OpenMontageAdapterError(
                "upstream_exit",
                {"returncode": result.returncode, "stderr_sha256": _sha256_bytes(result.stderr),
                 "stderr_excerpt": _sanitized_excerpt(result.stderr)},
            )
        envelope = _parse_json_stdout(result.stdout, "probe")
        for key in ("tool", "modules", "deps", "cli_surface"):
            if key not in envelope:
                raise OpenMontageAdapterError("unknown_output", {"stage": "probe", "missing": key})
        if envelope["tool"] is None and not envelope.get("tool_error"):
            raise OpenMontageAdapterError("unknown_output", {"stage": "probe", "detail": "no tool metadata"})
        tool = envelope["tool"]
        if tool is not None:
            for key in ("name", "version", "capability", "provider", "input_schema"):
                if key not in tool:
                    raise OpenMontageAdapterError("unknown_output", {"stage": "probe", "missing": f"tool.{key}"})
        failed_steps = [f"module:{name}" for name, state in envelope["modules"].items() if state != "ok"]
        if envelope.get("tool_error"):
            failed_steps.append("module:tools.analysis.video_analyzer")

        receipt = _receipt_base(ctx, "probe", argv, isolation, env)
        receipt["status"] = "ok"
        receipt["result_class"] = "capability_probe"
        receipt["run"] = {
            "exit_code": result.returncode,
            "duration_seconds": round(time.monotonic() - start, 3),
            "stdout_sha256": _sha256_bytes(result.stdout),
            "stderr_sha256": _sha256_bytes(result.stderr),
            "stderr_sanitized_excerpt": _sanitized_excerpt(result.stderr),
        }
        receipt["probe"] = {
            "tool": tool,
            "tool_error": _sanitize_text(envelope.get("tool_error")) if envelope.get("tool_error") else None,
            "modules": envelope["modules"],
            "deps": envelope["deps"],
            "cli_surface": envelope["cli_surface"],
        }
        receipt["failed_steps"] = failed_steps
        receipt["note"] = (
            "Declared upstream entry (skills/meta/video-reference-analyst.md): "
            "video_analyzer.execute({source, analysis_depth, max_keyframes}); clip_search is not "
            "the reference-analysis entry. The skill requires the Agent, not this adapter, to read "
            "keyframes. Outputs are unverified raw mechanical data."
        )
        receipt["receipt_sha256"] = _canonical_receipt_sha256(receipt)
        return receipt
    except OpenMontageAdapterError as exc:
        if ctx is not None and before is not None:
            try:
                changed = _checkout_changes(before, ctx["checkout"])
            except OpenMontageAdapterError as exc2:
                changed = [exc2.reason]
            if changed:
                exc = OpenMontageAdapterError("checkout_modified", {"changed": changed})
        return _failure_receipt(exc, "probe", start)
    finally:
        if isolation is not None:
            shutil.rmtree(isolation, ignore_errors=True)


def analyze(
    *,
    checkout: str | Path,
    input_video: str | Path,
    output_dir: str | Path,
    marker_name: str | None = DEFAULT_MARKER_NAME,
    allowed_commits: set[str] | None = None,
    trusted_tree_sha256: str | None = None,
    untracked_allowlist: set[str] | None = None,
    python_bin: str | Path | None = None,
    analysis_depth: str = "standard",
    max_keyframes: int = 20,
    timeout_seconds: float = 600.0,
    cancel_check: Callable[[], bool] | None = None,
    runner: Callable[..., CompletedResult] | None = None,
    env_allowlist: list[str] | None = None,
    write_receipt: bool = True,
) -> dict[str, Any]:
    """Run upstream ``video_analyzer.execute`` on a local file (fail-closed).

    Result is upstream's raw ``VideoAnalysisBrief`` plus a wrapper receipt,
    classified ``unverified_raw`` -- never ``verified``; Agent frame
    interpretation is not performed here.
    """
    start = time.monotonic()
    isolation: Path | None = None
    source_before: dict[str, Any] | None = None
    ctx: dict[str, Any] | None = None
    before: dict[str, tuple[int, int, int, str | None]] | None = None
    bound: _BoundOutput | None = None
    run_started = False
    out: Path | None = None
    try:
        if timeout_seconds is None or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise OpenMontageAdapterError("invalid_config", {"field": "timeout_seconds"})
        if analysis_depth not in ANALYSIS_DEPTHS:
            raise OpenMontageAdapterError("invalid_config", {"field": "analysis_depth", "value": analysis_depth})
        if isinstance(max_keyframes, bool) or not isinstance(max_keyframes, int) or not (1 <= max_keyframes <= 50):
            raise OpenMontageAdapterError("invalid_config", {"field": "max_keyframes", "value": max_keyframes})

        source_text = str(input_video)
        if "://" in source_text or source_text.startswith("www."):
            raise OpenMontageAdapterError("invalid_source", {"detail": "URL sources rejected; local files only"})
        raw_video = Path(input_video)
        _reject_symlink_components(raw_video, "input_video")
        video = raw_video.resolve()
        _check_plain_file(video, "input_video")
        if not os.access(str(video), os.R_OK):
            raise OpenMontageAdapterError("invalid_path", {"label": "input_video", "detail": "not readable"})
        source_before = _snapshot_source(video)  # BEFORE any upstream action

        checkout_path = Path(checkout)
        _reject_symlink_components(checkout_path, "checkout")
        _check_plain_dir(checkout_path, "checkout")
        raw_out = Path(output_dir)
        _validate_output_dir(raw_out, checkout_path.resolve())
        bound = _open_bound_output(raw_out.resolve())

        real_runner = runner or _subprocess_runner
        isolation = Path(tempfile.mkdtemp(prefix="om_analyze_"))
        env = _build_env(isolation, env_allowlist)
        ctx = _checkout_ctx(
            checkout_path, marker_name, allowed_commits, trusted_tree_sha256, untracked_allowlist,
            python_bin, env, cancel_check, real_runner,
        )
        before = _snapshot_checkout(ctx["checkout"])
        out = raw_out.resolve()
        argv = [
            str(ctx["python"]), "-c", _ANALYZE_SCRIPT,
            str(ctx["checkout"]), str(video), str(out), analysis_depth, str(max_keyframes),
        ]
        run_started = True
        if cancel_check and cancel_check():
            raise OpenMontageAdapterError("cancelled", {"stage": "before_run"})
        result = real_runner(
            argv, cwd=out, env=env, timeout_seconds=timeout_seconds, cancel_check=cancel_check
        )
        if ctx["git_mode"]:
            _git_checkout_clean(
                ctx["checkout"], env, cancel_check, real_runner, ctx["untracked_allowlist"]
            )
        changed = _checkout_changes(before, ctx["checkout"])
        if changed:
            raise OpenMontageAdapterError("checkout_modified", {"changed": changed})
        validated = _validate_run_result(result, out, video, start, bound)
        source_changes = _source_changes(video, source_before)
        if source_changes:
            raise OpenMontageAdapterError("immutable_source_violation", {"changes": source_changes})

        # Validate and enumerate the full upstream payload BEFORE any receipt
        # exists, so the manifest is named payload_output_entries and never
        # claims to include the receipt.  This walk also runs when
        # write_receipt=False and rejects symlink/hardlink/special output.
        payload_entries = _walk_output(bound)

        receipt = _receipt_base(ctx, "analyze", argv, out, env)
        receipt["run"] = {
            "exit_code": result.returncode,
            "duration_seconds": round(time.monotonic() - start, 3),
            "stdout_sha256": _sha256_bytes(result.stdout),
            "stderr_sha256": _sha256_bytes(result.stderr),
            "stderr_sanitized_excerpt": _sanitized_excerpt(result.stderr),
        }
        receipt["result"] = {
            "result_class": "unverified_raw",
            "brief_sha256": validated["brief_sha256"],
            "brief_path": str(out / "video_analysis_brief.json"),
            "analysis_depth": validated["analysis_depth"],
            "upstream_steps_completed": validated["steps_completed"],
            "input": {"path": str(video), "size_bytes": source_before["size"], "sha256": source_before["sha256"]},
            "keyframe_paths": validated["keyframe_paths"],
            "payload_output_entries": payload_entries,
        }
        receipt["failed_steps"] = validated["failed_steps"]
        if validated["failed_steps"]:
            receipt["status"] = "failed"
            receipt["reason"] = "upstream_steps_failed"
        else:
            receipt["status"] = "ok"
        if write_receipt:
            # Single final receipt: records its own path and a canonical
            # self hash (the field is excluded from its own hash), written
            # once exclusively with fsync.  The returned dict is byte-for-
            # byte the JSON that lands on disk.
            receipt["receipt_path"] = str(out / RECEIPT_NAME)
            receipt["receipt_sha256"] = _canonical_receipt_sha256(receipt)
            _write_receipt_bound(bound, receipt)
        return receipt
    except OpenMontageAdapterError as exc:
        if source_before is not None and video is not None:
            source_changes = _source_changes(video, source_before)
            if source_changes:
                exc = OpenMontageAdapterError("immutable_source_violation", {"changes": source_changes})
        if (
            exc.reason != "immutable_source_violation"
            and ctx is not None
            and before is not None
        ):
            try:
                changed = _checkout_changes(before, ctx["checkout"])
            except OpenMontageAdapterError as exc2:
                changed = [exc2.reason]
            if changed:
                exc = OpenMontageAdapterError("checkout_modified", {"changed": changed})
        receipt = _failure_receipt(exc, "analyze", start)
        if run_started and out is not None and write_receipt and bound is not None:
            try:
                _write_receipt_bound(bound, receipt)
            except OpenMontageAdapterError as write_exc:
                # Never overwrite an existing (possibly success) receipt; the
                # appended write error is reflected in a recomputed self hash
                # so the returned receipt is always self-consistent.
                receipt["receipt_write_error"] = write_exc.reason
                receipt["receipt_sha256"] = _canonical_receipt_sha256(receipt)
        return receipt
    finally:
        if bound is not None:
            os.close(bound.fd)
        if isolation is not None:
            shutil.rmtree(isolation, ignore_errors=True)


def _validate_run_result(
    result: CompletedResult, out: Path, video: Path, start: float, bound: _BoundOutput
) -> dict[str, Any]:
    _verify_output_binding(bound)
    if result.returncode != 0:
        raise OpenMontageAdapterError(
            "upstream_exit",
            {"returncode": result.returncode, "stderr_sha256": _sha256_bytes(result.stderr),
             "stderr_excerpt": _sanitized_excerpt(result.stderr)},
        )
    envelope = _parse_json_stdout(result.stdout, "analyze")
    for key in ("ok", "tool_success", "tool_error", "brief_sha256"):
        if key not in envelope:
            raise OpenMontageAdapterError("unknown_output", {"stage": "analyze", "missing": key})
    if not envelope.get("ok"):
        raise OpenMontageAdapterError(
            "upstream_exception", {"tool_error": _sanitize_text(envelope.get("tool_error") or "")}
        )
    if not envelope.get("tool_success"):
        raise OpenMontageAdapterError(
            "upstream_tool_failed", {"tool_error": _sanitize_text(envelope.get("tool_error") or "")}
        )

    brief_path = out / "video_analysis_brief.json"
    if not brief_path.is_file() or brief_path.is_symlink():
        raise OpenMontageAdapterError("partial_output", {"detail": "brief missing", "path": str(brief_path)})
    local_sha = _sha256_file(brief_path)
    if envelope.get("brief_sha256") != local_sha:
        raise OpenMontageAdapterError(
            "receipt_mismatch", {"driver_sha256": envelope.get("brief_sha256"), "local_sha256": local_sha}
        )
    try:
        brief = json.loads(brief_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OpenMontageAdapterError("unknown_output", {"stage": "analyze", "detail": "brief not JSON"}) from exc
    if not isinstance(brief, dict):
        raise OpenMontageAdapterError("unknown_output", {"stage": "analyze", "detail": "brief not object"})
    missing = [key for key in ("version", "source", "content_analysis", "structure_analysis", "_analysis_meta")
               if key not in brief]
    if missing:
        raise OpenMontageAdapterError("partial_output", {"detail": "brief missing keys", "keys": missing})
    source_info = brief["source"]
    if not isinstance(source_info, dict) or source_info.get("local_path") != str(video) or source_info.get("type") != "local_file":
        raise OpenMontageAdapterError(
            "partial_output",
            {"detail": "brief source identity mismatch", "local_path": source_info.get("local_path"),
             "type": source_info.get("type"), "expected_path": str(video)},
        )
    meta = brief["_analysis_meta"]
    if not isinstance(meta, dict) or not isinstance(meta.get("steps_completed"), list) or not isinstance(meta.get("steps_failed"), list):
        raise OpenMontageAdapterError("partial_output", {"detail": "brief _analysis_meta malformed"})
    failed_steps = [str(item) for item in meta["steps_failed"]]

    keyframes = brief.get("keyframes", [])
    if not isinstance(keyframes, list):
        raise OpenMontageAdapterError("partial_output", {"detail": "brief.keyframes not list"})
    keyframe_dir = out / "keyframes"
    frame_paths: list[str] = []
    for index, frame in enumerate(keyframes):
        if not isinstance(frame, dict) or "path" not in frame or "timestamp" not in frame:
            raise OpenMontageAdapterError("partial_output", {"detail": f"keyframes[{index}] malformed"})
        candidate = Path(frame["path"])
        if not candidate.is_absolute():
            candidate = keyframe_dir / candidate
        _reject_symlink_components(candidate, "keyframe")
        resolved = _require_within(out, candidate, "keyframe")
        if not resolved.is_file() or resolved.is_symlink():
            raise OpenMontageAdapterError("partial_output", {"detail": f"keyframes[{index}] file missing", "path": frame["path"]})
        frame_paths.append(resolved.as_posix())
    if keyframes:
        if not keyframe_dir.is_dir():
            raise OpenMontageAdapterError("partial_output", {"detail": "keyframes dir missing"})
        if len(sorted(keyframe_dir.glob("*.jpg"))) != len(keyframes):
            raise OpenMontageAdapterError(
                "partial_output", {"detail": "keyframe count mismatch", "brief": len(keyframes)}
            )
    return {
        "brief_sha256": local_sha,
        "analysis_depth": meta.get("depth"),
        "steps_completed": [str(item) for item in meta["steps_completed"]],
        "failed_steps": failed_steps,
        "keyframe_paths": frame_paths,
    }
