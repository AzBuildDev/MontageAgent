"""Opt-in local file protocol; dispatch and existing approval gates belong to callers.

This module never imports Resolve, starts a worker, or interprets executable input.
Use one producer/consumer and one worker per newly created private session.
"""
from __future__ import annotations

import hashlib
import fcntl
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time


class QueueError(ValueError):
    pass


class DuplicateRequest(QueueError):
    pass


class SessionBlocked(QueueError):
    """An unknown outcome requires inspection; opening the session again cannot replay it."""


def _json_bytes(value):
    def check(item, depth=0):
        if depth > 64:
            raise QueueError("JSON nesting exceeds limit")
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise QueueError("JSON object keys must be strings")
            for child in item.values():
                check(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                check(child, depth + 1)
        elif item is not None and type(item) not in (str, int, float, bool):
            raise QueueError("value is not JSON")
    try:
        check(value)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise QueueError("invalid JSON value") from exc


def canonical_sha256(value):
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _decode(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise QueueError("duplicate JSON key")
            result[key] = value
        return result
    def constant(value):
        raise QueueError("non-finite JSON number")
    try:
        result = json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
        _json_bytes(result)
        return result
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise QueueError("invalid JSON document") from exc


def _token(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise QueueError("invalid " + label)
    return value


def _number(value):
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise QueueError("expected finite timestamp or duration")
    return value


def _context(value):
    if (not isinstance(value, dict) or set(value) != {"project_id", "timeline_id"}
            or any(not isinstance(item, str) or not item.strip() or len(item) > 256
                   or any(ord(char) < 32 or ord(char) == 127 for char in item)
                   for item in value.values())):
        raise QueueError("context requires exact nonempty project_id and timeline_id")
    return dict(value)


def _allowlist(value):
    if not isinstance(value, dict) or not value:
        raise QueueError("nonempty tool/action allowlist required")
    result = {}
    for tool, actions in value.items():
        if not isinstance(actions, (list, tuple, set, frozenset)) or not actions:
            raise QueueError("explicit actions required")
        for name in [tool, *actions]:
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", name):
                raise QueueError("invalid tool/action name")
        result[tool] = sorted(set(actions))
    return result


def _directory(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise QueueError("session directory must be absolute without traversal")
    try:
        descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise QueueError("inaccessible session directory") from exc
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except OSError as exc:
        os.close(descriptor)
        raise QueueError("symlink or inaccessible session directory") from exc


class FileQueue:
    """A private session. All operations are explicit; nothing starts on import."""

    @classmethod
    def create(cls, directory, *, allowlist, context, max_bytes=262144, max_ttl=120):
        path = Path(directory)
        if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
            raise QueueError("new absolute session directory required")
        if type(max_bytes) is not int or not 4096 <= max_bytes <= 16 * 1024 * 1024:
            raise QueueError("max_bytes must be between 4096 and 16777216")
        if _number(max_ttl) <= 0:
            raise QueueError("max_ttl must be positive")
        config = {"schema": "resolve-internal-session/v1", "session_id": secrets.token_hex(16),
                  "allowlist": _allowlist(allowlist), "context": _context(context),
                  "max_bytes": max_bytes, "max_ttl": max_ttl}
        parent = _directory(path.parent)
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent)
        except FileExistsError as exc:
            raise QueueError("session directory must be new") from exc
        except OSError as exc:
            raise QueueError("cannot create private session directory") from exc
        finally:
            os.close(parent)
        queue = cls._attach(path, config)
        try:
            queue._publish("session.json", config)
            return queue
        except Exception:
            queue.close()
            raise

    @classmethod
    def _attach(cls, directory, config=None):
        self = cls.__new__(cls)
        self.directory = Path(directory)
        self._fd = _directory(directory)
        metadata = os.fstat(self._fd)
        if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            self.close()
            raise QueueError("session directory must be owned by this user with mode 0700")
        self.max_bytes = 65536
        try:
            if config is None:
                config = self._read("session.json")
            if not isinstance(config, dict) or set(config) != {
                    "schema", "session_id", "allowlist", "context", "max_bytes", "max_ttl"}:
                raise QueueError("invalid session configuration")
            if config["schema"] != "resolve-internal-session/v1":
                raise QueueError("wrong session schema")
            self.session_id = _token(config["session_id"], "session id")
            self.allowlist = _allowlist(config["allowlist"])
            self.context = _context(config["context"])
            self.max_bytes = config["max_bytes"]
            self.max_ttl = _number(config["max_ttl"])
            if (type(self.max_bytes) is not int or not 4096 <= self.max_bytes <= 16 * 1024 * 1024
                    or self.max_ttl <= 0):
                raise QueueError("invalid session limits")
            self.session_sha256 = canonical_sha256(config)
            return self
        except Exception:
            self.close()
            raise

    @classmethod
    def open(cls, directory):
        return cls._attach(directory)

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def verify_session(self, expected_sha256=None):
        """Verify the immutable configuration and that its directory was not replaced."""
        if self._fd is None:
            raise QueueError("session is closed")
        current = _directory(self.directory)
        try:
            held, actual = os.fstat(self._fd), os.fstat(current)
            if ((held.st_dev, held.st_ino) != (actual.st_dev, actual.st_ino)
                    or actual.st_uid != os.getuid() or stat.S_IMODE(actual.st_mode) != 0o700):
                raise QueueError("session directory changed")
        finally:
            os.close(current)
        digest = canonical_sha256(self._read("session.json"))
        if digest != self.session_sha256 or (expected_sha256 is not None and digest != expected_sha256):
            raise QueueError("session configuration SHA changed")
        return digest

    def publish_host_record(self, kind, details):
        """Publish bounded startup/stop evidence; these records grant no approval."""
        self.verify_session()
        if kind not in {"started", "stopped", "cancelled", "closing"} or not isinstance(details, dict):
            raise QueueError("invalid host record")
        record = {"schema": "resolve-internal-host-record/v1", "session_id": self.session_id,
                  "kind": kind, "details": details}
        self._publish("host-" + kind + ".json", record)
        return _decode(_json_bytes(record))

    def get_host_record(self, kind):
        self.verify_session()
        if kind not in {"started", "stopped", "cancelled", "closing"}:
            raise QueueError("invalid host record kind")
        record = self._read("host-" + kind + ".json", optional=True)
        if record is not None and (not isinstance(record, dict)
                or set(record) != {"schema", "session_id", "kind", "details"}
                or record["schema"] != "resolve-internal-host-record/v1"
                or record["session_id"] != self.session_id or record["kind"] != kind
                or not isinstance(record["details"], dict)):
            raise QueueError("host record binding mismatch")
        return record

    def _read(self, name, *, optional=False):
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._fd)
        except FileNotFoundError:
            if optional:
                return None
            raise QueueError("missing queue record") from None
        except OSError as exc:
            raise QueueError("unsafe queue record") from exc
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > self.max_bytes):
                raise QueueError("unsafe or oversized queue record")
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                data = handle.read(self.max_bytes + 1)
            if len(data) > self.max_bytes:
                raise QueueError("oversized queue record")
            return _decode(data)
        finally:
            os.close(descriptor)

    def _publish(self, name, value):
        data = _json_bytes(value)
        if len(data) > self.max_bytes:
            raise QueueError("oversized queue record")
        temporary = ".tmp-" + secrets.token_hex(16)
        created = False
        descriptor = None
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=self._fd)
            created = True
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = None
                os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, name, src_dir_fd=self._fd, dst_dir_fd=self._fd,
                        follow_symlinks=False)
            except FileExistsError as exc:
                raise DuplicateRequest("queue record already exists") from exc
            os.fsync(self._fd)
        except OSError as exc:
            raise QueueError("queue publication failed; inspect session before retry") from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if created:
                os.unlink(temporary, dir_fd=self._fd)

    def _binding(self, request):
        return {key: request[key] for key in (
            "session_id", "request_id", "nonce", "request_sha256", "payload_sha256")}

    def _request(self, value):
        keys = {"schema", "session_id", "request_id", "nonce", "created_at", "expires_at",
                "payload", "payload_sha256", "request_sha256"}
        if not isinstance(value, dict) or set(value) != keys:
            raise QueueError("invalid request envelope")
        _token(value["request_id"], "request id")
        _token(value["nonce"], "request nonce")
        if value["schema"] != "resolve-internal-request/v1" or value["session_id"] != self.session_id:
            raise QueueError("request session mismatch")
        duration = _number(value["expires_at"]) - _number(value["created_at"])
        if duration <= 0 or duration > self.max_ttl:
            raise QueueError("request duration outside session limit")
        payload = value["payload"]
        if not isinstance(payload, dict) or set(payload) != {"tool", "action", "params", "context"}:
            raise QueueError("invalid request payload")
        if (not isinstance(payload["tool"], str) or not isinstance(payload["action"], str)
                or payload["action"] not in self.allowlist.get(payload["tool"], ())):
            raise QueueError("tool/action not allowed")
        if not isinstance(payload["params"], dict) or _context(payload["context"]) != self.context:
            raise QueueError("request context mismatch or invalid params")
        if value["payload_sha256"] != canonical_sha256(payload):
            raise QueueError("payload SHA mismatch")
        unsigned = {key: item for key, item in value.items() if key != "request_sha256"}
        if value["request_sha256"] != canonical_sha256(unsigned):
            raise QueueError("request SHA mismatch")
        return value

    def _bound_request(self, request):
        request = self._request(request)
        stored = self._request(self._read("request-" + request["request_id"] + ".json"))
        if stored != request:
            raise QueueError("request differs from published request")
        return stored

    @contextmanager
    def _admission_lock(self):
        # All producers and the final idle check lock the same immutable file.
        # No new lock artifact or session configuration rewrite is needed.
        self.verify_session()
        descriptor = os.open('session.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self._fd)
        try:
            before = os.fstat(descriptor)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or stat.S_IMODE(before.st_mode) != 0o600):
                raise QueueError('unsafe session admission lock')
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            current = os.stat('session.json', dir_fd=self._fd, follow_symlinks=False)
            if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
                raise QueueError('session admission file changed')
            self.verify_session()
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def seal_for_completed_handoff(self):
        """Atomically reject later submissions after the only in-flight finish."""
        with self._admission_lock():
            if self.get_host_record('closing') is not None:
                raise QueueError('session admission is already closing')
            names = os.listdir(self._fd)
            if len(names) > 4096:
                raise QueueError('session file count exceeds limit')
            active = []
            for name in names:
                if not name.startswith('request-'):
                    continue
                if not re.fullmatch(r'request-[0-9a-f]{32}\.json', name):
                    raise QueueError('invalid request filename')
                request = self._request(self._read(name))
                if name != 'request-' + request['request_id'] + '.json':
                    raise QueueError('request filename/id mismatch')
                response = self._response(request)
                if response is None:
                    active.append(request)
                elif response['status'] != 'ok':
                    raise QueueError('session contains unfinished or failed work')
            if (len(active) != 1 or active[0]['payload']['tool'] != 'openmontage_business'
                    or active[0]['payload']['action'] != 'finish_connection'
                    or self._started(active[0]) is None):
                raise QueueError('connection release cannot overtake pending or unknown work')
            self.publish_host_record('closing', {'request_id': active[0]['request_id'],
                'reason': 'completed_task_connection_finished'})
            return active[0]['request_id']

    def submit(self, tool, action, params, *, ttl=30, request_id=None, nonce=None, now=None):
        with self._admission_lock():
            if self.get_host_record('closing') is not None:
                raise QueueError('session is closing; no new request admitted')
            return self._submit(tool, action, params, ttl=ttl, request_id=request_id, nonce=nonce, now=now)

    def _submit(self, tool, action, params, *, ttl=30, request_id=None, nonce=None, now=None):
        self.verify_session()
        now = _number(time.time() if now is None else now)
        ttl = _number(ttl)
        request = {"schema": "resolve-internal-request/v1", "session_id": self.session_id,
                   "request_id": _token(secrets.token_hex(16) if request_id is None else request_id, "request id"),
                   "nonce": _token(secrets.token_hex(16) if nonce is None else nonce, "request nonce"),
                   "created_at": now, "expires_at": now + ttl,
                   "payload": {"tool": tool, "action": action, "params": params,
                               "context": dict(self.context)}}
        request["payload_sha256"] = canonical_sha256(request["payload"])
        request["request_sha256"] = canonical_sha256(request)
        request = self._request(_decode(_json_bytes(request)))
        self._publish("request-" + request["request_id"] + ".json", request)
        return request

    def _started(self, request):
        record = self._read("started-" + request["request_id"] + ".json", optional=True)
        if record is not None:
            if (not isinstance(record, dict) or set(record) != set(self._binding(request)) | {"started_at"}
                    or any(record[key] != value for key, value in self._binding(request).items())):
                raise QueueError("started record binding mismatch")
            _number(record["started_at"])
        return record

    def _response(self, request):
        response = self._read("response-" + request["request_id"] + ".json", optional=True)
        if response is not None:
            if (not isinstance(response, dict)
                    or set(response) != set(self._binding(request)) | {"schema", "status", "completed_at", "result", "error"}
                    or response["schema"] != "resolve-internal-response/v1"
                    or any(response[key] != value for key, value in self._binding(request).items())
                    or not isinstance(response["status"], str)
                    or response["status"] not in {"ok", "expired", "context_mismatch", "context_unverified", "unknown"}):
                raise QueueError("response binding or status mismatch")
            _number(response["completed_at"])
            if (response["status"] == "ok" and response["error"] is not None
                    or response["status"] != "ok" and (response["result"] is not None
                        or not isinstance(response["error"], str) or not response["error"]
                        or len(response["error"]) > 128)):
                raise QueueError("invalid response result/error")
        return response

    def _finish(self, request, status, now, result=None, error=None):
        if now >= request["expires_at"] and self._started(request) is not None:
            status, result, error = "unknown", None, "started_request_timed_out"
        response = {**self._binding(request), "schema": "resolve-internal-response/v1",
                    "status": status, "completed_at": now, "result": result, "error": error}
        try:
            self._publish("response-" + request["request_id"] + ".json", response)
        except DuplicateRequest:
            return self._response(request)
        return response

    def get_response(self, request, *, now=None):
        self.verify_session()
        request = self._bound_request(request)
        response = self._response(request)
        if response is not None:
            return response
        now = _number(time.time() if now is None else now)
        if now >= request["expires_at"]:
            started = self._started(request)
            return self._finish(request, "unknown" if started else "expired", now,
                                error="started_request_timed_out" if started else "request_expired_before_start")
        return None

    def claim_next(self, *, now=None):
        self.verify_session()
        now = _number(time.time() if now is None else now)
        names = []
        with os.scandir(self._fd) as entries:
            for index, entry in enumerate(entries):
                if index >= 4096:
                    raise QueueError("session file count exceeds limit")
                if entry.name.startswith("request-"):
                    if not re.fullmatch(r"request-[0-9a-f]{32}\.json", entry.name):
                        raise QueueError("invalid request filename")
                    names.append(entry.name)
        pending = []
        inflight = False
        for name in sorted(names):
            request = self._request(self._read(name))
            if name != "request-" + request["request_id"] + ".json":
                raise QueueError("request filename/id mismatch")
            response = self.get_response(request, now=now)
            if response is not None:
                if response["status"] == "unknown":
                    raise SessionBlocked("session has unknown outcome; inspect before any new session")
                continue
            if self._started(request) is not None:
                inflight = True
                continue
            if now < request["created_at"]:
                raise QueueError("request timestamp is in the future")
            pending.append(request)
        if inflight:
            return None
        for request in sorted(pending, key=lambda item: (item["created_at"], item["request_id"])):
            try:
                self._publish("started-" + request["request_id"] + ".json",
                              {**self._binding(request), "started_at": now})
            except DuplicateRequest:
                continue
            return request
        return None

    def complete(self, request, result, *, now=None):
        request = self._bound_request(request)
        if self._started(request) is None:
            raise QueueError("request was not started")
        response = self.get_response(request, now=now)
        if response is not None:
            return response
        now = _number(time.time() if now is None else now)
        try:
            return self._finish(request, "ok", now, result=result)
        except QueueError:
            return self._finish(request, "unknown", now, error="invalid_or_oversized_handler_result")

    def process_one(self, context_reader, handler, *, now=None):
        """Validate actual IDs once on entry, then call an existing approved business handler.

        ``now`` is a deterministic test hook; omit it in production so completion
        uses the actual wall clock. Exceptions after dispatch remain unknown.
        """
        self.verify_session()
        request = self.claim_next(now=now)
        if request is None:
            return None
        timestamp = lambda: _number(time.time() if now is None else now)
        try:
            actual = _context(context_reader())
        except Exception:
            return self._finish(request, "context_unverified", timestamp(), error="context_read_failed")
        if actual != self.context:
            return self._finish(request, "context_mismatch", timestamp(), error="actual_context_mismatch")
        if self.get_response(request, now=timestamp()) is not None:
            return self._response(request)
        payload = request["payload"]
        try:
            result = handler(payload["tool"], payload["action"], payload["params"])
        except Exception:
            return self._finish(request, "unknown", timestamp(), error="handler_raised_after_start")
        return self.complete(request, result, now=now)
