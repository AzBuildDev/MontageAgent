"""C1 deterministic strict reference frame review committer.

This module owns the commit step that turns a validated mechanical reference
analysis plus a complete set of frame interpretations into the two canonical
Phase 17 artifacts of a reference run:

* ``reference_quality_sidecar.json`` -- the deterministic quality gate
  sidecar.  It only records that structure, coverage and hash gates passed;
  it never claims that any visual model or reviewer looked at the frames
  (see ``gate_scope``).
* ``reference_frame_review.json`` -- the canonical strict frame review
  artifact, built and validated exclusively through
  ``phase17_contracts.build_reference_quality_artifact`` /
  ``build_reference_frame_review`` and the matching validators.

Guarantees
----------
* Pure Python; no network, no subprocess, no Resolve, no database writes.
  Source media and frame files are only ever opened read-only.
* ``mechanical_analysis_path`` must be absolute, free of symlink components,
  canonically inside the fixed ``run_root`` (which must be strictly inside
  ``workspace_root``), a regular file with a single hard link, and stable
  (dev/ino/size/mtime/bytes) before and after the commit.
* The analysis container directory identity (dev/ino) is bound before and
  after the commit; every mechanical frame must be canonically inside that
  container.  The source reference file must be a regular non-symlink file
  with a single hard link (symlinked *parents* stay allowed, matching the
  analyzer contract) and a bounded size.
* ``interpretations`` is a fixed Python list of per-shot rows (a JSON string
  is rejected).  It must cover every mechanical shot exactly once, in order,
  with exact frame-index coverage, one ``read=true`` frame read per frame
  with a concrete nonblank observation, all eight canonical visual fields
  nonblank, no unknown/forged trust fields, no NUL bytes, bounded payload
  and field sizes, and no non-finite numbers.  Generic/repeated summaries
  are rejected by the canonical validator.
* The reviewer is fixed to ``agent_visual_review``.
* Outputs are fixed to ``reference_quality_sidecar.json`` and
  ``reference_frame_review.json`` inside the mechanical analysis container.
  They are published with a same-directory temporary file, ``fsync``, and an
  atomic no-overwrite link (never ``os.replace``, so an existing output can
  never be clobbered): missing -> created, byte/object-identical -> reused
  (idempotent), anything else -> fail closed.
* Concurrent commits are serialized with an exclusive ``flock`` on the
  mechanical analysis file itself, so two commits can never overwrite each
  other; the second identical commit returns the idempotent receipt.
* Every failure removes the outputs and temporaries created by this run and
  leaves no partial state; outputs are only ever deleted while they still
  name the exact inodes this run created.
* Errors are bounded: the module raises :class:`ReferenceReviewCommitError`
  whose messages never contain interpretation payloads, raw file contents or
  tracebacks.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import secrets
import stat
import time
from pathlib import Path
from typing import Any, Callable

try:
    from .editing_blueprint import BlueprintError, canonical_sha256
    from .phase17_contracts import (
        build_reference_frame_review,
        build_reference_quality_artifact,
        validate_reference_frame_review,
        validate_reference_mechanical_analysis,
    )
except ImportError:  # pragma: no cover
    from editing_blueprint import BlueprintError, canonical_sha256
    from phase17_contracts import (
        build_reference_frame_review,
        build_reference_quality_artifact,
        validate_reference_frame_review,
        validate_reference_mechanical_analysis,
    )

MODULE_VERSION = "1.0.0"
REVIEW_FILENAME = "reference_frame_review.json"
SIDECAR_FILENAME = "reference_quality_sidecar.json"
DEFAULT_REVIEWER = "agent_visual_review"
UNDERSTANDING_STATUS = "visual_reviewed_strict"
NEXT_ACTION = "reference_run_ready"
AUDIO_STATUS = "audio_not_reviewed"
SIDECAR_GATE_SCOPE = "structure_coverage_hash_gate_only"
MAX_MECHANICAL_BYTES = 32 * 1024 * 1024
MAX_SOURCE_BYTES = 8 * 1024 * 1024 * 1024
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_INTERPRETATION_BYTES = 8 * 1024 * 1024
MAX_FIELD_CHARS = 128 * 1024
LOCK_TIMEOUT_SECONDS = 60.0
LOCK_RETRY_SECONDS = 0.05
_VISUAL_FIELDS = (
    "subject",
    "action",
    "timing",
    "composition",
    "movement",
    "lighting",
    "quality_control",
    "editorial_use",
)
_SHOT_KEYS = frozenset(("shot_id", "frame_indices", "frame_reads") + _VISUAL_FIELDS)
_READ_KEYS = frozenset(("index", "read", "observation"))
_FILESYSTEM_ROOT = Path(os.path.sep)

__all__ = [
    "AUDIO_STATUS",
    "DEFAULT_REVIEWER",
    "LOCK_TIMEOUT_SECONDS",
    "MAX_FIELD_CHARS",
    "MAX_INTERPRETATION_BYTES",
    "MAX_MECHANICAL_BYTES",
    "NEXT_ACTION",
    "REVIEW_FILENAME",
    "ReferenceReviewCommitError",
    "SIDECAR_FILENAME",
    "UNDERSTANDING_STATUS",
    "commit_reference_frame_review",
]


class ReferenceReviewCommitError(Exception):
    """Bounded commit failure.

    Messages are fixed and safe: they never contain interpretation payloads,
    raw file contents, or tracebacks.
    """


def _fail(message: str) -> None:
    raise ReferenceReviewCommitError(message)


def _require_absolute(path: Path, what: str) -> None:
    if not os.path.isabs(str(path)):
        _fail(f"{what} must be an absolute path")


def _reject_symlink_components(path: Path, what: str) -> None:
    """Reject paths whose leaf or any parent component is a symlink.

    Direct children of the filesystem root (for example macOS ``/var`` ->
    ``/private/var``) are system-managed shims that users cannot create, so
    they are allowed; every other symlink component fails closed.
    """
    current = Path(os.path.normpath(str(path)))
    while True:
        if current.is_symlink() and current.parent != _FILESYSTEM_ROOT:
            _fail(f"{what} must not contain symlink components")
        parent = current.parent
        if parent == current:
            break
        current = parent


def _canonical_root(root: str | Path, what: str) -> Path:
    raw = Path(root).expanduser()
    _require_absolute(raw, what)
    _reject_symlink_components(raw, what)
    resolved = raw.resolve()
    if not resolved.is_dir():
        _fail(f"{what} must be an existing directory")
    return resolved


def _require_inside(path: Path, root: Path, what: str) -> None:
    try:
        path.relative_to(root)
    except ValueError:
        _fail(f"{what} must be canonically inside its allowed root")


def _require_strictly_inside(path: Path, root: Path, what: str) -> None:
    _require_inside(path, root, what)
    if path == root:
        _fail(f"{what} must be strictly inside its allowed root")


def _dir_identity(path: Path, what: str) -> tuple[int, int]:
    try:
        info = path.stat()
    except OSError:
        _fail(f"{what} cannot be inspected")
    if not stat.S_ISDIR(info.st_mode):
        _fail(f"{what} must be a directory")
    return (info.st_dev, info.st_ino)


def _verify_dir_identity(path: Path, dev: int, ino: int, what: str) -> None:
    current = _dir_identity(path, what)
    if current != (dev, ino):
        _fail(f"{what} identity changed during the commit")


def _open_no_follow(path: Path, what: str) -> int:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        _fail(f"{what} cannot be opened ({exc.strerror or type(exc).__name__})")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            _fail(f"{what} must be a regular file")
        if info.st_nlink != 1:
            _fail(f"{what} must not be a hard link")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def _sha256_fd(fd: int, size: int, what: str) -> str:
    digest = hashlib.sha256()
    offset = 0
    remaining = size
    while remaining > 0:
        chunk = os.pread(fd, min(1024 * 1024, remaining), offset)
        if not chunk:
            _fail(f"{what} shrank while being read")
        digest.update(chunk)
        offset += len(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def _read_fd(fd: int, size: int, cap: int, what: str) -> bytes:
    if size > cap:
        _fail(f"{what} exceeds the size cap")
    chunks = bytearray()
    offset = 0
    remaining = size
    while remaining > 0:
        chunk = os.pread(fd, min(1024 * 1024, remaining), offset)
        if not chunk:
            _fail(f"{what} shrank while being read")
        chunks.extend(chunk)
        offset += len(chunk)
        remaining -= len(chunk)
    return bytes(chunks)


def _snapshot_fd(fd: int, what: str, *, max_bytes: int) -> tuple[int, int, int, int, str]:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        _fail(f"{what} must be a stable regular file with a single hard link")
    if before.st_size > max_bytes:
        _fail(f"{what} exceeds the size cap")
    sha = _sha256_fd(fd, before.st_size, what)
    after = os.fstat(fd)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        _fail(f"{what} changed while being read")
    return (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, sha)


def _verify_path_identity(path: Path, snapshot: tuple[int, int, int, int, str], what: str) -> None:
    try:
        info = path.lstat()
    except OSError:
        _fail(f"{what} path can no longer be inspected")
    if (info.st_dev, info.st_ino) != (snapshot[0], snapshot[1]):
        _fail(f"{what} path identity changed during the commit")


def _read_file_exact(path: Path, size: int, what: str) -> bytes:
    fd = _open_no_follow(path, what)
    try:
        raw = _read_fd(fd, size, size, what)
        info = os.fstat(fd)
        if info.st_size != size:
            _fail(f"{what} size changed while being read")
        return raw
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _lock_exclusive(fd: int, timeout: float) -> None:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(float(timeout)) or timeout <= 0:
        _fail("lock timeout must be a finite positive number")
    deadline = time.monotonic() + float(timeout)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic() >= deadline:
                _fail("could not acquire the commit lock before the timeout")
            time.sleep(LOCK_RETRY_SECONDS)


def _reject_json_constant(value: str) -> Any:
    _fail("JSON payload contains a non-finite number constant")


def _parse_strict_json(raw: bytes, what: str) -> Any:
    if b"\x00" in raw:
        _fail(f"{what} contains NUL bytes")
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except ReferenceReviewCommitError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        _fail(f"{what} is not valid UTF-8 JSON")


def _dump_canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        _fail("artifact contains values that cannot be serialized deterministically")


def _canonical(action: str, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a canonical Phase 17 builder/validator with bounded errors."""
    try:
        return call(*args, **kwargs)
    except ReferenceReviewCommitError:
        raise
    except Exception as exc:
        detail = str(exc) if isinstance(exc, BlueprintError) else type(exc).__name__
        raise ReferenceReviewCommitError(f"canonical {action} rejected the artifact: {detail[:200]}") from None


def _snapshot_media_file(path: Path, what: str, *, max_bytes: int) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        _fail(f"{what} file does not exist")
    except OSError:
        _fail(f"{what} file cannot be inspected")
    if stat.S_ISLNK(info.st_mode):
        _fail(f"{what} must not be a symlink")
    if not stat.S_ISREG(info.st_mode):
        _fail(f"{what} must be a regular file")
    if info.st_nlink != 1:
        _fail(f"{what} must not be a hard link")
    if info.st_size > max_bytes:
        _fail(f"{what} exceeds the size cap")


def _validate_media_paths(mechanical: dict[str, Any], container: Path) -> None:
    """Path-safety pre-checks before the canonical validator hashes anything.

    The source keeps the analyzer contract (absolute, regular, single hard
    link, non-symlink leaf; symlinked parents allowed so external media
    libraries stay usable) and is bounded in size.  Every mechanical frame
    must be a stable regular file canonically inside the analysis container.
    """
    source_raw = mechanical["reference_file"]["absolute_path"]
    if not isinstance(source_raw, str) or not source_raw.strip():
        _fail("reference source path in the mechanical analysis must be a nonblank string")
    _snapshot_media_file(Path(source_raw).expanduser(), "reference source", max_bytes=MAX_SOURCE_BYTES)
    for shot in mechanical["detected_shots"]:
        frames = shot.get("frames")
        if not isinstance(frames, list):
            _fail("mechanical analysis shot frames must be a list")
        for frame in frames:
            raw = frame.get("absolute_path")
            if not isinstance(raw, str) or not raw.strip():
                _fail("frame path in the mechanical analysis must be a nonblank string")
            frame_path = Path(raw).expanduser()
            _require_absolute(frame_path, "frame")
            _reject_symlink_components(frame_path, "frame")
            resolved = frame_path.resolve()
            try:
                resolved.relative_to(container)
            except ValueError:
                _fail("mechanical frame must be bound inside its analysis container")
            _snapshot_media_file(resolved, "frame", max_bytes=MAX_FRAME_BYTES)


def _reject_nul_and_nonfinite(value: Any) -> None:
    if isinstance(value, str):
        if "\x00" in value:
            _fail("interpretation payload contains NUL bytes")
    elif isinstance(value, float):
        if not math.isfinite(value):
            _fail("interpretation payload contains a non-finite number")
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and "\x00" in key:
                _fail("interpretation payload contains NUL bytes")
            _reject_nul_and_nonfinite(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_nul_and_nonfinite(item)


def _validate_interpretations(interpretations: list[dict[str, Any]], mechanical: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize interpretations into closed-schema review rows.

    Structural coverage, identity, payload bounds and field shape are
    enforced here; generic/repeated descriptions and all hash/schema truth
    are left to the canonical Phase 17 builders/validators.
    """
    shots = mechanical["detected_shots"]
    if len(interpretations) != len(shots):
        _fail("interpretations must cover every mechanical shot exactly once, in order")
    try:
        payload = json.dumps(interpretations, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        _fail("interpretations contain non-finite or non-serializable values")
    if len(payload.encode("utf-8")) > MAX_INTERPRETATION_BYTES:
        _fail("interpretations payload exceeds the size cap")
    _reject_nul_and_nonfinite(interpretations)
    rows: list[dict[str, Any]] = []
    for expected, row in zip(shots, interpretations):
        if not isinstance(row, dict):
            _fail("every interpretation must be an object")
        if set(row) - _SHOT_KEYS:
            _fail("interpretation contains fields outside the closed review schema")
        if row.get("shot_id") != expected["id"]:
            _fail("interpretation shot identity does not match the mechanical shot order")
        mechanical_frames = [frame["index"] for frame in expected["frames"]]
        frame_indices = row.get("frame_indices")
        if not isinstance(frame_indices, list) or not all(isinstance(index, int) and not isinstance(index, bool) for index in frame_indices):
            _fail("interpretation frame coverage must be a list of integer frame indices")
        if frame_indices != mechanical_frames:
            _fail("interpretation frame coverage must match the mechanical shot frames exactly, in order")
        reads = row.get("frame_reads")
        if not isinstance(reads, list) or len(reads) != len(mechanical_frames):
            _fail("interpretation frame reads must cover every mechanical frame exactly once, in order")
        normalized_reads: list[dict[str, Any]] = []
        for item, expected_index in zip(reads, mechanical_frames):
            if not isinstance(item, dict):
                _fail("every frame read must be an object")
            if set(item) - _READ_KEYS:
                _fail("frame read contains fields outside the closed schema")
            index = item.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index != expected_index:
                _fail("frame read indices must match the mechanical frames in order")
            if item.get("read") is not True:
                _fail("every frame must be marked read=true")
            observation = item.get("observation")
            if not isinstance(observation, str) or not observation.strip():
                _fail("every frame read needs a concrete nonblank observation")
            if len(observation) > MAX_FIELD_CHARS:
                _fail("frame observation exceeds the field size cap")
            normalized_reads.append({"index": index, "read": True, "observation": observation})
        normalized: dict[str, Any] = {
            "shot_id": expected["id"],
            "frame_indices": list(frame_indices),
            "frame_reads": normalized_reads,
        }
        for field in _VISUAL_FIELDS:
            value = row.get(field)
            if not isinstance(value, str) or not value.strip():
                _fail(f"interpretation field '{field}' must be a nonblank string")
            if len(value) > MAX_FIELD_CHARS:
                _fail(f"interpretation field '{field}' exceeds the field size cap")
            normalized[field] = value
        rows.append(normalized)
    return rows


def _output_state(path: Path, expected_obj: Any, expected_bytes: bytes, what: str) -> bool:
    """True when the output exists with identical bytes/object, False when
    missing; anything else (symlink, hard link, directory, different content)
    fails closed."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        _fail(f"{what} output path cannot be inspected")
    if stat.S_ISLNK(info.st_mode):
        _fail(f"{what} output must not be a symlink")
    if not stat.S_ISREG(info.st_mode):
        _fail(f"{what} output must be a regular file")
    if info.st_nlink != 1:
        _fail(f"{what} output must not be a hard link")
    if info.st_size != len(expected_bytes):
        _fail(f"{what} output already exists with different content; refusing to overwrite")
    raw = _read_file_exact(path, info.st_size, what)
    if raw != expected_bytes:
        _fail(f"{what} output already exists with different content; refusing to overwrite")
    if _parse_strict_json(raw, what) != expected_obj:
        _fail(f"{what} output already exists with different content; refusing to overwrite")
    return True


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        _fail(f"output directory cannot be fsynced ({exc.strerror or type(exc).__name__})")
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            _fail(f"output directory cannot be fsynced ({exc.strerror or type(exc).__name__})")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _publish_output(
    final: Path,
    expected_bytes: bytes,
    *,
    published: dict[Path, tuple[int, int, bytes]],
    tmp_paths: list[Path],
) -> None:
    """Atomic no-overwrite publish: same-directory temp + fsync + link/unlink.

    ``os.link`` fails with EEXIST when the final path already exists, so an
    existing output can never be overwritten, even by a non-cooperating actor
    racing between the existence check and the publish.
    """
    tmp = final.parent / f".{final.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = -1
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        tmp_paths.append(tmp)
        written = 0
        while written < len(expected_bytes):
            count = os.write(fd, expected_bytes[written:])
            if count <= 0:
                _fail(f"cannot write the {final.name} output")
            written += count
        os.fsync(fd)
        info = os.fstat(fd)
        if info.st_size != len(expected_bytes) or info.st_nlink != 1:
            _fail(f"{final.name} temporary output is not stable")
        os.close(fd)
        fd = -1
        published[final] = (info.st_dev, info.st_ino, expected_bytes)
        try:
            os.link(str(tmp), str(final))
        except FileExistsError:
            _fail(f"{final.name} output appeared concurrently; refusing to overwrite")
        except OSError as exc:
            _fail(f"{final.name} output cannot be published ({exc.strerror or type(exc).__name__})")
        try:
            os.unlink(str(tmp))
        except OSError:
            _fail("temporary output cannot be removed after publishing")
        _fsync_dir(final.parent)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _verify_published(path: Path, dev: int, ino: int, expected_bytes: bytes) -> None:
    try:
        info = path.lstat()
    except OSError:
        _fail("published output can no longer be inspected")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) != (dev, ino):
        _fail("published output identity changed after writing")
    raw = _read_file_exact(path, len(expected_bytes), "published output")
    if raw != expected_bytes:
        _fail("published output bytes changed after writing")
    _parse_strict_json(raw, "published output")


def _cleanup(published: dict[Path, tuple[int, int, bytes]], tmp_paths: list[Path]) -> None:
    for path, (dev, ino, _) in published.items():
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == (dev, ino):
            try:
                os.unlink(str(path))
            except OSError:
                pass
    for tmp in tmp_paths:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass


def _receipt(
    mechanical: dict[str, Any],
    review: dict[str, Any],
    quality: dict[str, Any],
    mech_path: Path,
    container: Path,
    shot_count: int,
    frame_count: int,
    idempotent: bool,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "commit_version": MODULE_VERSION,
        "status": "verified",
        "understanding_status": UNDERSTANDING_STATUS,
        "next_action": NEXT_ACTION,
        "audio_status": AUDIO_STATUS,
        "reviewer": DEFAULT_REVIEWER,
        "mechanical_analysis_path": str(mech_path),
        "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
        "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"],
        "quality_sidecar_path": str(container / SIDECAR_FILENAME),
        "quality_sidecar_sha256": quality["sidecar_sha256"],
        "reference_frame_review_path": str(container / REVIEW_FILENAME),
        "reference_frame_review_sha256": review["reference_frame_review_sha256"],
        "shot_count": shot_count,
        "frame_count": frame_count,
        "idempotent": bool(idempotent),
    }


def _commit(
    workspace_root: str | Path,
    run_root: str | Path,
    mechanical_analysis_path: str | Path,
    interpretations: list[dict[str, Any]],
) -> dict[str, Any]:
    workspace = _canonical_root(workspace_root, "workspace_root")
    run_root_resolved = _canonical_root(run_root, "run_root")
    _require_strictly_inside(run_root_resolved, workspace, "run_root")
    mechanical_raw = Path(mechanical_analysis_path).expanduser()
    _require_absolute(mechanical_raw, "mechanical_analysis_path")
    _reject_symlink_components(mechanical_raw, "mechanical_analysis_path")
    mechanical_path = mechanical_raw.resolve()
    _require_inside(mechanical_path, run_root_resolved, "mechanical_analysis_path")
    _require_inside(mechanical_path, workspace, "mechanical_analysis_path")
    container = mechanical_path.parent
    container_dev, container_ino = _dir_identity(container, "analysis container")
    published: dict[Path, tuple[int, int, bytes]] = {}
    tmp_paths: list[Path] = []
    succeeded = False
    mechanical_fd = -1
    try:
        mechanical_fd = _open_no_follow(mechanical_path, "mechanical analysis")
        _lock_exclusive(mechanical_fd, LOCK_TIMEOUT_SECONDS)
        mechanical_snapshot = _snapshot_fd(mechanical_fd, "mechanical analysis", max_bytes=MAX_MECHANICAL_BYTES)
        _verify_path_identity(mechanical_path, mechanical_snapshot, "mechanical analysis")
        raw = _read_fd(mechanical_fd, mechanical_snapshot[2], MAX_MECHANICAL_BYTES, "mechanical analysis")
        mechanical = _parse_strict_json(raw, "mechanical analysis")
        if not isinstance(mechanical, dict):
            _fail("mechanical analysis must be a JSON object")
        _validate_media_paths(mechanical, container)
        _canonical(
            "validate_reference_mechanical_analysis",
            validate_reference_mechanical_analysis,
            mechanical,
            verify_files=True,
        )
        rows = _validate_interpretations(interpretations, mechanical)
        shot_count = len(mechanical["detected_shots"])
        frame_count = sum(len(shot["frames"]) for shot in mechanical["detected_shots"])
        sidecar_obj = {
            "status": "verified",
            "passed": True,
            "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
            "frame_count": frame_count,
            "shot_count": shot_count,
            "reviewed_shots_sha256": canonical_sha256(rows),
            "gate_scope": SIDECAR_GATE_SCOPE,
        }
        sidecar_bytes = _dump_canonical(sidecar_obj)
        sidecar_path = container / SIDECAR_FILENAME
        review_path = container / REVIEW_FILENAME
        sidecar_identical = _output_state(sidecar_path, sidecar_obj, sidecar_bytes, "quality sidecar")
        if not sidecar_identical:
            _publish_output(sidecar_path, sidecar_bytes, published=published, tmp_paths=tmp_paths)
        quality = _canonical(
            "build_reference_quality_artifact",
            build_reference_quality_artifact,
            mechanical,
            reviewed_shots=rows,
            sidecar_path=str(sidecar_path),
        )
        review = _canonical(
            "build_reference_frame_review",
            build_reference_frame_review,
            mechanical,
            interpretations=rows,
            quality_artifact=quality,
            reviewer=DEFAULT_REVIEWER,
        )
        _canonical("validate_reference_frame_review", validate_reference_frame_review, review, mechanical)
        review_bytes = _dump_canonical(review)
        review_identical = _output_state(review_path, review, review_bytes, "frame review")
        if not review_identical:
            _publish_output(review_path, review_bytes, published=published, tmp_paths=tmp_paths)
        _verify_path_identity(mechanical_path, mechanical_snapshot, "mechanical analysis")
        final_snapshot = _snapshot_fd(mechanical_fd, "mechanical analysis", max_bytes=MAX_MECHANICAL_BYTES)
        if final_snapshot != mechanical_snapshot:
            _fail("mechanical analysis changed during the commit")
        disk_review = _parse_strict_json(
            _read_file_exact(review_path, len(review_bytes), "frame review"),
            "frame review output",
        )
        _canonical("validate_reference_frame_review", validate_reference_frame_review, disk_review, mechanical)
        _verify_dir_identity(container, container_dev, container_ino, "analysis container")
        for path, (dev, ino, expected_bytes) in published.items():
            _verify_published(path, dev, ino, expected_bytes)
        succeeded = True
        return _receipt(
            mechanical,
            review,
            quality,
            mechanical_path,
            container,
            shot_count,
            frame_count,
            sidecar_identical and review_identical,
        )
    finally:
        if mechanical_fd >= 0:
            try:
                os.close(mechanical_fd)
            except OSError:
                pass
        if not succeeded:
            _cleanup(published, tmp_paths)


def commit_reference_frame_review(
    *,
    workspace_root: str | Path,
    run_root: str | Path,
    mechanical_analysis_path: str | Path,
    interpretations: list[dict[str, Any]],
    reviewer: str | None = None,
) -> dict[str, Any]:
    """Commit a strict frame review for a reference mechanical analysis.

    Parameters
    ----------
    workspace_root:
        Canonical workspace root; ``run_root`` must be strictly inside it.
    run_root:
        Fixed run root; ``mechanical_analysis_path`` must be canonically
        inside it.
    mechanical_analysis_path:
        Absolute path to the validated ``reference_mechanical_analysis``
        JSON artifact; outputs are written next to it.
    interpretations:
        Python list of per-shot rows covering every mechanical shot exactly
        once, in order (a JSON string is rejected).
    reviewer:
        Fixed to ``agent_visual_review``; any other value is rejected.

    Returns
    -------
    A closed receipt dict (review/quality sidecar path + SHA, mechanical and
    reference SHAs, shot/frame counts, ``audio_status``,
    ``understanding_status=visual_reviewed_strict``,
    ``next_action=reference_run_ready``).

    Raises
    ------
    ReferenceReviewCommitError
        Bounded safe error; never overwrites existing outputs, never leaves
        partial state, never leaks interpretation payloads or tracebacks.
    """
    if reviewer is None:
        reviewer = DEFAULT_REVIEWER
    if reviewer != DEFAULT_REVIEWER:
        _fail("reviewer is fixed to agent_visual_review for strict reference commits")
    if not isinstance(interpretations, list):
        _fail("interpretations must be provided as a Python list of shot rows (not a JSON string)")
    try:
        return _commit(workspace_root, run_root, mechanical_analysis_path, interpretations)
    except ReferenceReviewCommitError:
        raise
    except Exception as exc:  # bounded safety net for unexpected failures
        raise ReferenceReviewCommitError(f"reference frame review commit failed ({type(exc).__name__})") from None
