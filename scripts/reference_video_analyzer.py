"""Local reference video mechanical analyzer.

This module produces *mechanical* evidence only: ffprobe version and
duration, ffmpeg scene-change shot boundaries, and ordered temporal frames
inside every shot.  It never performs visual understanding, never writes a
``reference_frame_review``, and never analyzes audio.

Guarantees
----------
* Source must be an absolute path to a regular local video file; symlinks
  are rejected and the source is never written.
* Output directory must be absolute, must not exist or must be empty, and
  every artifact/receipt/frame write is exclusive; existing non-empty
  results are never overwritten.
* The source video's SHA-256, size and mtime are verified before and after
  analysis; any change fails the run.
* All local tools run through argv (never a shell) with a shared capped
  pipe runner: both stdout and stderr are drained under a real wall-clock
  deadline from spawn with fixed byte caps (``MAX_TOOL_STDOUT_BYTES`` /
  ``MAX_TOOL_STDERR_BYTES`` for text tools, ``MAX_FRAME_BYTES`` /
  ``MAX_STDERR_BYTES`` for frame pipes) and kill/reap/close on timeout or
  overflow, so malicious or extreme media cannot exhaust memory through
  unbounded ``capture_output`` buffering.  Timeouts must be finite and
  positive (``None`` is rejected for ``probe_timeout``/``frame_timeout``;
  ``detect_timeout=None`` only means it is derived from the probed
  duration).  Scene boundaries are rejected when NaN, negative, out of the
  media duration, duplicated, or non-monotonic.  Duration/shot/keyframe
  limits have explicit finite defaults (``None`` is rejected, never
  unlimited).
* The source snapshot (SHA-256/size/mtime) is recorded before any local
  tool runs and re-checked after every frame is extracted; the output
  directory and its parent chain must be free of attacker-controlled
  symlink components (system shims directly under the filesystem root such
  as macOS ``/var`` are allowed), while the source leaf alone must not be a
  symlink so external media libraries reached through symlinked parents
  stay usable.
* Frames are extracted in memory: ffmpeg writes a single PNG frame to
  ``image2pipe``/``-`` (stdout), the binary frame runner drains both pipes
  through a selectors loop with a real wall-clock deadline from spawn and
  hard caps on both stdout (``MAX_FRAME_BYTES``) and stderr
  (``MAX_STDERR_BYTES``); timeout/overflow kills and reaps the child and
  closes every pipe with deterministic error priority and no leftover
  threads.  This process creates the frame file with an exclusive
  ``O_CREAT|O_EXCL|O_NOFOLLOW`` ``openat`` on the bound frames-directory
  fd.  ``-n`` has no meaning for pipes and is therefore never used; the
  no-overwrite guarantee comes from the exclusive in-process open, and a
  swapped ``frames`` path can at most produce in-memory bytes -- never a
  file outside the run.  Each created frame gets a stable fingerprint
  (dev/ino/size/sha256) recorded at exclusive-create time, and is
  re-verified through the bound fd (openat O_NOFOLLOW, fstat-before/hash/
  fstat-after on one fd) after the builder and validator re-open it via
  the public path, before and after every completion-file write, and at
  the end of the run; the artifact's recorded frame SHA must match the
  bound-fd snapshot.
* The output and frames directories are identity-bound right after
  preparation by holding ``O_DIRECTORY|O_NOFOLLOW`` fds plus their
  (dev/ino/mode/realpath) stat; nlink is excluded for directories because
  macOS APFS counts entries in directory nlink.  The binding is re-verified
  (public path still resolves to the bound dev/ino, no new symlink
  components, frames still strictly inside the original output, fds still
  match) before and after every external tool call and before every
  completion/diagnostic/frame write, so a runner that swaps ``frames`` for
  a symlink to an external directory cannot smuggle frames or completion
  files out of the run.
* The source snapshot is taken with ``O_NOFOLLOW`` and fstat-before/hash/
  fstat-after on a single fd, verified after every stage that reads the
  source, cross-checked against the built artifact SHA, and verified once
  more after every completion file is written and durable.
* Completion files are written with exclusive ``O_NOFOLLOW`` fds opened
  relative to the bound output-directory fd (``openat`` on a fixed
  basename, never through the public path), fsynced, single-hard-link
  checked, and re-verified after writing from a single opened fd whose
  fstat is authoritative (regular, nlink 1, exact write-time dev/ino/size,
  parseable, self-hash consistent).  Diagnostics are best-effort exclusive
  ``O_NOFOLLOW`` ``openat`` writes that never overwrite, follow or unlink
  an existing path.  Frame files are created the same way relative to the
  bound frames-directory fd.
* Any failure removes the two completion files created by this run, so
  neither ARTIFACT_FILENAME nor RECEIPT_FILENAME can survive a failed run;
  cleanup itself is skipped when the directory binding no longer verifies
  (so external targets are never deleted), and entries are removed only
  while they still name the exact inodes this run created -- unknown or
  attacker-replaced entries are preserved.
* The final artifact is built by
  ``phase17_contracts.build_reference_mechanical_analysis`` and validated by
  ``phase17_contracts.validate_reference_mechanical_analysis`` before it is
  written.  Failures are fail-closed: no completion JSON is left behind; a
  clearly named diagnostics log may remain.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import selectors
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from .editing_blueprint import canonical_sha256
    from .phase17_contracts import (
        build_reference_mechanical_analysis,
        validate_reference_mechanical_analysis,
    )
except ImportError:  # pragma: no cover
    from editing_blueprint import canonical_sha256
    from phase17_contracts import (
        build_reference_mechanical_analysis,
        validate_reference_mechanical_analysis,
    )

MODULE_VERSION = "1.2.0"
ARTIFACT_FILENAME = "reference_mechanical_analysis.json"
RECEIPT_FILENAME = "reference_video_analyzer_receipt.json"
DIAGNOSTICS_FILENAME = "reference_video_analyzer_diagnostics.log"
FRAMES_DIRNAME = "frames"
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_STDERR_BYTES = 8 * 1024 * 1024
MAX_TOOL_STDOUT_BYTES = 64 * 1024 * 1024
MAX_TOOL_STDERR_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_DURATION_SECONDS = 3600.0
DEFAULT_MAX_SHOTS = 128
DEFAULT_FRAMES_PER_SHOT = 3
DEFAULT_MAX_KEYFRAMES = DEFAULT_MAX_SHOTS * DEFAULT_FRAMES_PER_SHOT
DEFAULT_SCENE_THRESHOLD = 0.15
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SCENE_FILTER = (
    "scale=320:-2,select='gt(scene,{threshold})',"
    "metadata=print:key=lavfi.scene_score,showinfo"
)
REFINEMENT_FILTER = "fps=10,scale=320:-2,select='gt(scene,{threshold})',metadata=print:key=lavfi.scene_score,showinfo"
HISTOGRAM_FRAME_BYTES = 64 * 36 * 3

_PTS_TIME_RE = re.compile(r"pts_time:([^\s]+)")
_SCENE_SCORE_RE = re.compile(r"lavfi\.scene_score=([^\s]+)")
_VERSION_RE = re.compile(r"\bversion ([^\s]+)")


class AnalyzerError(Exception):
    """Raised when mechanical reference analysis cannot complete safely."""


@dataclass(frozen=True)
class SourceSnapshot:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    mode: int
    sha256: str


@dataclass
class DirectoryBinding:
    output: Path
    frames: Path
    output_dev: int
    output_ino: int
    output_mode: int
    frames_dev: int
    frames_ino: int
    frames_mode: int
    output_realpath: str
    frames_realpath: str
    output_fd: int = -1
    frames_fd: int = -1
    _closed: bool = False

    def close(self) -> None:
        """Close both bound directory fds exactly once (idempotent)."""
        if self._closed:
            return
        self._closed = True
        for fd in (self.output_fd, self.frames_fd):
            if fd is not None and fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.output_fd = -1
        self.frames_fd = -1

    @property
    def closed(self) -> bool:
        return self._closed


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[list[str], float | None], ProcessResult]


@dataclass(frozen=True)
class FrameResult:
    """Binary result of one single-frame ffmpeg pipe invocation."""

    returncode: int
    data: bytes = b""
    stderr: str = ""


FrameRunner = Callable[[list[str], float | None, int], FrameResult]


@dataclass(frozen=True)
class FrameFingerprint:
    """Stable identity of one frame file created by this run.

    Recorded at exclusive-create time from the in-memory bytes and the
    bound-fd fstat, so later verification never trusts the public path."""

    name: str
    dev: int
    ino: int
    size: int
    sha256: str


def default_runner(
    argv: list[str],
    timeout: float | None = None,
    *,
    max_stdout_bytes: int = MAX_TOOL_STDOUT_BYTES,
    max_stderr_bytes: int = MAX_TOOL_STDERR_BYTES,
) -> ProcessResult:
    """Run one local text tool (ffprobe/ffmpeg) through argv without a shell.

    Both pipes are drained under a real wall-clock deadline with fixed byte
    caps (an unbounded ``subprocess.run(capture_output=True)`` is never
    used), and the output is decoded as UTF-8 with replacement.  A
    ``None``, NaN or non-positive ``timeout`` is rejected."""
    returncode, stdout, stderr = _run_pipe_capped(
        argv,
        timeout=timeout,
        max_stdout_bytes=max_stdout_bytes,
        max_stderr_bytes=max_stderr_bytes,
        label="local tool",
    )
    return ProcessResult(
        returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    )


def default_frame_runner(
    argv: list[str],
    timeout: float | None,
    max_frame_bytes: int,
    max_stderr_bytes: int = MAX_STDERR_BYTES,
) -> FrameResult:
    """Run one ffmpeg single-frame pipe with a real wall-clock deadline.

    ``timeout`` must be a finite positive number (``None``/NaN/<= 0 are
    rejected; an unbounded run is never allowed).  stdout is capped at
    ``max_frame_bytes`` and stderr at ``max_stderr_bytes``; the shared
    pipe runner enforces the deadline, drains both pipes continuously,
    and kills/reaps/closes on timeout or overflow."""
    returncode, stdout, stderr = _run_pipe_capped(
        argv,
        timeout=timeout,
        max_stdout_bytes=max_frame_bytes,
        max_stderr_bytes=max_stderr_bytes,
        label="frame extraction",
    )
    return FrameResult(
        returncode, stdout, stderr.decode("utf-8", "replace")
    )


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AnalyzerError(f"{name} must be a finite number")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise AnalyzerError(f"{name} must be finite")
    return parsed


def _finite_positive(value: Any, name: str) -> float:
    parsed = _finite_float(value, name)
    if parsed <= 0:
        raise AnalyzerError(f"{name} must be positive")
    return parsed


def _run_pipe_capped(
    argv: list[str],
    *,
    timeout: float | None,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    label: str,
) -> tuple[int, bytes, bytes]:
    """Run one local tool through argv without a shell, draining both pipes
    under a real wall-clock deadline and fixed byte caps.

    The deadline is computed from process spawn time.  stdout and stderr
    are drained continuously through a selectors loop with
    nonblocking-style reads (never a blocking ``read()`` that could
    outlive the deadline) and a hard byte cap on each pipe; a stream is
    deregistered and closed once it reaches persistent EOF.  Error
    priority is deterministic: deadline expiry is checked before draining,
    and stdout overflow before stderr overflow within one batch.  On
    timeout or overflow the child is killed, reaped and every pipe is
    closed, so no thread or child process survives the failure.
    ``timeout`` must be a finite positive number (an infinite run is never
    allowed)."""
    parsed_timeout = _finite_positive(timeout, "timeout")
    if (
        not isinstance(max_stdout_bytes, int)
        or isinstance(max_stdout_bytes, bool)
        or max_stdout_bytes < 1
    ):
        raise AnalyzerError("max_stdout_bytes must be a positive integer")
    if (
        not isinstance(max_stderr_bytes, int)
        or isinstance(max_stderr_bytes, bool)
        or max_stderr_bytes < 1
    ):
        raise AnalyzerError("max_stderr_bytes must be a positive integer")
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + parsed_timeout
    stdout_data = bytearray()
    stderr_data = bytearray()
    stdout_eof = stderr_eof = False
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
    sel.register(proc.stderr, selectors.EVENT_READ, "stderr")

    def kill_and_reap() -> None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait()
        except OSError:
            pass

    try:
        while not (stdout_eof and stderr_eof):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                kill_and_reap()
                raise AnalyzerError(f"{label} timed out: {argv[0]}")
            events = sel.select(timeout=remaining)
            if not events:
                if time.monotonic() >= deadline:
                    kill_and_reap()
                    raise AnalyzerError(f"{label} timed out: {argv[0]}")
                continue
            stdout_events = [key for key, _mask in events if key.data == "stdout"]
            stderr_events = [key for key, _mask in events if key.data == "stderr"]
            for key in stdout_events + stderr_events:
                stream = key.fileobj
                tag = key.data
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    try:
                        sel.unregister(stream)
                    except (KeyError, ValueError):
                        pass
                    stream.close()
                    if tag == "stdout":
                        stdout_eof = True
                    else:
                        stderr_eof = True
                    continue
                if tag == "stdout":
                    stdout_data.extend(chunk)
                    if len(stdout_data) > max_stdout_bytes:
                        kill_and_reap()
                        raise AnalyzerError(
                            f"{label} output exceeded the {max_stdout_bytes}-byte cap"
                        )
                else:
                    stderr_data.extend(chunk)
                    if len(stderr_data) > max_stderr_bytes:
                        kill_and_reap()
                        raise AnalyzerError(
                            f"{label} stderr exceeded the {max_stderr_bytes}-byte cap"
                        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            kill_and_reap()
            raise AnalyzerError(f"{label} timed out: {argv[0]}")
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            kill_and_reap()
            raise AnalyzerError(f"{label} timed out: {argv[0]}")
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    sel.unregister(stream)
                except (KeyError, ValueError):
                    pass
                try:
                    stream.close()
                except OSError:
                    pass
        sel.close()
    return returncode, bytes(stdout_data), bytes(stderr_data)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_FILESYSTEM_ROOT = Path(os.path.sep)


def _assert_no_symlink_components(path: Path, what: str) -> None:
    """Reject paths whose leaf or any parent component is a symlink.

    Direct children of the filesystem root (for example macOS ``/var`` ->
    ``/private/var``) are system-managed shims that users cannot create, so
    they are allowed; every other symlink component is treated as a
    write-redirection attack and fails closed.
    """
    current = Path(os.path.normpath(str(path)))
    while True:
        if current.is_symlink() and current.parent != _FILESYSTEM_ROOT:
            raise AnalyzerError(f"{what} must not contain symlink components: {path}")
        parent = current.parent
        if parent == current:
            break
        current = parent


def _bind_directories(output: Path, frames_dir: Path) -> DirectoryBinding:
    """Bind output and frames directories by holding O_DIRECTORY|O_NOFOLLOW
    fds plus their initial (dev/ino/mode/realpath) identity.

    The fds pin the directory inodes, so every later write can use
    ``openat`` with a fixed basename and can never be redirected by a
    swapped public path."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    out_fd = frames_fd = -1
    try:
        out_fd = os.open(str(output), flags)
        frames_fd = os.open(str(frames_dir), flags)
        out_stat = os.fstat(out_fd)
        frames_stat = os.fstat(frames_fd)
    except OSError as exc:
        for fd in (out_fd, frames_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        raise AnalyzerError(f"output directories cannot be bound: {output}: {exc}") from exc
    if not stat.S_ISDIR(out_stat.st_mode) or not stat.S_ISDIR(frames_stat.st_mode):
        for fd in (out_fd, frames_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        raise AnalyzerError("output directories must be plain directories")
    output_realpath = os.path.realpath(str(output))
    frames_realpath = os.path.realpath(str(frames_dir))
    if os.path.commonpath([output_realpath, frames_realpath]) != output_realpath:
        for fd in (out_fd, frames_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        raise AnalyzerError("frames directory must be inside the output directory")
    return DirectoryBinding(
        output=output,
        frames=frames_dir,
        output_dev=out_stat.st_dev,
        output_ino=out_stat.st_ino,
        output_mode=out_stat.st_mode,
        frames_dev=frames_stat.st_dev,
        frames_ino=frames_stat.st_ino,
        frames_mode=frames_stat.st_mode,
        output_realpath=output_realpath,
        frames_realpath=frames_realpath,
        output_fd=out_fd,
        frames_fd=frames_fd,
    )


def _verify_directory_binding(binding: DirectoryBinding) -> None:
    """Fail closed unless the public output/frames paths still resolve to
    the exact bound plain directories, no new symlink component appeared,
    frames still resolves strictly inside the original output location and
    the bound fds still refer to those directories."""
    if binding.closed:
        raise AnalyzerError("directory binding is closed")
    _assert_no_symlink_components(binding.output, "output directory")
    try:
        out_stat = os.lstat(str(binding.output))
        frames_stat = os.lstat(str(binding.frames))
        out_fd_stat = os.fstat(binding.output_fd)
        frames_fd_stat = os.fstat(binding.frames_fd)
    except OSError as exc:
        raise AnalyzerError(
            f"output directories disappeared during analysis: {binding.output}: {exc}"
        ) from exc
    # NOTE: directory nlink is deliberately not part of the identity check:
    # on macOS APFS nlink counts directory entries, so adding frame files
    # legitimately changes it.  dev/ino uniquely identify the directory
    # object and realpath guards against symlink swap; nlink==1 remains
    # enforced for the completion files themselves.
    if (out_stat.st_dev, out_stat.st_ino, out_stat.st_mode) != (
        binding.output_dev,
        binding.output_ino,
        binding.output_mode,
    ):
        raise AnalyzerError("output directory was replaced during analysis")
    if (frames_stat.st_dev, frames_stat.st_ino, frames_stat.st_mode) != (
        binding.frames_dev,
        binding.frames_ino,
        binding.frames_mode,
    ):
        raise AnalyzerError("frames directory was replaced during analysis")
    if os.path.realpath(str(binding.output)) != binding.output_realpath:
        raise AnalyzerError("output directory realpath changed during analysis")
    if os.path.realpath(str(binding.frames)) != binding.frames_realpath:
        raise AnalyzerError("frames directory realpath changed during analysis")
    if (out_fd_stat.st_dev, out_fd_stat.st_ino) != (binding.output_dev, binding.output_ino):
        raise AnalyzerError("output directory fd no longer matches the binding")
    if (frames_fd_stat.st_dev, frames_fd_stat.st_ino) != (
        binding.frames_dev,
        binding.frames_ino,
    ):
        raise AnalyzerError("frames directory fd no longer matches the binding")


def _run(argv: list[str], runner: Runner, timeout: float | None) -> ProcessResult:
    try:
        return runner(list(argv), timeout=timeout)
    except AnalyzerError:
        raise
    except FileNotFoundError as exc:
        raise AnalyzerError(f"local tool not found: {argv[0]}") from exc
    except OSError as exc:
        raise AnalyzerError(f"local tool invocation failed: {argv[0]}: {exc}") from exc
    except Exception as exc:  # fail-closed for injected runners as well
        raise AnalyzerError(f"local tool invocation failed: {argv[0]}: {exc}") from exc


def _parse_tool_version(stdout: str, tool: str) -> str:
    first = next((line.strip() for line in (stdout or "").splitlines() if line.strip()), "")
    if not first:
        raise AnalyzerError(f"{tool} version probe returned no output")
    match = _VERSION_RE.search(first)
    if match:
        return match.group(1)
    return first[:128]


def validate_source_input(source: str | Path) -> Path:
    """Validate that source is an absolute path to a regular non-symlink file.

    Only the source leaf is checked; parent components may be symlinks so
    that external media libraries remain usable."""
    path = Path(source)
    if not os.path.isabs(str(path)):
        raise AnalyzerError("source must be an absolute path")
    if path.is_symlink():
        raise AnalyzerError("source must not be a symlink")
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise AnalyzerError(f"source file does not exist: {path}") from exc
    except OSError as exc:
        raise AnalyzerError(f"source file cannot be inspected: {path}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise AnalyzerError("source must be a regular file")
    return path


def prepare_output_dir(output_dir: str | Path) -> tuple[Path, Path]:
    """Prepare a safe output directory plus a brand-new frames directory.

    Refuses relative paths, symlinks, non-directories, and any existing
    non-empty directory.  Returns ``(output_dir, frames_dir)``.
    """
    path = Path(output_dir)
    if not os.path.isabs(str(path)):
        raise AnalyzerError("output directory must be an absolute path")
    _assert_no_symlink_components(path, "output directory")
    if path.exists():
        if not path.is_dir():
            raise AnalyzerError(f"output path exists and is not a directory: {path}")
        if any(path.iterdir()):
            raise AnalyzerError(
                f"output directory is not empty; refusing to overwrite existing results: {path}"
            )
    else:
        try:
            path.mkdir(exist_ok=False)
        except FileNotFoundError as exc:
            raise AnalyzerError(f"output directory parent does not exist: {path}") from exc
        except FileExistsError as exc:
            raise AnalyzerError(f"output directory appeared concurrently: {path}") from exc
        except OSError as exc:
            raise AnalyzerError(f"output directory cannot be created: {path}: {exc}") from exc
    frames_dir = path / FRAMES_DIRNAME
    try:
        frames_dir.mkdir(exist_ok=False)
    except FileExistsError as exc:
        raise AnalyzerError(f"frames directory already exists: {frames_dir}") from exc
    except OSError as exc:
        raise AnalyzerError(f"frames directory cannot be created: {frames_dir}: {exc}") from exc
    return path, frames_dir


@dataclass(frozen=True)
class ProbeResult:
    version: str
    duration_seconds: float
    receipt: dict[str, Any]
    summary: dict[str, Any]


def _probe_duration(raw: dict[str, Any]) -> float:
    candidates: list[Any] = []
    fmt = raw.get("format")
    if isinstance(fmt, dict):
        candidates.append(fmt.get("duration"))
    for stream in raw.get("streams") or []:
        if isinstance(stream, dict) and stream.get("codec_type") == "video":
            candidates.append(stream.get("duration"))
    for value in candidates:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(parsed) and parsed > 0:
            return parsed
    raise AnalyzerError("ffprobe did not report a finite positive duration")


def _require_video_stream(raw: dict[str, Any]) -> None:
    for stream in raw.get("streams") or []:
        if isinstance(stream, dict) and stream.get("codec_type") == "video":
            return
    raise AnalyzerError("ffprobe found no video stream; refusing to analyze")


def probe_media(
    source: Path,
    *,
    ffprobe_bin: str = "ffprobe",
    runner: Runner | None = None,
    timeout: float | None = None,
) -> ProbeResult:
    """Probe the source with local ffprobe for version and duration."""
    runner = runner or default_runner
    version_result = _run([ffprobe_bin, "-version"], runner, timeout)
    if version_result.returncode != 0:
        raise AnalyzerError(
            f"ffprobe version probe failed (exit {version_result.returncode}): "
            f"{version_result.stderr.strip()[:300]}"
        )
    version = _parse_tool_version(version_result.stdout, "ffprobe")
    argv = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(source),
    ]
    probe = _run(argv, runner, timeout)
    if probe.returncode != 0:
        raise AnalyzerError(
            f"ffprobe media probe failed (exit {probe.returncode}): "
            f"{probe.stderr.strip()[:300]}"
        )
    try:
        raw = json.loads(probe.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise AnalyzerError(f"ffprobe returned invalid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise AnalyzerError("ffprobe JSON output must be an object")
    _require_video_stream(raw)
    duration = _probe_duration(raw)
    receipt = {
        "tool": "local-ffprobe",
        "version": version,
        "stdout_sha256": hashlib.sha256((probe.stdout or "").encode("utf-8")).hexdigest(),
    }
    summary = {"duration_seconds": duration}
    return ProbeResult(version=version, duration_seconds=duration, receipt=receipt, summary=summary)


def _parse_float_token(token: str, name: str) -> float:
    try:
        value = float(token)
    except ValueError as exc:
        raise AnalyzerError(f"malformed {name}: {token!r}") from exc
    if not math.isfinite(value):
        raise AnalyzerError(f"non-finite {name}: {token!r}")
    return value


def parse_scene_events(stderr: str) -> list[tuple[float, float]]:
    """Parse ffmpeg scene-selection stderr into ``(pts_time, scene_score)`` pairs.

    Real ffmpeg prints three lines per selected frame: a ``pts_time`` line
    from metadata=print, the ``lavfi.scene_score`` line, and a second
    ``pts_time`` echo from showinfo; the duplicate echo for the same frame is
    ignored.  NaN, infinities, negative values, out-of-range scores and
    incomplete events are rejected (fail-closed).
    """
    pairs: list[tuple[float, float]] = []
    pending_time: float | None = None
    pending_score: float | None = None
    last_paired: float | None = None
    for line in (stderr or "").splitlines():
        time_match = _PTS_TIME_RE.search(line)
        if time_match:
            token = time_match.group(1)
            if token == "N/A":
                raise AnalyzerError("scene frame without pts_time")
            parsed = _parse_float_token(token, "scene pts_time")
            if parsed < 0:
                raise AnalyzerError("negative scene boundary")
            if pending_score is not None:
                pairs.append((parsed, pending_score))
                pending_score = None
                last_paired = parsed
            elif parsed == last_paired:
                continue
            elif pending_time is not None:
                raise AnalyzerError("duplicate scene pts_time without scene score")
            else:
                pending_time = parsed
        score_match = _SCENE_SCORE_RE.search(line)
        if score_match:
            parsed = _parse_float_token(score_match.group(1), "scene score")
            if not -1e-9 <= parsed <= 1.0 + 1e-9:
                raise AnalyzerError(f"scene score out of range: {parsed}")
            if pending_time is not None:
                pairs.append((pending_time, parsed))
                pending_time = None
                last_paired = pairs[-1][0]
            else:
                pending_score = parsed
    if pending_time is not None or pending_score is not None:
        raise AnalyzerError("incomplete scene event (missing counterpart)")
    return pairs


def detect_scene_cuts(
    source: Path,
    duration_seconds: float,
    *,
    ffmpeg_bin: str = "ffmpeg",
    runner: Runner | None = None,
    threshold: float = 0.3,
    timeout: float | None = None,
    frame_runner: FrameRunner | None = None,
    refinement_evidence: dict[str, Any] | None = None,
) -> list[float]:
    """Detect scene-change shot boundaries with local ffmpeg.

    Returns a strictly increasing list of cut times inside ``(0, duration)``
    rounded to milliseconds. Native-rate hard cuts retain their exact timing.
    A 10 Hz second pass recalls weaker/gradual changes; four small RGB samples
    corroborate them against neighboring motion. Those boundaries are estimates,
    not semantic understanding or an exact dissolve-duration measurement.
    """
    runner = runner or default_runner
    duration = _finite_float(duration_seconds, "media duration")
    if duration <= 0:
        raise AnalyzerError("media duration must be positive")
    threshold = round(_finite_float(threshold, "scene threshold"), 6)
    if not 0.0 < threshold <= 1.0:
        raise AnalyzerError("scene threshold must be in (0, 1]")
    if timeout is None:
        timeout = min(1800.0, max(120.0, duration * 2.0 + 120.0))
    timeout = _finite_positive(timeout, "scene detection timeout")
    deadline = time.monotonic() + timeout
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise AnalyzerError("scene detection deadline exceeded")
        return value
    argv = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-i",
        str(source),
        "-an",
        "-vf",
        SCENE_FILTER.format(threshold=threshold),
        "-f",
        "null",
        "-",
    ]
    result = _run(argv, runner, remaining())
    if result.returncode != 0:
        raise AnalyzerError(
            f"ffmpeg scene detection failed (exit {result.returncode}): "
            f"{result.stderr.strip()[-500:]}"
        )
    cuts: list[float] = []
    for timestamp, _score in parse_scene_events(result.stderr):
        rounded = round(timestamp, 3)
        if rounded <= 0:
            raise AnalyzerError("scene boundary must be positive")
        if rounded >= duration:
            raise AnalyzerError("scene boundary outside media duration")
        if cuts and rounded <= cuts[-1]:
            raise AnalyzerError("scene boundaries must be strictly increasing")
        cuts.append(rounded)
    weak_threshold = round(threshold / 5, 6)
    weak_argv = list(argv)
    weak_argv[weak_argv.index("-vf") + 1] = REFINEMENT_FILTER.format(threshold=weak_threshold)
    weak_result = _run(weak_argv, runner, remaining())
    if weak_result.returncode != 0:
        raise AnalyzerError(f"ffmpeg transition refinement failed: {weak_result.stderr.strip()[-500:]}")
    groups: list[list[tuple[float, float]]] = []
    previous = -1.0
    for timestamp, score in parse_scene_events(weak_result.stderr):
        if not 0 < timestamp < duration or timestamp <= previous:
            raise AnalyzerError("refinement boundaries must be increasing and inside media duration")
        previous = timestamp
        if (groups and timestamp - groups[-1][-1][0] <= 0.3 + 1e-9
                and timestamp - groups[-1][0][0] <= 0.45 + 1e-9):
            groups[-1].append((timestamp, score))
        else:
            groups.append([(timestamp, score)])
    if len(groups) > DEFAULT_MAX_SHOTS * 4:
        raise AnalyzerError("too many transition candidates; shorten the reference")
    evidence = []
    frame_runner = frame_runner or default_frame_runner
    native_cuts = tuple(cuts)
    candidates = [max(group, key=lambda pair: pair[1]) for group in groups]
    for timestamp, score in candidates:
        if any(abs(timestamp - cut) <= 0.35 for cut in native_cuts):
            continue  # Keep the native-rate hard-cut timestamp, never its 10 Hz echo.
        neighbors = [abs(timestamp - other) for other, _ in candidates if other != timestamp]
        neighbors.extend(abs(timestamp - other) for other in native_cuts if other != timestamp)
        outer = min(0.7, min(neighbors) * 0.35) if neighbors else 0.7
        inner = outer * (4 / 7)
        times = [max(0.0, min(duration - 0.001, timestamp + delta))
                 for delta in (-outer, -inner, inner, outer)]
        histograms = [_transition_histogram(source, t, ffmpeg_bin, frame_runner, remaining()) for t in times]
        across = _histogram_distance(histograms[1], histograms[2])
        motion = max(_histogram_distance(histograms[0], histograms[1]),
                     _histogram_distance(histograms[2], histograms[3]))
        accepted = across >= 0.15 and across >= 3 * motion + 0.02
        evidence.append({"candidate_seconds": round(timestamp, 3), "scene_score": score,
                         "sample_seconds": times, "across_distance": across,
                         "neighbor_motion_distance": motion, "accepted": accepted,
                         "timing": "estimated_10hz_boundary"})
        if accepted:
            cuts.append(round(timestamp, 3))
    if refinement_evidence is not None:
        refinement_evidence.update({"method": "native_hard_cuts_plus_pixel_corroborated_10hz",
                                    "candidate_threshold": weak_threshold,
                                    "maximum_group_span_seconds": 0.45,
                                    "candidates": evidence,
                                    "limitation": "Mechanical recall; gradual timing is estimated, not visually verified."})
    return sorted(cuts)


def _transition_histogram(source: Path, timestamp: float, ffmpeg_bin: str,
                          runner: FrameRunner, timeout: float | None) -> list[float]:
    argv = [ffmpeg_bin, "-v", "error", "-ss", _format_time(timestamp), "-i", str(source),
            "-an", "-frames:v", "1", "-vf", "scale=64:36", "-pix_fmt", "rgb24",
            "-f", "rawvideo", "-"]
    result = runner(argv, timeout=timeout, max_frame_bytes=HISTOGRAM_FRAME_BYTES)
    if result.returncode != 0 or len(result.data) != HISTOGRAM_FRAME_BYTES:
        raise AnalyzerError("transition pixel sample could not be decoded")
    counts = [0] * 512
    for offset in range(0, len(result.data), 3):
        r, g, b = result.data[offset:offset + 3]
        counts[(r // 32) * 64 + (g // 32) * 8 + b // 32] += 1
    return [value / (64 * 36) for value in counts]


def _histogram_distance(left: list[float], right: list[float]) -> float:
    return sum(abs(a - b) for a, b in zip(left, right)) / 2


def build_shots(cut_times: list[float], duration_seconds: float) -> list[dict[str, Any]]:
    """Build shot skeletons from validated cut times.

    Each shot is ``{"id", "in_seconds", "out_seconds", "frames"}`` with
    ``frames`` empty until representative frames are extracted.  Duplicate,
    non-monotonic, non-positive or out-of-range boundaries are rejected.
    """
    duration = _finite_float(duration_seconds, "media duration")
    if duration <= 0:
        raise AnalyzerError("media duration must be positive")
    if not isinstance(cut_times, (list, tuple)):
        raise AnalyzerError("cut_times must be a list of scene boundaries")
    bounds = [0.0]
    for value in cut_times:
        boundary = round(_finite_float(value, "scene boundary"), 3)
        if boundary <= 0:
            raise AnalyzerError("scene boundary must be positive")
        if boundary >= duration:
            raise AnalyzerError("scene boundary outside media duration")
        if boundary <= bounds[-1]:
            raise AnalyzerError("scene boundaries must be strictly increasing")
        bounds.append(boundary)
    if duration <= bounds[-1]:
        raise AnalyzerError("media duration must exceed the last scene boundary")
    bounds.append(duration)
    return [
        {
            "id": f"shot-{index}",
            "in_seconds": bounds[index - 1],
            "out_seconds": bounds[index],
            "frames": [],
        }
        for index in range(1, len(bounds))
    ]


def representative_times(in_seconds: float, out_seconds: float) -> list[float]:
    """Deterministic candidate frame times inside a shot, best first."""
    shot_in = _finite_float(in_seconds, "shot in")
    shot_out = _finite_float(out_seconds, "shot out")
    if not 0 <= shot_in < shot_out:
        raise AnalyzerError("invalid shot range")
    candidates: list[float] = []
    for value in (
        round((shot_in + shot_out) / 2.0, 3),
        round(shot_in + (shot_out - shot_in) * 0.25, 3),
        round(shot_in, 3),
    ):
        if shot_in <= value < shot_out and value not in candidates:
            candidates.append(value)
    if not candidates:
        raise AnalyzerError("no representative time inside shot")
    return candidates


def temporal_sample_times(
    in_seconds: float,
    out_seconds: float,
    frames_per_shot: int = DEFAULT_FRAMES_PER_SHOT,
) -> list[float]:
    """Return ordered, evenly spaced timestamps strictly inside one shot."""
    shot_in = _finite_float(in_seconds, "shot in")
    shot_out = _finite_float(out_seconds, "shot out")
    if not 0 <= shot_in < shot_out:
        raise AnalyzerError("invalid shot range")
    if (
        not isinstance(frames_per_shot, int)
        or isinstance(frames_per_shot, bool)
        or frames_per_shot < 1
    ):
        raise AnalyzerError("frames_per_shot must be a positive integer")
    duration = shot_out - shot_in
    return [
        round(shot_in + duration * index / (frames_per_shot + 1), 3)
        for index in range(1, frames_per_shot + 1)
    ]


def _format_time(value: float) -> str:
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _write_frame_bytes(frames_fd: int, name: str, data: bytes) -> tuple[int, int]:
    """Create one frame via ``openat`` on the bound frames-directory fd.

    ``O_CREAT|O_EXCL|O_NOFOLLOW`` refuses pre-existing entries (regular,
    symlink or hard link) and never follows a swapped directory.  The fd is
    fsynced and checked (regular, single hard link, exact byte count).
    Returns the (dev, ino) of the created file so the caller can verify the
    directory entry still names this inode afterwards.  On failure after
    the exclusive create, the partially written file is removed again
    through the bound fd, but only while the entry still names the inode
    this call created."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    ok = False
    try:
        fd = os.open(name, flags, 0o644, dir_fd=frames_fd)
    except FileExistsError as exc:
        raise AnalyzerError(f"refusing to overwrite existing frame path: {name}") from exc
    except OSError as exc:
        raise AnalyzerError(f"frame file cannot be created: {name}: {exc}") from exc
    try:
        view = memoryview(data)
        total = 0
        while total < len(view):
            written = os.write(fd, view[total:])
            if written <= 0:
                raise OSError(f"short write to {name}")
            total += written
        os.fsync(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AnalyzerError(f"extracted frame is not a regular file: {name}")
        if info.st_nlink != 1:
            raise AnalyzerError(f"extracted frame must have a single hard link: {name}")
        if info.st_size != len(data):
            raise AnalyzerError(f"extracted frame is truncated: {name}")
        ok = True
        return (info.st_dev, info.st_ino)
    except OSError as exc:
        raise AnalyzerError(f"frame file cannot be written: {name}: {exc}") from exc
    finally:
        created = None
        if fd >= 0:
            try:
                created = os.fstat(fd)
            except OSError:
                created = None
            os.close(fd)
        if not ok and created is not None:
            try:
                entry = os.lstat(name, dir_fd=frames_fd)
                if stat.S_ISREG(entry.st_mode) and (
                    entry.st_dev,
                    entry.st_ino,
                ) == (created.st_dev, created.st_ino):
                    os.unlink(name, dir_fd=frames_fd)
            except OSError:
                pass


def _verify_frame_entry(frames_fd: int, name: str, dev: int, ino: int, size: int) -> None:
    """Re-verify the frame directory entry through the bound fd.

    Catches an entry swap performed after the exclusive create: the entry
    must still be a regular non-symlink file with a single hard link,
    the exact written size and the exact inode we created."""
    try:
        info = os.lstat(name, dir_fd=frames_fd)
    except FileNotFoundError:
        raise AnalyzerError(f"extracted frame disappeared: {name}")
    except OSError as exc:
        raise AnalyzerError(f"extracted frame cannot be inspected: {name}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise AnalyzerError(f"extracted frame must not be a symlink: {name}")
    if not stat.S_ISREG(info.st_mode):
        raise AnalyzerError(f"extracted frame must be a regular file: {name}")
    if (info.st_dev, info.st_ino) != (dev, ino):
        raise AnalyzerError(f"extracted frame entry was replaced: {name}")
    if info.st_nlink != 1:
        raise AnalyzerError(f"extracted frame must have a single hard link: {name}")
    if info.st_size != size:
        raise AnalyzerError(f"extracted frame is empty or truncated: {name}")


def _verify_frame_on_bound_fd(frames_fd: int, fingerprint: FrameFingerprint) -> None:
    """Stably re-verify a frame this run created, through the bound fd.

    Opens the basename with ``openat O_NOFOLLOW`` relative to the bound
    frames fd (never the public path), then fstat-before/hash/fstat-after
    on the same fd, and requires the (dev/ino/size/sha256) to match the
    fingerprint recorded at exclusive-create time."""
    try:
        fd = os.open(
            fingerprint.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=frames_fd,
        )
    except OSError as exc:
        raise AnalyzerError(
            f"extracted frame is not a regular file or cannot be opened: "
            f"{fingerprint.name}: {exc}"
        ) from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise AnalyzerError(f"extracted frame is not a regular file: {fingerprint.name}")
        if before.st_nlink != 1:
            raise AnalyzerError(
                f"extracted frame must have a single hard link: {fingerprint.name}"
            )
        if (before.st_dev, before.st_ino, before.st_size) != (
            fingerprint.dev,
            fingerprint.ino,
            fingerprint.size,
        ):
            raise AnalyzerError(f"extracted frame entry was replaced: {fingerprint.name}")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(fd)
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_mode,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_mode,
        ):
            raise AnalyzerError(f"frame changed while it was being hashed: {fingerprint.name}")
        if digest.hexdigest() != fingerprint.sha256:
            raise AnalyzerError(f"extracted frame content changed: {fingerprint.name}")
    finally:
        os.close(fd)


def _verify_artifact_frames_on_bound_fd(
    artifact: dict[str, Any],
    fingerprints: dict[str, FrameFingerprint],
    binding: DirectoryBinding,
) -> None:
    """Re-verify every artifact frame via its bound-fd fingerprint and
    require the artifact's recorded SHA to match the bound-fd snapshot.

    This catches a transient public-path swap around the builder/validator
    re-opens: if either read a foreign file through the public path, the
    artifact SHA diverges from the bound-fd fingerprint."""
    for shot in artifact["detected_shots"]:
        for frame in shot["frames"]:
            name = Path(str(frame["absolute_path"])).name
            fingerprint = fingerprints.get(name)
            if fingerprint is None:
                raise AnalyzerError(f"frame {name} was not created by this run")
            _verify_frame_on_bound_fd(binding.frames_fd, fingerprint)
            if frame.get("bytes_sha256") != fingerprint.sha256:
                raise AnalyzerError(f"artifact frame SHA mismatch for {name}")


def extract_frame(
    source: Path,
    time_seconds: float,
    out_name: str,
    *,
    frames_fd: int,
    ffmpeg_bin: str = "ffmpeg",
    frame_runner: FrameRunner | None = None,
    timeout: float | None = None,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> FrameFingerprint | None:
    """Extract one frame at ``time_seconds`` as an in-memory PNG.

    ffmpeg writes a single PNG frame to ``image2pipe`` stdout; ``-n`` does
    not apply to pipes and is never used, nor is ``-y``.  The bytes are
    capped and validated in this process, then created with an exclusive
    ``openat`` on the bound frames-directory fd, so no overwrite and no
    out-of-bounds path write is possible even if the public ``frames`` path
    is swapped.  Returns True only when the frame entry exists, is a
    regular non-symlink file with a single hard link and the exact byte
    count; a non-zero exit or empty output returns None so the caller may
    retry another representative time.  On success the caller receives the
    stable :class:`FrameFingerprint` recorded from the in-memory bytes and
    the bound-fd fstat.
    """
    timestamp = _finite_float(time_seconds, "frame time")
    if timestamp < 0:
        raise AnalyzerError("frame time must not be negative")
    if (
        not isinstance(max_frame_bytes, int)
        or isinstance(max_frame_bytes, bool)
        or max_frame_bytes < 1
    ):
        raise AnalyzerError("max_frame_bytes must be a positive integer")
    if (
        not isinstance(out_name, str)
        or out_name in ("", ".", "..")
        or "/" in out_name
        or "\\" in out_name
    ):
        raise AnalyzerError(f"invalid frame filename: {out_name!r}")
    try:
        os.lstat(out_name, dir_fd=frames_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise AnalyzerError(f"frame path cannot be inspected: {out_name}: {exc}") from exc
    else:
        raise AnalyzerError(f"refusing to extract over existing path: {out_name}")
    runner = frame_runner or default_frame_runner
    argv = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        _format_time(timestamp),
        "-i",
        str(source),
        "-an",
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "-",
    ]
    try:
        result = runner(list(argv), timeout=timeout, max_frame_bytes=max_frame_bytes)
    except AnalyzerError:
        raise
    except FileNotFoundError as exc:
        raise AnalyzerError(f"local tool not found: {argv[0]}") from exc
    except OSError as exc:
        raise AnalyzerError(f"local tool invocation failed: {argv[0]}: {exc}") from exc
    except Exception as exc:  # fail-closed for injected runners as well
        raise AnalyzerError(f"local tool invocation failed: {argv[0]}: {exc}") from exc
    if result.returncode != 0:
        return None
    if not isinstance(result.data, (bytes, bytearray)):
        raise AnalyzerError(f"frame runner returned non-bytes data: {out_name}")
    data = bytes(result.data)
    if len(data) > max_frame_bytes:
        raise AnalyzerError(f"frame output exceeded the {max_frame_bytes}-byte cap")
    if not data:
        return None
    if not data.startswith(_PNG_MAGIC):
        raise AnalyzerError(f"extracted frame is not a PNG image: {out_name}")
    dev, ino = _write_frame_bytes(frames_fd, out_name, data)
    _verify_frame_entry(frames_fd, out_name, dev, ino, len(data))
    return FrameFingerprint(
        name=out_name,
        dev=dev,
        ino=ino,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _source_snapshot(source: Path) -> SourceSnapshot:
    """Stable source identity + SHA-256 via one O_NOFOLLOW fd.

    fstat before and after hashing on the same fd guarantees the hash, size,
    mtime and identity all describe the same file and the file did not
    change while it was being read."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(source), flags)
    except OSError as exc:
        raise AnalyzerError(f"source cannot be opened safely: {source}: {exc}") from exc
    try:
        before = os.fstat(fd)
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_mode) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_mode,
        ):
            raise AnalyzerError("source changed while it was being hashed")
        return SourceSnapshot(
            dev=before.st_dev,
            ino=before.st_ino,
            size=before.st_size,
            mtime_ns=before.st_mtime_ns,
            mode=before.st_mode,
            sha256=digest.hexdigest(),
        )
    finally:
        os.close(fd)


def _verify_source_snapshot(snapshot: SourceSnapshot, source: Path) -> None:
    current = _source_snapshot(source)
    if current != snapshot:
        raise AnalyzerError(
            "source video changed during analysis (sha256/size/mtime mismatch)"
        )


def _write_exclusive(
    path: Path, value: dict[str, Any], *, binding: DirectoryBinding | None = None
) -> tuple[int, int, int]:
    """Write a completion file with an exclusive O_NOFOLLOW ``openat`` on
    the bound output-directory fd, fsync and a single-hard-link check.

    Only the two fixed completion basenames are ever accepted, and the
    write never goes through the public path (no check/use window).
    Returns the created (dev, ino, size) so the caller can verify and clean
    up by inode identity.  On failure after the exclusive create, the
    partial file is removed again through the bound fd while the entry
    still names the inode this call created."""
    if binding is None:
        raise AnalyzerError("completion writes require a directory binding")
    _verify_directory_binding(binding)
    name = Path(path).name
    if name not in (ARTIFACT_FILENAME, RECEIPT_FILENAME):
        raise AnalyzerError(f"refusing to write outside the fixed completion names: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    ok = False
    try:
        fd = os.open(name, flags, 0o644, dir_fd=binding.output_fd)
    except FileExistsError as exc:
        raise AnalyzerError(f"refusing to overwrite existing file: {path}") from exc
    except OSError as exc:
        raise AnalyzerError(f"cannot write output file: {path}: {exc}") from exc
    try:
        payload = json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2).encode(
            "utf-8"
        ) + b"\n"
        view = memoryview(payload)
        total = 0
        while total < len(view):
            written = os.write(fd, view[total:])
            if written <= 0:
                raise OSError(f"short write to {path}")
            total += written
        os.fsync(fd)
        info = os.fstat(fd)
        if info.st_nlink != 1:
            raise AnalyzerError(f"completion file gained extra hard links: {path}")
        ok = True
        return (info.st_dev, info.st_ino, info.st_size)
    except OSError as exc:
        raise AnalyzerError(f"cannot write output file: {path}: {exc}") from exc
    finally:
        created = None
        if fd >= 0:
            try:
                created = os.fstat(fd)
            except OSError:
                created = None
            os.close(fd)
        if not ok and created is not None:
            try:
                entry = os.lstat(name, dir_fd=binding.output_fd)
                if stat.S_ISREG(entry.st_mode) and (
                    entry.st_dev,
                    entry.st_ino,
                ) == (created.st_dev, created.st_ino):
                    os.unlink(name, dir_fd=binding.output_fd)
            except OSError:
                pass


def _verify_completion_file(
    path: Path,
    kind: str,
    *,
    binding: DirectoryBinding | None = None,
    expected: tuple[int, int, int] | None = None,
) -> None:
    """Re-open a written completion file through the bound output fd and
    verify regular, nlink 1, exact (dev/ino/size) identity against the
    write-time result, parseable JSON and self-hash consistency (artifact
    also re-validated).  The opened fd's fstat is the single authority --
    no separate lstat-then-open window -- and the JSON is parsed from bytes
    read on that same fd."""
    if binding is None:
        raise AnalyzerError("completion verification requires a directory binding")
    if not isinstance(expected, tuple) or len(expected) != 3:
        raise AnalyzerError("completion verification requires the write-time identity")
    _verify_directory_binding(binding)
    name = Path(path).name
    if name not in (ARTIFACT_FILENAME, RECEIPT_FILENAME):
        raise AnalyzerError(f"refusing to verify outside the fixed completion names: {path}")
    try:
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=binding.output_fd)
    except OSError as exc:
        raise AnalyzerError(
            f"completion {kind} is not a regular file or cannot be opened: {path}: {exc}"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AnalyzerError(f"completion {kind} is not a regular file: {path}")
        if info.st_nlink != 1:
            raise AnalyzerError(f"completion {kind} must have a single hard link: {path}")
        if (info.st_dev, info.st_ino, info.st_size) != expected:
            raise AnalyzerError(f"completion {kind} was replaced during verification: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > expected[2] + 4096:
                raise AnalyzerError(f"completion {kind} grew during verification: {path}")
    finally:
        os.close(fd)
    try:
        parsed = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalyzerError(f"completion {kind} is not parseable JSON: {path}") from exc
    if not isinstance(parsed, dict):
        raise AnalyzerError(f"completion {kind} must be a JSON object: {path}")
    if kind == "receipt":
        receipt_hash = canonical_sha256(
            {key: value for key, value in parsed.items() if key != "receipt_sha256"}
        )
        if parsed.get("receipt_sha256") != receipt_hash:
            raise AnalyzerError(f"completion receipt self-hash mismatch: {path}")
    else:
        artifact_hash = canonical_sha256(
            {
                key: value
                for key, value in parsed.items()
                if key != "reference_mechanical_analysis_sha256"
            }
        )
        if parsed.get("reference_mechanical_analysis_sha256") != artifact_hash:
            raise AnalyzerError(f"completion artifact self-hash mismatch: {path}")
        try:
            validate_reference_mechanical_analysis(parsed, verify_files=True)
        except Exception as exc:
            raise AnalyzerError(f"completion artifact failed final validation: {exc}") from exc


def _write_diagnostics(
    binding: DirectoryBinding, step: str, exc: BaseException, *, source: Path
) -> None:
    """Best-effort exclusive diagnostics write through the bound output fd.

    Uses O_CREAT|O_EXCL|O_NOFOLLOW ``openat`` on the fixed basename so an
    existing file (regular, symlink or hard link) is never overwritten,
    followed or unlinked and nothing can be written outside the bound
    output directory; any failure simply drops the diagnostics."""
    try:
        _verify_directory_binding(binding)
    except AnalyzerError:
        return
    lines = [
        "reference_video_analyzer diagnostics",
        f"module_version={MODULE_VERSION}",
        f"timestamp={datetime.now(timezone.utc).isoformat()}",
        f"step={step}",
        f"error={type(exc).__name__}: {exc}",
        f"source={source}",
    ]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(DIAGNOSTICS_FILENAME, flags, 0o600, dir_fd=binding.output_fd)
    except OSError:
        return
    try:
        os.write(fd, payload)
    except OSError:
        pass
    finally:
        os.close(fd)


def _cleanup_frames(
    binding: DirectoryBinding, created: dict[str, FrameFingerprint]
) -> None:
    """Remove the frames directory only while it is still the bound original
    directory; a replaced/symlinked frames path is never followed.

    Only the fixed basenames this run created are unlinked, through the
    bound frames fd, and only while the entry still names the exact inode
    recorded at creation; unknown or replaced entries are preserved.  The
    directory is then removed through the bound output fd, best-effort."""
    try:
        _verify_directory_binding(binding)
    except AnalyzerError:
        return
    try:
        for name, fingerprint in created.items():
            try:
                info = os.lstat(name, dir_fd=binding.frames_fd)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and (
                info.st_dev,
                info.st_ino,
            ) == (fingerprint.dev, fingerprint.ino):
                try:
                    os.unlink(name, dir_fd=binding.frames_fd)
                except OSError:
                    pass
        os.rmdir(FRAMES_DIRNAME, dir_fd=binding.output_fd)
    except OSError:
        pass


def _cleanup_completion_files(
    written: dict[str, tuple[int, int, int]], binding: DirectoryBinding
) -> None:
    """Remove only the completion files this run actually created.

    Runs only while the output directory binding still verifies (so an
    external target behind a swapped directory is never unlinked).  The two
    fixed basenames are the only entries ever touched, through the bound
    output fd, and only while the entry still names the exact inode this
    run created; anything else -- including attacker-replaced entries -- is
    left alone."""
    try:
        _verify_directory_binding(binding)
    except AnalyzerError:
        return
    for name, (dev, ino, _size) in written.items():
        try:
            if name not in (ARTIFACT_FILENAME, RECEIPT_FILENAME):
                continue
            info = os.lstat(name, dir_fd=binding.output_fd)
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (dev, ino):
                os.unlink(name, dir_fd=binding.output_fd)
        except OSError:
            pass


def _build_receipt(
    output_dir: Path,
    artifact: dict[str, Any],
    *,
    probe: ProbeResult,
    ffmpeg_version: str,
    scene_threshold: float,
    duration_seconds: float,
    cut_times: list[float],
    scene_refinement: dict[str, Any],
) -> dict[str, Any]:
    shots = []
    for shot in artifact["detected_shots"]:
        frame = shot["frames"][0]
        shots.append(
            {
                "id": shot["id"],
                "in_seconds": shot["in_seconds"],
                "out_seconds": shot["out_seconds"],
                "frame_time_seconds": frame["time_seconds"],
                "frame_absolute_path": frame["absolute_path"],
                "frame_sha256": frame["bytes_sha256"],
            }
        )
    receipt = {
        "schema_version": 1,
        "kind": "reference_video_analyzer_receipt",
        "adapter": "local-ffmpeg",
        "toolchain": "local ffmpeg/ffprobe",
        "ffprobe_version": probe.version,
        "ffmpeg_version": ffmpeg_version,
        "scene_threshold": scene_threshold,
        "audio_status": "not_analyzed",
        "duration_seconds": duration_seconds,
        "scene_cut_times": cut_times,
        "scene_refinement": scene_refinement,
        "shots": shots,
        "reference_mechanical_analysis_path": str(output_dir / ARTIFACT_FILENAME),
        "reference_mechanical_analysis_sha256": artifact["reference_mechanical_analysis_sha256"],
    }
    receipt["receipt_sha256"] = canonical_sha256(
        {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    )
    return receipt


def analyze_reference_video(
    source_path: str | Path,
    output_dir: str | Path,
    *,
    runner: Runner | None = None,
    frame_runner: FrameRunner | None = None,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    max_duration_seconds: float | None = DEFAULT_MAX_DURATION_SECONDS,
    max_shots: int | None = DEFAULT_MAX_SHOTS,
    max_keyframes: int | None = DEFAULT_MAX_KEYFRAMES,
    frames_per_shot: int = DEFAULT_FRAMES_PER_SHOT,
    probe_timeout: float | None = 60.0,
    detect_timeout: float | None = None,
    frame_timeout: float | None = 120.0,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> dict[str, Any]:
    """Run the full mechanical reference analysis pipeline.

    Returns the validated artifact built by
    ``phase17_contracts.build_reference_mechanical_analysis``.  Writes frames
    into a brand-new ``frames`` directory, an exclusive artifact JSON and an
    exclusive receipt JSON.  Raises :class:`AnalyzerError` on any failure and
    never leaves a completion JSON behind.

    Resource limits have finite safe defaults (``DEFAULT_MAX_DURATION_SECONDS``,
    ``DEFAULT_MAX_SHOTS``, ``DEFAULT_MAX_KEYFRAMES``, ``MAX_FRAME_BYTES``);
    passing ``None`` is rejected because unlimited analysis is not allowed.

    Frame extraction uses the binary :data:`FrameRunner` interface; when
    ``frame_runner`` is omitted the injected ``runner`` is reused if it
    implements that interface (it must return bytes, or the run fails
    closed), and otherwise the default binary runner is used.
    """
    runner = runner or default_runner
    if (
        not isinstance(max_frame_bytes, int)
        or isinstance(max_frame_bytes, bool)
        or max_frame_bytes < 1
    ):
        raise AnalyzerError("max_frame_bytes must be a positive integer")
    if frame_runner is None:
        frame_runner = runner if runner is not default_runner else default_frame_runner
    source = validate_source_input(source_path)
    probe_timeout = _finite_positive(probe_timeout, "probe_timeout")
    frame_timeout = _finite_positive(frame_timeout, "frame_timeout")
    if detect_timeout is not None:
        detect_timeout = _finite_positive(detect_timeout, "detect_timeout")
    if max_duration_seconds is None:
        raise AnalyzerError("max_duration_seconds must not be None (unlimited mode is not allowed)")
    if max_shots is None:
        raise AnalyzerError("max_shots must not be None (unlimited mode is not allowed)")
    if max_keyframes is None:
        raise AnalyzerError("max_keyframes must not be None (unlimited mode is not allowed)")
    duration_limit = _finite_float(max_duration_seconds, "max_duration_seconds")
    if duration_limit <= 0:
        raise AnalyzerError("max_duration_seconds must be positive")
    if not isinstance(max_shots, int) or isinstance(max_shots, bool) or max_shots < 1:
        raise AnalyzerError("max_shots must be an integer of at least 1")
    if not isinstance(max_keyframes, int) or isinstance(max_keyframes, bool) or max_keyframes < 1:
        raise AnalyzerError("max_keyframes must be an integer of at least 1")
    if (
        not isinstance(frames_per_shot, int)
        or isinstance(frames_per_shot, bool)
        or frames_per_shot < 1
    ):
        raise AnalyzerError("frames_per_shot must be a positive integer")
    output, frames_dir = prepare_output_dir(output_dir)
    binding = _bind_directories(output, frames_dir)
    written: dict[str, tuple[int, int, int]] = {}
    fingerprints: dict[str, FrameFingerprint] = {}
    step = "prepare"
    try:
        step = "source_snapshot_before"
        before = _source_snapshot(source)
        _verify_directory_binding(binding)
        step = "probe"
        _verify_directory_binding(binding)
        probe = probe_media(source, ffprobe_bin=ffprobe_bin, runner=runner, timeout=probe_timeout)
        _verify_source_snapshot(before, source)
        _verify_directory_binding(binding)
        duration = probe.duration_seconds
        if duration > duration_limit:
            raise AnalyzerError(f"media duration {duration}s exceeds limit {duration_limit}s")
        step = "ffmpeg_version"
        _verify_directory_binding(binding)
        version_result = _run([ffmpeg_bin, "-version"], runner, probe_timeout)
        if version_result.returncode != 0:
            raise AnalyzerError(
                f"ffmpeg version probe failed (exit {version_result.returncode}): "
                f"{version_result.stderr.strip()[:300]}"
            )
        ffmpeg_version = _parse_tool_version(version_result.stdout, "ffmpeg")
        _verify_source_snapshot(before, source)
        _verify_directory_binding(binding)
        if detect_timeout is None:
            detect_timeout = min(1800.0, max(120.0, duration * 2.0 + 120.0))
        step = "scene_detection"
        _verify_directory_binding(binding)
        scene_refinement: dict[str, Any] = {}
        cut_times = detect_scene_cuts(
            source,
            duration,
            ffmpeg_bin=ffmpeg_bin,
            runner=runner,
            threshold=scene_threshold,
            timeout=detect_timeout,
            frame_runner=frame_runner,
            refinement_evidence=scene_refinement,
        )
        _verify_source_snapshot(before, source)
        _verify_directory_binding(binding)
        shots = build_shots(cut_times, duration)
        if len(shots) > max_shots:
            raise AnalyzerError(f"shot count {len(shots)} exceeds limit {max_shots}")
        required_keyframes = len(shots) * frames_per_shot
        if required_keyframes > max_keyframes:
            raise AnalyzerError(
                f"required keyframes {required_keyframes} exceed limit {max_keyframes}"
            )
        step = "frame_extraction"
        for index, shot in enumerate(shots, 1):
            shot_frames: list[dict[str, Any]] = []
            for frame_index, candidate in enumerate(
                temporal_sample_times(
                    shot["in_seconds"], shot["out_seconds"], frames_per_shot
                ),
                1,
            ):
                basename = f"shot-{index:04d}-frame-{frame_index:02d}.png"
                _verify_directory_binding(binding)
                fingerprint = extract_frame(
                    source,
                    candidate,
                    basename,
                    frames_fd=binding.frames_fd,
                    ffmpeg_bin=ffmpeg_bin,
                    frame_runner=frame_runner,
                    timeout=frame_timeout,
                    max_frame_bytes=max_frame_bytes,
                )
                if fingerprint is None:
                    raise AnalyzerError(
                        f"temporal frame extraction failed for {shot['id']} frame {frame_index}"
                    )
                fingerprints[basename] = fingerprint
                shot_frames.append(
                    {
                        "time_seconds": candidate,
                        "absolute_path": str(frames_dir / basename),
                    }
                )
                _verify_source_snapshot(before, source)
                _verify_directory_binding(binding)
            shot["frames"] = shot_frames
        step = "artifact"
        artifact = build_reference_mechanical_analysis(
            source,
            detected_shots=shots,
            keyframe_limit=max_keyframes,
            ffprobe_receipt=probe.receipt,
        )
        _verify_artifact_frames_on_bound_fd(artifact, fingerprints, binding)
        validate_reference_mechanical_analysis(artifact, verify_files=True)
        _verify_artifact_frames_on_bound_fd(artifact, fingerprints, binding)
        if artifact["reference_file"]["bytes_sha256"] != before.sha256:
            raise AnalyzerError(
                "artifact source SHA-256 does not match the original snapshot"
            )
        _verify_source_snapshot(before, source)
        _verify_directory_binding(binding)
        receipt = _build_receipt(
            output,
            artifact,
            probe=probe,
            ffmpeg_version=ffmpeg_version,
            scene_threshold=scene_threshold,
            duration_seconds=duration,
            cut_times=cut_times,
            scene_refinement=scene_refinement,
        )
        step = "receipt"
        _verify_artifact_frames_on_bound_fd(artifact, fingerprints, binding)
        receipt_path = output / RECEIPT_FILENAME
        written[RECEIPT_FILENAME] = _write_exclusive(receipt_path, receipt, binding=binding)
        _verify_completion_file(
            receipt_path,
            "receipt",
            binding=binding,
            expected=written[RECEIPT_FILENAME],
        )
        _verify_source_snapshot(before, source)
        _verify_artifact_frames_on_bound_fd(artifact, fingerprints, binding)
        step = "artifact_write"
        _verify_artifact_frames_on_bound_fd(artifact, fingerprints, binding)
        artifact_path = output / ARTIFACT_FILENAME
        written[ARTIFACT_FILENAME] = _write_exclusive(artifact_path, artifact, binding=binding)
        _verify_completion_file(
            artifact_path,
            "artifact",
            binding=binding,
            expected=written[ARTIFACT_FILENAME],
        )
        step = "final_source_verification"
        _verify_source_snapshot(before, source)
        _verify_artifact_frames_on_bound_fd(artifact, fingerprints, binding)
        _verify_directory_binding(binding)
        return artifact
    except Exception as exc:
        try:
            _verify_directory_binding(binding)
            _write_diagnostics(binding, step, exc, source=source)
            _cleanup_completion_files(written, binding)
            _cleanup_frames(binding, fingerprints)
        except AnalyzerError:
            pass
        if isinstance(exc, AnalyzerError):
            raise
        raise AnalyzerError(f"{step}: {exc}") from exc
    finally:
        binding.close()


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner | None = None,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> int:
    parser = argparse.ArgumentParser(
        prog="reference_video_analyzer",
        description=(
            "Local mechanical reference video analysis: ffprobe version/duration, "
            "ffmpeg scene-change shot boundaries, ordered temporal frames per shot. "
            "Produces no visual understanding and never analyzes audio."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {MODULE_VERSION}")
    parser.add_argument("--source", required=True, help="absolute path of the reference video (symlinks rejected)")
    parser.add_argument("--output", required=True, help="absolute output directory; must not exist or must be empty")
    parser.add_argument(
        "--scene-threshold",
        type=float,
        default=DEFAULT_SCENE_THRESHOLD,
        help=f"ffmpeg scene score threshold in (0, 1] (default {DEFAULT_SCENE_THRESHOLD:g})",
    )
    parser.add_argument(
        "--max-duration",
        type=float,
        dest="max_duration_seconds",
        default=DEFAULT_MAX_DURATION_SECONDS,
        help=f"reject media longer than this many seconds (default {DEFAULT_MAX_DURATION_SECONDS:g})",
    )
    parser.add_argument(
        "--max-shots",
        type=int,
        dest="max_shots",
        default=DEFAULT_MAX_SHOTS,
        help=f"reject analyses with more shots than this (default {DEFAULT_MAX_SHOTS})",
    )
    parser.add_argument(
        "--frames-per-shot",
        type=int,
        default=DEFAULT_FRAMES_PER_SHOT,
        help=f"ordered temporal frames to extract inside each shot (default {DEFAULT_FRAMES_PER_SHOT})",
    )
    parser.add_argument(
        "--max-keyframes",
        type=int,
        dest="max_keyframes",
        default=DEFAULT_MAX_KEYFRAMES,
        help=f"reject analyses needing more keyframes than this (default {DEFAULT_MAX_KEYFRAMES})",
    )
    args = parser.parse_args(argv)
    try:
        artifact = analyze_reference_video(
            args.source,
            args.output,
            runner=runner,
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=ffprobe_bin,
            scene_threshold=args.scene_threshold,
            max_duration_seconds=args.max_duration_seconds,
            max_shots=args.max_shots,
            max_keyframes=args.max_keyframes,
            frames_per_shot=args.frames_per_shot,
        )
    except AnalyzerError as exc:
        print(f"reference video analysis failed: {exc}", file=sys.stderr)
        return 1
    shots = artifact["detected_shots"]
    duration = max(float(shot["out_seconds"]) for shot in shots)
    print(str(Path(args.output) / ARTIFACT_FILENAME))
    print(f"duration_seconds={duration}")
    print(f"shots={len(shots)}")
    print(f"keyframes={artifact['keyframe_count']}")
    print(f"source_sha256={artifact['reference_file']['bytes_sha256']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
