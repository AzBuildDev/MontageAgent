"""Bounded single-read JSON receipts and directory-anchored atomic publication."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import uuid


def _identity(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _no_links(path: Path) -> Path:
    path = path.absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("source color receipt must be a local regular file without symlinks")
    return path


def read_object_with_sha(path: Path, limit: int = 4 * 1024 * 1024) -> tuple[dict, str]:
    path = _no_links(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError("source color receipt must be a bounded local regular file")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if len(raw) > limit or _identity(before) != _identity(after) or _identity(after) != _identity(path.lstat()):
        raise ValueError("source color receipt changed during read")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate source color receipt key")
            result[key] = value
        return result
    def nonfinite(value):
        raise ValueError("nonfinite source color receipt value")
    value = json.loads(raw, object_pairs_hook=unique, parse_constant=nonfinite)
    if not isinstance(value, dict):
        raise ValueError("source color receipt must be an object")
    return value, hashlib.sha256(raw).hexdigest()


def publish_json(path: Path, value: dict) -> Path:
    path = _no_links(path)
    payload = (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
    if len(payload) > 4 * 1024 * 1024:
        raise ValueError("source color receipt exceeds size limit")
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = ".source-color-" + uuid.uuid4().hex + ".tmp"
    try:
        parent = os.fstat(descriptor)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=descriptor)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if (parent.st_dev, parent.st_ino) != (path.parent.stat().st_dev, path.parent.stat().st_ino):
            raise ValueError("source color receipt directory changed")
        try:
            target = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISREG(target.st_mode):
                raise ValueError("source color receipt target must be a regular file")
        except FileNotFoundError:
            pass
        # Names remain relative to the opened directory. Even a link inserted
        # after the check is replaced as an entry, never followed outside it.
        os.replace(temporary, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        try:
            os.unlink(temporary, dir_fd=descriptor)
        except FileNotFoundError:
            pass
        os.close(descriptor)
    return path
