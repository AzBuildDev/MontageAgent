#!/usr/bin/env python3
"""Native Windows app facade for local video semantic analysis and retrieval.

The process speaks one UTF-8 JSON object per line over stdin/stdout.  It never
opens a socket and deliberately keeps the frozen analysis and retrieval logic
in the existing Python entry points instead of reimplementing it in the UI.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
import configparser
import contextlib
import hashlib
import json
import math
import os
import queue
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, IO, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    # Direct execution (`python scripts/native_video_desktop_bridge.py`) must
    # resolve the same `scripts.*` modules as `python -m` execution.
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.native_video_progress import (  # noqa: E402
    PROGRESS_ENV,
    PROGRESS_MARKER_PREFIX,
    parse_progress_marker,
    safe_progress_basename,
    validate_progress_payload,
)
from scripts.native_video_pipeline import (  # noqa: E402
    DEFAULT_REVIEW_MODE,
    LEGACY_REVIEW_MODE,
    MAX_SELECTION_MANIFEST_BYTES,
    MAX_SELECTION_RELATIVE_PATH_CHARS,
    REVIEW_MODES,
    SELECTION_MANIFEST_ARTIFACT,
    SELECTION_MANIFEST_SCHEMA_VERSION,
    media_selection_id,
    normalize_review_mode,
)
from scripts.native_video_retrieval_processor import (  # noqa: E402
    verify_local_model_bundle,
)
from scripts.native_video_retrieval_v2 import (  # noqa: E402
    RetrievalV2ContractError,
    load_retrieval_v2_contract,
    strict_json_loads as strict_v2_json_loads,
)


PROTOCOL = "native-video-app-ipc-1"
APP_VERSION = "1.1.0"
MAX_LINE_BYTES = 1024 * 1024
MAX_QUERY_CHARS = 4096
MAX_TOP_K = 100
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
MEDIA_EXTENSIONS = {".mp4", ".mov", ".mxf", ".m4v"}
MAX_MEDIA_COUNT = 10_000
MAX_MEDIA_FILE_NAME_CHARS = 255
MAX_MEDIA_METADATA_TEXT_CHARS = 128
MEDIA_PROBE_TIMEOUT_SECONDS = 8.0
MAX_MEDIA_PROBE_WORKERS = 4
MAX_CHILD_ERROR_SUMMARY_CHARS = 320


def _safe_child_error_summary(lines: Sequence[str]) -> str | None:
    """Return one bounded diagnostic line without forwarding raw child output."""

    indicators = (
        "error",
        "exception",
        "failed",
        "failure",
        "invalid data",
        "not found",
        "permission denied",
        "out of memory",
        "moov atom",
    )
    candidate: str | None = None
    for raw_line in lines:
        line = " ".join(raw_line.replace("\x00", " ").split())
        lowered = line.casefold()
        if (
            not line
            or line.startswith(PROGRESS_MARKER_PREFIX)
            or line == "Traceback (most recent call last):"
            or not any(indicator in lowered for indicator in indicators)
        ):
            continue
        candidate = line
    if candidate is None:
        return None

    # Keep a failing media basename useful while removing private directory names.
    media_path = re.compile(
        r"(?i)(?:[a-z]:[\\/]|\\\\)[^\r\n\"']*?[\\/]([^\\/\"']+\.(?:mp4|mov|mxf|m4v))"
    )
    candidate = media_path.sub(lambda match: match.group(1), candidate)
    candidate = re.sub(r'(?i)(["\'])?[a-z]:[\\/][^\s"\']+', "[本地路径]", candidate)
    candidate = re.sub(r'(?i)(["\'])?\\\\[^\s"\']+', "[本地路径]", candidate)
    if len(candidate) > MAX_CHILD_ERROR_SUMMARY_CHARS:
        candidate = candidate[: MAX_CHILD_ERROR_SUMMARY_CHARS - 1].rstrip() + "…"
    return candidate or None
EXPECTED_MODEL_FIELDS = (
    "model_id",
    "model_revision",
    "processor_sha256",
    "embedding_dim",
    "dtype",
    "pooling",
    "l2_normalized",
    "language_profile",
    "similarity",
)
_NATIVE_STDOUT_LOCK = threading.RLock()


class BridgeError(RuntimeError):
    """Stable, user-actionable error returned through the desktop protocol."""

    def __init__(
        self,
        code: str,
        message: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})


@dataclass(frozen=True)
class DesktopConfig:
    project_root: Path
    python_executable: Path
    database: Path
    contract: Path
    model_bundle_lock: Path
    expected_bundle_sha256: str
    device: str = "cuda"
    data_root: Path = Path(".")
    source_root_override: Path | None = None
    ffplay_executable: Path | None = None
    # Optional Hugging Face cache root.  When omitted, the analysis entry
    # point keeps its historical project-root\models default.  Keeping this
    # optional preserves existing INI files while allowing an installed app
    # to reuse an approved offline cache outside the source tree.
    model_cache_root: Path | None = None

    @classmethod
    def from_ini(cls, path: str | Path) -> "DesktopConfig":
        ini = _resolve_supplied_path(path, label="App 配置", must_exist=True)
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with ini.open("r", encoding="utf-8-sig") as handle:
                parser.read_file(handle)
        except (OSError, configparser.Error) as exc:
            raise BridgeError("config_invalid", f"无法读取 App 配置：{exc}") from exc
        if not parser.has_section("NativeVideoSemantic"):
            raise BridgeError("config_invalid", "配置缺少 [NativeVideoSemantic]。")
        section = parser["NativeVideoSemantic"]

        def required(name: str) -> str:
            value = os.path.expandvars(section.get(name, "").strip())
            if not value:
                raise BridgeError("config_invalid", f"配置缺少 {name}。")
            return value

        def optional_path(name: str) -> Path | None:
            value = os.path.expandvars(section.get(name, "").strip())
            return (
                _resolve_supplied_path(value, label=name, must_exist=True)
                if value
                else None
            )

        local_app_data = os.environ.get("LOCALAPPDATA")
        default_data_root = (
            Path(local_app_data) / "Native Video Semantic"
            if local_app_data
            else ini.parent / "app-data"
        )
        data_root_text = os.path.expandvars(section.get("DataRoot", "").strip())
        config = cls(
            project_root=_resolve_supplied_path(
                required("ProjectRoot"), label="ProjectRoot", must_exist=True
            ),
            python_executable=_resolve_supplied_path(
                required("PythonExe"), label="PythonExe", must_exist=True
            ),
            database=_resolve_supplied_path(
                required("Database"), label="Database", must_exist=True
            ),
            contract=_resolve_supplied_path(
                required("Contract"), label="Contract", must_exist=True
            ),
            model_bundle_lock=_resolve_supplied_path(
                required("ModelBundleLock"), label="ModelBundleLock", must_exist=True
            ),
            expected_bundle_sha256=required("ExpectedBundleSha256").lower(),
            device=section.get("Device", "cuda").strip() or "cuda",
            data_root=(
                _resolve_supplied_path(
                    data_root_text,
                    label="DataRoot",
                    must_exist=False,
                )
                if data_root_text
                else _resolve_supplied_path(
                    default_data_root,
                    label="DataRoot",
                    must_exist=False,
                )
            ),
            source_root_override=optional_path("SourceRootOverride"),
            ffplay_executable=optional_path("FFplayExe"),
            model_cache_root=optional_path("ModelCacheRoot"),
        )
        config.validate()
        return config

    def validate(self) -> None:
        try:
            if not os.path.samefile(self.project_root, PROJECT_ROOT):
                raise BridgeError(
                    "runtime_mismatch",
                    "ProjectRoot 与当前 App 后端代码不是同一运行目录。",
                )
            pinned_python = PROJECT_ROOT / ".venv" / "python.exe"
            if not os.path.samefile(self.python_executable, pinned_python):
                raise BridgeError(
                    "runtime_mismatch",
                    "PythonExe 必须是当前 App 锁定的 .venv\\python.exe。",
                )
        except OSError as exc:
            raise BridgeError("runtime_missing", "无法验证锁定的 App 运行时。") from exc
        required_files = {
            "Python": self.python_executable,
            "检索数据库": self.database,
            "检索合同": self.contract,
            "模型锁": self.model_bundle_lock,
            "分析入口": self.project_root / "scripts" / "analyze_videos.ps1",
            "v9 构建器": self.project_root
            / "scripts"
            / "build_native_video_editing_index.py",
            "检索构建器": self.project_root
            / "scripts"
            / "build_native_video_retrieval_production.py",
            "Retrieval v2 构建器": self.project_root
            / "scripts"
            / "build_native_video_retrieval_v2.py",
            "Retrieval v2 检索器": self.project_root
            / "scripts"
            / "search_native_video_retrieval_v2.py",
        }
        if not self.project_root.is_dir():
            raise BridgeError("runtime_missing", "项目运行目录不存在。")
        for label, candidate in required_files.items():
            if not candidate.is_file():
                raise BridgeError("runtime_missing", f"{label}不存在：{candidate}")
        if (
            len(self.expected_bundle_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in self.expected_bundle_sha256)
        ):
            raise BridgeError("config_invalid", "ExpectedBundleSha256 必须是 64 位 SHA-256。")
        _verify_configured_model_bundle(
            model_bundle_lock=self.model_bundle_lock,
            expected_bundle_sha256=self.expected_bundle_sha256,
            contract=self.contract,
        )
        if self.device not in {"cuda", "cpu", "mps"}:
            raise BridgeError("config_invalid", "Device 必须是 cuda、cpu 或 mps。")
        if self.source_root_override is not None and not self.source_root_override.is_dir():
            raise BridgeError("media_root_missing", "配置的原片目录不存在。")
        if self.model_cache_root is not None and not self.model_cache_root.is_dir():
            raise BridgeError("model_cache_missing", "配置的模型缓存根目录不存在。")


@dataclass(frozen=True)
class LibraryState:
    database: Path
    contract: Path
    source_root_override: Path | None = None
    generation_id: str | None = None


@dataclass(frozen=True)
class MediaSelectionEntry:
    path: Path
    relative_path: str
    selection_id: str
    fingerprint: tuple[int, int, int, int]


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _verify_configured_model_bundle(
    *,
    model_bundle_lock: Path,
    expected_bundle_sha256: str,
    contract: Path,
) -> None:
    """Fail startup unless the configured lock is a complete contract bundle.

    The retrieval encoder performs the same verification immediately before it
    loads the model.  Doing it while reading the desktop configuration catches
    an accidentally copied lock (whose parent contains no weights) before a
    user starts a long analysis run.  ``verify_local_model_bundle`` is the
    single authority for lock format, exact inventory, per-file hashes and
    immutable identity; this wrapper supplies the identity from the strict
    v2 or frozen v1 contract and translates the error to the bridge protocol.
    """

    try:
        try:
            contract_document = load_retrieval_v2_contract(contract)
        except RetrievalV2ContractError as v2_error:
            raw = _strict_json_bytes(contract.read_bytes(), label="检索合同")
            if raw.get("format") == "native-video-retrieval-contract-2":
                raise v2_error
            from scripts.native_video_retrieval_documents import (
                validate_retrieval_contract_document,
            )

            contract_document = validate_retrieval_contract_document(raw)
        model = contract_document["model"]
        model_id = str(model["model_id"])
        model_revision = str(model["model_revision"])
        processor_sha256 = str(model["processor_sha256"])
    except (BridgeError, KeyError, OSError, TypeError, ValueError) as exc:
        if isinstance(exc, BridgeError):
            raise
        raise BridgeError(
            "contract_mismatch",
            "检索合同身份、结构或哈希无效，无法验证模型 bundle。",
            {"reason": str(exc)[:320]},
        ) from exc

    try:
        verify_local_model_bundle(
            model_bundle_lock.parent,
            expected_model_id=model_id,
            expected_model_revision=model_revision,
            expected_processor_sha256=processor_sha256,
            expected_bundle_sha256=expected_bundle_sha256,
            lock_filename=model_bundle_lock.name,
        )
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise BridgeError(
            "model_bundle_invalid",
            "ModelBundleLock 未指向与检索合同身份一致的完整本地模型 bundle。",
            {"reason": str(exc)[:320]},
        ) from exc


def _enable_conda_runtime_dlls() -> list[Any]:
    """Keep a relocated locked Python able to load its approved Conda DLLs."""

    if os.name != "nt" or not os.environ.get("PYTHONHOME"):
        return []
    base = Path(sys.prefix)
    if not (base / "conda-meta").is_dir():
        return []
    return [
        os.add_dll_directory(str(directory))
        for directory in (base / "DLLs", base / "Library" / "bin")
        if directory.is_dir()
    ]


def _resolve_supplied_path(
    value: str | Path,
    *,
    label: str,
    must_exist: bool,
) -> Path:
    supplied = Path(value).expanduser()
    absolute = Path(os.path.abspath(str(supplied)))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if os.path.lexists(current) and _is_reparse_point(current):
            raise BridgeError("path_unsafe", f"{label}不能经过重解析点。")
    try:
        return absolute.resolve(strict=must_exist)
    except OSError as exc:
        raise BridgeError("path_missing", f"{label}不存在或不可访问。") from exc


def _ensure_safe_directory(path: Path, *, label: str) -> Path:
    absolute = Path(os.path.abspath(str(path.expanduser())))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if os.path.lexists(current):
            if _is_reparse_point(current) or not current.is_dir():
                raise BridgeError("path_unsafe", f"{label}包含不安全节点。")
        else:
            try:
                current.mkdir()
            except OSError as exc:
                raise BridgeError("path_unsafe", f"无法安全创建{label}。") from exc
    try:
        return absolute.resolve(strict=True)
    except OSError as exc:
        raise BridgeError("path_unsafe", f"{label}不可访问。") from exc


def _safe_app_directory(data_root: Path, *parts: str) -> Path:
    root = _ensure_safe_directory(data_root, label="App 数据目录")
    current = root
    for component in parts:
        if (
            not component
            or component in {".", ".."}
            or Path(component).name != component
        ):
            raise BridgeError("path_unsafe", "App 数据子目录名称无效。")
        candidate = current / component
        if os.path.lexists(candidate):
            if _is_reparse_point(candidate) or not candidate.is_dir():
                raise BridgeError("path_unsafe", "App 数据目录包含不安全节点。")
        else:
            try:
                candidate.mkdir()
            except OSError as exc:
                raise BridgeError("path_unsafe", "无法安全创建 App 数据目录。") from exc
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError) as exc:
            raise BridgeError("path_unsafe", "App 数据目录逃出了配置根目录。") from exc
        current = resolved
    return current


def _require_new_output_paths(*paths: Path) -> None:
    for path in paths:
        if os.path.lexists(path):
            raise BridgeError("output_collision", "分析输出路径已存在，已拒绝覆盖。")


def _strict_json_bytes(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        value = strict_v2_json_loads(raw, label=label)
    except (UnicodeDecodeError, json.JSONDecodeError, RetrievalV2ContractError, ValueError) as exc:
        raise BridgeError("artifact_invalid", f"{label}不是严格 UTF-8 JSON。") from exc
    if not isinstance(value, dict):
        raise BridgeError("artifact_invalid", f"{label}必须是 JSON 对象。")
    return value


@contextlib.contextmanager
def _library_stdout_to_stderr():
    """Keep Python and native-extension stdout away from the JSONL channel."""

    with _NATIVE_STDOUT_LOCK:
        original_stdout = sys.stdout
        saved_descriptor: int | None = None
        stdout_descriptor: int | None = None
        try:
            try:
                original_stdout.flush()
                sys.stderr.flush()
                stdout_descriptor = original_stdout.fileno()
                saved_descriptor = os.dup(stdout_descriptor)
                os.dup2(sys.stderr.fileno(), stdout_descriptor)
            except (AttributeError, OSError, ValueError):
                if saved_descriptor is not None:
                    os.close(saved_descriptor)
                    saved_descriptor = None
                stdout_descriptor = None
            with contextlib.redirect_stdout(sys.stderr):
                yield
        finally:
            if saved_descriptor is not None and stdout_descriptor is not None:
                try:
                    try:
                        sys.stderr.flush()
                    except (AttributeError, OSError, ValueError):
                        pass
                    os.dup2(saved_descriptor, stdout_descriptor)
                finally:
                    os.close(saved_descriptor)


def _json_value(raw: Any, *, label: str, default: Any) -> Any:
    if raw is None:
        return default
    try:
        value = strict_v2_json_loads(str(raw), label=f"数据库字段 {label}")
    except (json.JSONDecodeError, RetrievalV2ContractError, ValueError, TypeError) as exc:
        raise BridgeError("database_invalid", f"数据库字段 {label} 不是严格 JSON。") from exc
    return value


def _require_no_sidecars(database: Path) -> None:
    for suffix in SQLITE_SIDECARS:
        candidate = str(database) + suffix
        if os.path.lexists(candidate):
            raise BridgeError(
                "database_not_closed",
                f"检索数据库存在禁止的 SQLite sidecar：{candidate}",
            )


def _open_immutable(database: Path) -> sqlite3.Connection:
    if _is_reparse_point(database.expanduser()):
        raise BridgeError("database_invalid", "检索数据库不能是重解析点。")
    try:
        resolved = database.expanduser().resolve(strict=True)
    except OSError as exc:
        raise BridgeError("database_missing", "检索数据库不存在。") from exc
    if not resolved.is_file():
        raise BridgeError("database_missing", "检索数据库不是普通文件。")
    _require_no_sidecars(resolved)
    try:
        connection = sqlite3.connect(
            resolved.as_uri() + "?mode=ro&immutable=1",
            uri=True,
            timeout=5,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection
    except sqlite3.Error as exc:
        raise BridgeError("database_invalid", f"无法只读打开检索数据库：{exc}") from exc


def _is_reparse_point(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except OSError:
        # A permission failure or lookup race must never turn an unverified
        # path into an implicitly trusted ordinary path.
        return True
    attributes = getattr(metadata, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag) or path.is_symlink()


def _safe_media_path(root: Path, relative_path: str, *, require_exists: bool) -> Path:
    relative = Path(relative_path)
    if (
        not relative_path
        or relative.is_absolute()
        or bool(relative.drive)
        or ".." in relative.parts
    ):
        raise BridgeError("media_path_unsafe", "数据库中的原片相对路径不安全。")
    try:
        resolved_root = root.expanduser().resolve(strict=True)
        unresolved = resolved_root
        for component in relative.parts:
            unresolved = unresolved / component
            if os.path.lexists(unresolved) and _is_reparse_point(unresolved):
                raise BridgeError("media_path_unsafe", "原片路径经过了重解析点。")
        candidate = (resolved_root / relative).resolve(strict=require_exists)
        candidate.relative_to(resolved_root)
    except BridgeError:
        raise
    except (OSError, ValueError) as exc:
        raise BridgeError("media_offline", "原片不存在或已移出素材目录。") from exc
    if not resolved_root.is_dir():
        raise BridgeError("media_offline", "原片目录不可用。")
    if require_exists and not candidate.is_file():
        raise BridgeError("media_offline", "原片不存在或不是普通文件。")
    current = candidate
    while current != resolved_root:
        if _is_reparse_point(current):
            raise BridgeError("media_path_unsafe", "原片路径经过了重解析点。")
        current = current.parent
    return candidate


def _media_fingerprint(path: Path) -> tuple[int, int, int, int]:
    metadata = path.stat()
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        int(metadata.st_size),
        int(metadata.st_mtime_ns),
    )


def _unknown_media_probe() -> dict[str, Any]:
    return {
        "duration_seconds": None,
        "width": None,
        "height": None,
        "frame_rate": None,
        "codec_name": None,
        "pixel_format": None,
        "bit_rate": None,
        "probe_state": "metadata_unavailable",
    }


def _bounded_probe_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or len(normalized) > MAX_MEDIA_METADATA_TEXT_CHARS:
        return None
    return normalized


def _probe_float(value: Any, *, maximum: float) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or number > maximum:
        return None
    return round(number, 6)


def _probe_positive_int(value: Any, *, maximum: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number <= 0 or number > maximum:
        return None
    return number


def _probe_frame_rate(value: Any) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        numerator_text, denominator_text = value.split("/", 1)
        numerator = float(numerator_text)
        denominator = float(denominator_text)
        if not (
            math.isfinite(numerator)
            and math.isfinite(denominator)
            and numerator > 0
            and denominator > 0
        ):
            return None
        rate = numerator / denominator
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if not math.isfinite(rate) or rate <= 0 or rate > 1000:
        return None
    return round(rate, 6)


def probe_media_parameters(
    ffprobe_executable: Path | None,
    path: Path,
    *,
    timeout_seconds: float = MEDIA_PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Return bounded first-video-stream metadata; failures are per-file."""

    if ffprobe_executable is None or not ffprobe_executable.is_file():
        return _unknown_media_probe()
    if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
        raise ValueError("media probe timeout must be positive and finite")
    try:
        completed = subprocess.run(
            [
                str(ffprobe_executable),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height,pix_fmt,avg_frame_rate,r_frame_rate,bit_rate:format=duration,bit_rate",
                "-of",
                "json",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="strict",
            check=False,
            timeout=float(timeout_seconds),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, UnicodeError, subprocess.SubprocessError, ValueError):
        return _unknown_media_probe()
    if (
        completed.returncode != 0
        or not completed.stdout
        or len(completed.stdout) > MAX_LINE_BYTES
    ):
        return _unknown_media_probe()

    try:
        payload = strict_v2_json_loads(completed.stdout, label="ffprobe JSON")
        streams = payload.get("streams") if isinstance(payload, dict) else None
        stream = streams[0] if isinstance(streams, list) and streams else None
        format_value = payload.get("format") if isinstance(payload, dict) else None
        if not isinstance(stream, dict):
            return _unknown_media_probe()
        if not isinstance(format_value, dict):
            format_value = {}
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError):
        return _unknown_media_probe()

    frame_rate = _probe_frame_rate(stream.get("avg_frame_rate"))
    if frame_rate is None:
        frame_rate = _probe_frame_rate(stream.get("r_frame_rate"))
    bit_rate = _probe_positive_int(stream.get("bit_rate"), maximum=10**13)
    if bit_rate is None:
        bit_rate = _probe_positive_int(format_value.get("bit_rate"), maximum=10**13)
    duration_seconds = _probe_float(format_value.get("duration"), maximum=10**9)
    width = _probe_positive_int(stream.get("width"), maximum=131_072)
    height = _probe_positive_int(stream.get("height"), maximum=131_072)
    if duration_seconds is None or duration_seconds <= 0 or width is None or height is None:
        return _unknown_media_probe()
    return {
        "duration_seconds": duration_seconds,
        "width": width,
        "height": height,
        "frame_rate": frame_rate,
        "codec_name": _bounded_probe_text(stream.get("codec_name")),
        "pixel_format": _bounded_probe_text(stream.get("pix_fmt")),
        "bit_rate": bit_rate,
        "probe_state": "ready",
    }


def _contained_app_artifact(path_value: Any, data_root: Path, *, label: str) -> Path:
    if isinstance(path_value, str):
        raw_path = path_value
    elif isinstance(path_value, os.PathLike):
        raw_path = os.fspath(path_value)
    else:
        raw_path = None
    if not isinstance(raw_path, str) or not raw_path:
        raise BridgeError("library_invalid", f"活动素材库缺少 {label}。")
    root = data_root.expanduser().resolve(strict=True)
    supplied = Path(raw_path).expanduser()
    absolute = Path(os.path.abspath(str(supplied)))
    try:
        relative = absolute.relative_to(root)
    except ValueError as exc:
        raise BridgeError("library_invalid", f"活动素材库的 {label} 不在 App 数据目录内。") from exc
    probe = root
    for component in relative.parts:
        probe = probe / component
        if os.path.lexists(probe) and _is_reparse_point(probe):
            raise BridgeError("library_invalid", f"活动素材库的 {label} 经过重解析点。")
    try:
        resolved = absolute.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise BridgeError("library_invalid", f"活动素材库的 {label} 不可用。") from exc
    if not resolved.is_file():
        raise BridgeError("library_invalid", f"活动素材库的 {label} 不是普通文件。")
    if resolved.stat().st_nlink != 1:
        raise BridgeError("library_invalid", f"活动素材库的 {label} 不能是硬链接。")
    return resolved


def _format_timecode(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000.0)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"


NVIDIA_SMI_PATH = Path(r"C:\Windows\System32\nvidia-smi.exe")
GPU_TELEMETRY_FIELDS = (
    "available",
    "name",
    "utilization_percent",
    "memory_used_mb",
    "memory_total_mb",
    "temperature_c",
    "power_watts",
    "power_limit_watts",
)
SYSTEM_TELEMETRY_FIELDS = (
    "available",
    "cpu_percent",
    "memory_percent",
    "memory_used_mb",
    "memory_total_mb",
    "disk_read_mb_s",
    "disk_write_mb_s",
)


def _bounded_telemetry_number(
    value: Any,
    *,
    maximum: float,
) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or number > maximum:
        return None
    return round(number, 3)


def _unavailable_gpu_snapshot() -> dict[str, Any]:
    return {
        "available": False,
        "name": None,
        "utilization_percent": None,
        "memory_used_mb": None,
        "memory_total_mb": None,
        "temperature_c": None,
        "power_watts": None,
        "power_limit_watts": None,
    }


def _unavailable_system_snapshot() -> dict[str, Any]:
    return {
        "available": False,
        "cpu_percent": None,
        "memory_percent": None,
        "memory_used_mb": None,
        "memory_total_mb": None,
        "disk_read_mb_s": None,
        "disk_write_mb_s": None,
    }


def _normalize_gpu_snapshot(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, Mapping) or candidate.get("available") is not True:
        return _unavailable_gpu_snapshot()
    raw_name = candidate.get("name")
    name = str(raw_name) if isinstance(raw_name, str) else None
    if (
        name is None
        or not name
        or len(name) > 128
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
    ):
        return _unavailable_gpu_snapshot()
    normalized = {
        "available": True,
        "name": name,
        "utilization_percent": _bounded_telemetry_number(
            candidate.get("utilization_percent"), maximum=100.0
        ),
        "memory_used_mb": _bounded_telemetry_number(
            candidate.get("memory_used_mb"), maximum=10_000_000.0
        ),
        "memory_total_mb": _bounded_telemetry_number(
            candidate.get("memory_total_mb"), maximum=10_000_000.0
        ),
        "temperature_c": _bounded_telemetry_number(
            candidate.get("temperature_c"), maximum=200.0
        ),
        "power_watts": _bounded_telemetry_number(
            candidate.get("power_watts"), maximum=100_000.0
        ),
        "power_limit_watts": _bounded_telemetry_number(
            candidate.get("power_limit_watts"), maximum=100_000.0
        ),
    }
    if (
        normalized["utilization_percent"] is None
        or normalized["memory_used_mb"] is None
        or normalized["memory_total_mb"] is None
        or normalized["temperature_c"] is None
    ):
        return _unavailable_gpu_snapshot()
    return normalized


def _normalize_system_snapshot(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, Mapping) or candidate.get("available") is not True:
        return _unavailable_system_snapshot()
    normalized = {
        "available": True,
        "cpu_percent": _bounded_telemetry_number(
            candidate.get("cpu_percent"), maximum=100.0
        ),
        "memory_percent": _bounded_telemetry_number(
            candidate.get("memory_percent"), maximum=100.0
        ),
        "memory_used_mb": _bounded_telemetry_number(
            candidate.get("memory_used_mb"), maximum=100_000_000.0
        ),
        "memory_total_mb": _bounded_telemetry_number(
            candidate.get("memory_total_mb"), maximum=100_000_000.0
        ),
        "disk_read_mb_s": _bounded_telemetry_number(
            candidate.get("disk_read_mb_s"), maximum=100_000_000.0
        ),
        "disk_write_mb_s": _bounded_telemetry_number(
            candidate.get("disk_write_mb_s"), maximum=100_000_000.0
        ),
    }
    if (
        normalized["cpu_percent"] is None
        or normalized["memory_percent"] is None
        or normalized["memory_used_mb"] is None
        or normalized["memory_total_mb"] is None
    ):
        return _unavailable_system_snapshot()
    return normalized


def _gpu_snapshot() -> dict[str, Any]:
    """Read one bounded snapshot from the fixed Windows NVIDIA binary."""

    if not NVIDIA_SMI_PATH.is_file():
        return _unavailable_gpu_snapshot()
    try:
        completed = subprocess.run(
            [
                str(NVIDIA_SMI_PATH),
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,"
                "temperature.gpu,power.draw,power.limit",
                "--format=csv,noheader,nounits",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return _unavailable_gpu_snapshot()
        values = [item.strip() for item in completed.stdout.splitlines()[0].split(",")]
        if len(values) != 7:
            return _unavailable_gpu_snapshot()
        return _normalize_gpu_snapshot(
            {
                "available": True,
                "name": values[0],
                "utilization_percent": values[1],
                "memory_used_mb": values[2],
                "memory_total_mb": values[3],
                "temperature_c": values[4],
                "power_watts": values[5],
                "power_limit_watts": values[6],
            }
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return _unavailable_gpu_snapshot()


SystemIoState = tuple[float, int | None, int | None]


def _system_snapshot(
    previous: SystemIoState | None = None,
    *,
    now: float | None = None,
    psutil_module: Any = None,
) -> tuple[dict[str, Any], SystemIoState | None]:
    """Read CPU, memory and system-wide disk counters without blocking."""

    try:
        if psutil_module is None:
            import psutil as psutil_module  # type: ignore[no-redef]

        sampled_at = float(time.monotonic() if now is None else now)
        if not math.isfinite(sampled_at):
            raise ValueError("sample clock must be finite")
        cpu_percent = psutil_module.cpu_percent(interval=None)
        virtual_memory = psutil_module.virtual_memory()
        disk = psutil_module.disk_io_counters()
        read_bytes = int(disk.read_bytes) if disk is not None else None
        write_bytes = int(disk.write_bytes) if disk is not None else None
        state: SystemIoState = (sampled_at, read_bytes, write_bytes)
        read_rate = None
        write_rate = None
        if previous is not None and read_bytes is not None and write_bytes is not None:
            elapsed = sampled_at - float(previous[0])
            if elapsed > 0 and previous[1] is not None and previous[2] is not None:
                read_rate = max(0, read_bytes - int(previous[1])) / (1024 * 1024) / elapsed
                write_rate = max(0, write_bytes - int(previous[2])) / (1024 * 1024) / elapsed
        payload = _normalize_system_snapshot(
            {
                "available": True,
                "cpu_percent": cpu_percent,
                "memory_percent": virtual_memory.percent,
                "memory_used_mb": virtual_memory.used / (1024 * 1024),
                "memory_total_mb": virtual_memory.total / (1024 * 1024),
                "disk_read_mb_s": read_rate,
                "disk_write_mb_s": write_rate,
            }
        )
        return payload, state
    except Exception:
        return _unavailable_system_snapshot(), previous


class AnalysisProgressTracker:
    """Thread-safe stage progress and speed estimator driven by safe markers."""

    def __init__(
        self,
        operation_id: str,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.operation_id = operation_id
        self._clock = clock or time.monotonic
        self._started_at = float(self._clock())
        self._lock = threading.Lock()
        self._duration_totals: dict[tuple[str, str], tuple[float, int]] = {}
        self._sequence_state: dict[
            tuple[str, str], tuple[int, int, tuple[str | None, int | None]]
        ] = {}
        self._last_progress_key: tuple[str, str] | None = None
        self._latest: dict[str, Any] = {
            "operation_id": operation_id,
            "state": "running",
            "stage": None,
            "role": None,
            "completed": None,
            "total": None,
            "progress": None,
            "current_file": None,
            "chunk_index": None,
            "elapsed_seconds": 0.0,
            "last_unit_seconds": None,
            "average_unit_seconds": None,
            "units_per_minute": None,
            "eta_seconds": None,
            "video_completed": None,
            "video_total": None,
            "video_remaining": None,
        }

    def set_video_total(self, total: int) -> dict[str, Any]:
        if isinstance(total, bool) or not isinstance(total, int) or total < 1:
            raise ValueError("video total must be a positive integer")
        with self._lock:
            self._latest.update(video_completed=0, video_total=total, video_remaining=total)
            return copy.deepcopy(self._latest)

    def _sample_time(self, now: float | None) -> float:
        sampled = float(self._clock() if now is None else now)
        if not math.isfinite(sampled):
            raise ValueError("progress clock must be finite")
        return sampled

    def begin_stage(self, stage: str, *, now: float | None = None) -> dict[str, Any]:
        sampled = self._sample_time(now)
        with self._lock:
            self._latest.update(
                {
                    "stage": stage,
                    "role": None,
                    "completed": None,
                    "total": None,
                    "progress": None,
                    "current_file": None,
                    "chunk_index": None,
                    "elapsed_seconds": round(max(0.0, sampled - self._started_at), 3),
                    "last_unit_seconds": None,
                    "average_unit_seconds": None,
                    "units_per_minute": None,
                    "eta_seconds": None,
                }
            )
            return copy.deepcopy(self._latest)

    def update(
        self,
        marker: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        validated = validate_progress_payload(marker)
        sampled = self._sample_time(now)
        key = (validated["stage"], validated["role"])
        unit_seconds = validated["wall_time_ms"] / 1000.0
        with self._lock:
            identity = (validated["current_file"], validated["chunk_index"])
            previous = self._sequence_state.get(key)
            accepted = previous is None or validated["completed"] > previous[0]
            if previous is not None and validated["completed"] <= previous[0]:
                accepted = (
                    validated["completed"] == 1
                    and (
                        identity != previous[2]
                        or self._last_progress_key != key
                    )
                )
            if not accepted:
                result = copy.deepcopy(self._latest)
                result["elapsed_seconds"] = round(
                    max(0.0, sampled - self._started_at), 3
                )
                return result
            self._sequence_state[key] = (
                validated["completed"],
                validated["total"],
                identity,
            )
            self._last_progress_key = key
            total_duration, sample_count = self._duration_totals.get(key, (0.0, 0))
            total_duration += unit_seconds
            sample_count += 1
            self._duration_totals[key] = (total_duration, sample_count)
            average = total_duration / sample_count if sample_count else None
            units_per_minute = (
                60.0 / average if average is not None and average > 0 else None
            )
            eta = (
                max(0, validated["total"] - validated["completed"]) * average
                if average is not None
                else None
            )
            self._latest.update(
                {
                    "stage": validated["stage"],
                    "role": validated["role"],
                    "completed": validated["completed"],
                    "total": validated["total"],
                    "progress": validated["completed"] / validated["total"],
                    "current_file": validated["current_file"],
                    "chunk_index": validated["chunk_index"],
                    "elapsed_seconds": round(max(0.0, sampled - self._started_at), 3),
                    "last_unit_seconds": round(unit_seconds, 3),
                    "average_unit_seconds": (
                        round(average, 3) if average is not None else None
                    ),
                    "units_per_minute": (
                        round(units_per_minute, 3)
                        if units_per_minute is not None
                        else None
                    ),
                    "eta_seconds": round(eta, 3) if eta is not None else None,
                }
            )
            if validated["role"] == "video":
                self._latest.update(
                    video_completed=validated["completed"],
                    video_total=validated["total"],
                    video_remaining=validated["total"] - validated["completed"],
                )
            return copy.deepcopy(self._latest)

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        sampled = self._sample_time(now)
        with self._lock:
            result = copy.deepcopy(self._latest)
            result["elapsed_seconds"] = round(
                max(0.0, sampled - self._started_at), 3
            )
            return result


class AnalysisTelemetrySampler:
    """One bounded sampler thread for the lifetime of an analysis operation."""

    def __init__(
        self,
        operation_id: str,
        tracker: AnalysisProgressTracker,
        event_sink: Callable[[dict[str, Any]], None],
        *,
        interval_seconds: float = 1.0,
        snapshot_fn: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        interval = float(interval_seconds)
        if not math.isfinite(interval) or interval < 0.01 or interval > 60.0:
            raise ValueError("telemetry interval must be between 0.01 and 60 seconds")
        self.operation_id = operation_id
        self.tracker = tracker
        self.event_sink = event_sink
        self.interval_seconds = interval
        self.snapshot_fn = snapshot_fn
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._latest: dict[str, Any] | None = None
        self._system_state: SystemIoState | None = None

    def _hardware_snapshot(self) -> dict[str, Any]:
        if self.snapshot_fn is not None:
            try:
                supplied = self.snapshot_fn()
                return {
                    "gpu": _normalize_gpu_snapshot(supplied.get("gpu")),
                    "system": _normalize_system_snapshot(supplied.get("system")),
                }
            except Exception:
                return {
                    "gpu": _unavailable_gpu_snapshot(),
                    "system": _unavailable_system_snapshot(),
                }
        system, self._system_state = _system_snapshot(self._system_state)
        return {"gpu": _gpu_snapshot(), "system": system}

    def sample_once(self) -> dict[str, Any]:
        payload = self.tracker.snapshot()
        payload.update(self._hardware_snapshot())
        with self._lock:
            self._latest = copy.deepcopy(payload)
        try:
            self.event_sink(copy.deepcopy(payload))
        except Exception:
            pass
        return payload

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self.sample_once()
            if self._stop_event.wait(self.interval_seconds):
                break

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name=f"native-video-telemetry-{self.operation_id[:8]}",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 3.0) -> bool:
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
        return thread is None or not thread.is_alive()

    def is_alive(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def latest_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._latest)


class DesktopBridgeService:
    """Single-GPU-lane service behind the native UI."""

    def __init__(
        self,
        config: DesktopConfig,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        encoder_factory: Callable[..., Any] | None = None,
        search_function: Callable[..., dict[str, Any]] | None = None,
        library_validator: Callable[
            [sqlite3.Connection, Mapping[str, Any]], Any
        ]
        | None = None,
    ) -> None:
        self.config = config
        self._event_sink = event_sink or (lambda _event: None)
        self._encoder_factory = encoder_factory
        self._search_function = search_function
        self._library_validator = library_validator
        self._encoder: Any = None
        self._encoder_library_identity: tuple[str, str] | None = None
        self._gpu_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._analysis_thread: threading.Thread | None = None
        self._analysis_cancel = threading.Event()
        self._analysis_operation_id: str | None = None
        self._analysis_review_mode = DEFAULT_REVIEW_MODE
        self._analysis_tracker: AnalysisProgressTracker | None = None
        self._telemetry_sampler: AnalysisTelemetrySampler | None = None
        self._latest_telemetry: dict[str, Any] | None = None
        self._active_child: subprocess.Popen[str] | None = None
        self._instance_lock_handle: IO[bytes] | None = None
        self._closed = False
        _ensure_safe_directory(self.config.data_root, label="App 数据目录")
        self._acquire_instance_lock()
        try:
            self._library = self._load_active_library()
            # Fail closed at startup before the UI advertises a searchable library.
            self._inspect_library(self._library)
        except Exception:
            self._release_instance_lock()
            raise

    def set_event_sink(self, sink: Callable[[dict[str, Any]], None]) -> None:
        self._event_sink = sink

    def _acquire_instance_lock(self) -> None:
        lock_path = self.config.data_root / "bridge.lock"
        if os.path.lexists(lock_path) and _is_reparse_point(lock_path):
            raise BridgeError("path_unsafe", "App 进程锁不能是重解析点。")
        try:
            handle = lock_path.open("a+b")
            if os.fstat(handle.fileno()).st_nlink != 1:
                raise BridgeError("path_unsafe", "App 进程锁不能是硬链接。")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
                os.fsync(handle.fileno())
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BridgeError:
            if "handle" in locals():
                handle.close()
            raise
        except (OSError, IOError) as exc:
            if "handle" in locals():
                handle.close()
            raise BridgeError("app_already_running", "本地视频语义 App 已在运行。") from exc
        self._instance_lock_handle = handle

    def _release_instance_lock(self) -> None:
        handle = self._instance_lock_handle
        self._instance_lock_handle = None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except (OSError, IOError):
            pass
        finally:
            handle.close()

    def _load_active_library(self) -> LibraryState:
        state_file = self.config.data_root / "active-library.json"
        if not state_file.exists():
            return LibraryState(
                database=self.config.database,
                contract=self.config.contract,
                source_root_override=self.config.source_root_override,
            )
        if _is_reparse_point(state_file):
            raise BridgeError("library_invalid", "活动素材库指针不能是重解析点。")
        payload = _strict_json_bytes(state_file.read_bytes(), label="活动素材库指针")
        expected_keys = {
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
        }
        if set(payload) != expected_keys or not (
            payload.get("artifact") == "NATIVE_VIDEO_SEMANTIC_ACTIVE_LIBRARY"
            and payload.get("schema_version") == 1
            and isinstance(payload.get("generation_id"), str)
            and payload.get("generation_id")
        ):
            raise BridgeError("library_invalid", "活动素材库指针的身份或结构无效。")
        try:
            database = _contained_app_artifact(
                payload["database"], self.config.data_root, label="database"
            )
            contract = _contained_app_artifact(
                payload["contract"], self.config.data_root, label="contract"
            )
            override_value = payload.get("media_root")
            override = (
                Path(str(override_value)).expanduser().resolve(strict=True)
                if override_value
                else None
            )
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise BridgeError("library_invalid", "活动素材库指针无效。") from exc
        if override is None or not override.is_dir() or _is_reparse_point(override):
            raise BridgeError("library_invalid", "活动素材库的原片目录无效。")
        expected_sha = payload.get("database_sha256")
        if not isinstance(expected_sha, str) or _sha256_file(database) != expected_sha:
            raise BridgeError("library_changed", "活动检索数据库与已保存哈希不一致。")
        expected_contract_sha = payload.get("contract_file_sha256")
        if (
            not isinstance(expected_contract_sha, str)
            or _sha256_file(contract) != expected_contract_sha
        ):
            raise BridgeError("library_changed", "活动检索合同与已保存哈希不一致。")
        contract_document = _strict_json_bytes(contract.read_bytes(), label="检索合同")
        if not (
            contract_document.get("build_id") == payload.get("build_id")
            and isinstance(contract_document.get("model"), dict)
            and contract_document["model"].get("model_id") == payload.get("model_id")
        ):
            raise BridgeError("library_changed", "活动素材库指针与检索合同身份不一致。")
        return LibraryState(
            database=database,
            contract=contract,
            source_root_override=override,
            generation_id=(
                str(payload["generation_id"])
                if payload.get("generation_id") is not None
                else None
            ),
        )

    def _load_contract(self, library: LibraryState | None = None) -> dict[str, Any]:
        selected = library or self._library
        try:
            with _library_stdout_to_stderr():
                # The shared v2 loader is the actual v2 file boundary.  Try it
                # before the legacy discriminator so duplicate keys, nonfinite
                # values, UTF-8 errors, schema errors, and the content SHA all
                # follow the exact same path as CLI/builder/search.
                try:
                    return load_retrieval_v2_contract(selected.contract)
                except RetrievalV2ContractError as v2_error:
                    # A legacy v1 contract is still accepted by the frozen v1
                    # path.  Parse only after the shared v2 loader has had the
                    # first opportunity to classify and reject the artifact.
                    raw = _strict_json_bytes(
                        selected.contract.read_bytes(),
                        label="检索合同",
                    )
                    if raw.get("format") == "native-video-retrieval-contract-2":
                        raise v2_error
                from scripts.native_video_retrieval_documents import (
                    validate_retrieval_contract_document,
                )

                return validate_retrieval_contract_document(raw)
        except BridgeError as exc:
            # ``_strict_json_bytes`` uses the artifact-invalid code for its
            # generic JSON boundary.  A contract read is a narrower public
            # operation, so preserve the Bridge contract-mismatch API while
            # retaining the strict duplicate-key rejection as its cause.
            if exc.code == "artifact_invalid":
                raise BridgeError(
                    "contract_mismatch",
                    "检索合同身份、结构或哈希无效。",
                    {"reason": exc.message[:320]},
                ) from exc
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise BridgeError("contract_mismatch", "检索合同身份、结构或哈希无效。") from exc

    def _inspect_library(self, library: LibraryState | None = None) -> dict[str, Any]:
        selected = library or self._library
        contract = self._load_contract(selected)
        model = contract["model"]
        before_size = selected.database.stat().st_size
        before_sha = _sha256_file(selected.database)
        connection = _open_immutable(selected.database)
        try:
            integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            foreign_key_errors = len(connection.execute("PRAGMA foreign_key_check").fetchall())
            if integrity != "ok" or foreign_key_errors:
                raise BridgeError("database_invalid", "检索数据库完整性检查失败。")
            validator = self._library_validator
            if validator is None:
                with _library_stdout_to_stderr():
                    if contract.get("format") == "native-video-retrieval-contract-2":
                        from scripts.search_native_video_retrieval_v2 import (
                            _v2_build_and_model,
                        )

                        _v2_build_and_model(connection, contract)
                    else:
                        from scripts.search_native_video_retrieval import (
                            _accepted_build_and_model,
                        )

                        _accepted_build_and_model(connection, contract)
            else:
                validator(connection, contract)
            segment_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM native_video_segment_embeddings
                    WHERE build_id=? AND model_key=?
                    """,
                    (contract["build_id"], model["model_key"]),
                ).fetchone()[0]
            )
            video_count = int(
                connection.execute(
                    """
                    SELECT COUNT(DISTINCT a.relative_path)
                    FROM native_video_segment_embeddings e
                    JOIN native_video_attempts a ON a.attempt_id=e.attempt_id
                    WHERE e.build_id=? AND e.model_key=?
                    """,
                    (contract["build_id"], model["model_key"]),
                ).fetchone()[0]
            )
            status_rows = connection.execute(
                """
                SELECT i.semantic_status,i.editing_status,
                       COUNT(DISTINCT i.clip_id) AS clip_count,
                       COUNT(s.segment_index) AS segment_count
                FROM native_video_editing_indexes i
                LEFT JOIN native_video_editing_segments s
                  ON s.clip_id=i.clip_id AND s.attempt_id=i.attempt_id
                WHERE i.is_current=1
                GROUP BY i.semantic_status,i.editing_status
                """
            ).fetchall()
            status_counts = {
                "machine_reviewed_clip_count": 0,
                "needs_review_clip_count": 0,
                "rejected_machine_conflict_clip_count": 0,
                "unverified_clip_count": 0,
                "verified_clip_count": 0,
                "index_ready_clip_count": 0,
                "index_limited_clip_count": 0,
                "technical_failure_clip_count": 0,
                "index_ready_segment_count": 0,
                "index_limited_segment_count": 0,
                "technical_failure_segment_count": 0,
            }
            for status_row in status_rows:
                status_counts[f"{status_row['semantic_status']}_clip_count"] += int(
                    status_row["clip_count"]
                )
                status_counts[f"{status_row['editing_status']}_clip_count"] += int(
                    status_row["clip_count"]
                )
                status_counts[f"{status_row['editing_status']}_segment_count"] += int(
                    status_row["segment_count"]
                )
            roots = [
                str(row[0])
                for row in connection.execute(
                    """
                    SELECT DISTINCT sr.host_root_path
                    FROM native_video_segment_embeddings e
                    JOIN native_video_attempts a ON a.attempt_id=e.attempt_id
                    JOIN source_roots sr ON sr.source_root_id=a.source_root_id
                    WHERE e.build_id=? AND e.model_key=?
                    ORDER BY sr.host_root_path
                    """,
                    (contract["build_id"], model["model_key"]),
                )
            ]
        except BridgeError:
            raise
        except sqlite3.Error as exc:
            raise BridgeError("database_invalid", f"检索数据库结构无效：{exc}") from exc
        except Exception as exc:
            raise BridgeError(
                "build_not_accepted",
                "检索数据库未通过冻结的 accepted production 门禁。",
                {"type": type(exc).__name__},
            ) from exc
        finally:
            connection.close()
        _require_no_sidecars(selected.database)
        after_size = selected.database.stat().st_size
        after_sha = _sha256_file(selected.database)
        if (before_size, before_sha) != (after_size, after_sha):
            raise BridgeError("database_changed", "只读检查改变了检索数据库。")
        media_root = (
            str(selected.source_root_override)
            if selected.source_root_override is not None
            else roots[0]
            if len(roots) == 1
            else None
        )
        return {
            "state": "ready",
            "retrieval_format": str(contract.get("format", "native-video-retrieval-contract-1")),
            "review_mode": (
                str(contract["review_mode"])
                if isinstance(contract.get("review_mode"), str)
                else None
            ),
            "index_status": (
                str(contract.get("capabilities", {}).get("index_status"))
                if isinstance(contract.get("capabilities"), dict)
                and contract["capabilities"].get("index_status") is not None
                else "index_ready"
            ),
            "auto_edit": (
                bool(contract["capabilities"].get("auto_edit"))
                if isinstance(contract.get("capabilities"), dict)
                and "auto_edit" in contract["capabilities"]
                else True
            ),
            "candidate_search": True,
            "frozen_retrieval_v1_compatible": bool(
                contract.get("capabilities", {}).get(
                    "frozen_retrieval_v1_compatible", True
                )
            ),
            "media_root": media_root,
            "video_count": video_count,
            "segment_count": segment_count,
            "database_sha256": before_sha,
            "build_id": str(contract["build_id"]),
            "model_id": str(model["model_id"]),
            "model_revision": str(model["model_revision"]),
            "language_profile": str(model["language_profile"]),
            "generation_id": selected.generation_id,
            **status_counts,
        }

    def hello(self) -> dict[str, Any]:
        with self._state_lock:
            analysis_running = self._analysis_thread is not None and self._analysis_thread.is_alive()
            operation_id = self._analysis_operation_id
            telemetry = copy.deepcopy(self._latest_telemetry)
        return {
            "app_version": APP_VERSION,
            "offline": True,
            "library": self._inspect_library(),
            "analysis": {
                "running": analysis_running,
                "operation_id": operation_id,
                "telemetry": telemetry,
            },
            "capabilities": {
                "local_video_analysis": True,
                "semantic_search": True,
                "original_media_playback": True,
                "network": False,
            },
        }

    def _close_encoder(self) -> None:
        encoder = self._encoder
        self._encoder = None
        self._encoder_library_identity = None
        if encoder is not None:
            close = getattr(encoder, "close", None)
            if callable(close):
                try:
                    with _library_stdout_to_stderr():
                        close()
                except Exception as exc:
                    raise BridgeError(
                        "encoder_close_failed",
                        "无法安全释放本地检索模型。",
                        {"type": type(exc).__name__},
                    ) from exc

    def _get_encoder(self, contract: Mapping[str, Any]) -> Any:
        identity = (str(contract["build_id"]), str(contract["model"]["model_key"]))
        if self._encoder is not None and self._encoder_library_identity == identity:
            return self._encoder
        self._close_encoder()
        factory = self._encoder_factory
        if factory is None:
            with _library_stdout_to_stderr():
                from scripts.native_video_retrieval_encoder import (
                    LocalTransformersVisionTextEncoder,
                )

            factory = LocalTransformersVisionTextEncoder.from_bundle_lock
        expected_model = {
            field: contract["model"][field] for field in EXPECTED_MODEL_FIELDS
        }
        dll_handles = _enable_conda_runtime_dlls()
        try:
            with _library_stdout_to_stderr():
                encoder = factory(
                    self.config.model_bundle_lock,
                    device=self.config.device,
                    dtype=None,
                    expected_model_contract=expected_model,
                    expected_bundle_sha256=self.config.expected_bundle_sha256,
                )
        finally:
            for handle in dll_handles:
                handle.close()
        self._encoder = encoder
        self._encoder_library_identity = identity
        return encoder

    def search(self, query_text: str, top_k: int = 10) -> dict[str, Any]:
        if not isinstance(query_text, str):
            raise BridgeError("query_invalid", "查询必须是文本。")
        query = query_text.strip()
        if not query:
            raise BridgeError("query_empty", "请输入要查找的画面。")
        if len(query) > MAX_QUERY_CHARS:
            raise BridgeError("query_too_long", "查询文本过长，请缩短后重试。")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= MAX_TOP_K:
            raise BridgeError("top_k_invalid", f"top_k 必须在 1 到 {MAX_TOP_K} 之间。")
        with self._state_lock:
            if self._analysis_thread is not None and self._analysis_thread.is_alive():
                raise BridgeError("analysis_running", "分析运行时暂不能搜索。")
            library = self._library
        with self._gpu_lock:
            contract = self._load_contract(library)
            encoder = self._get_encoder(contract)
            search_function = self._search_function
            if search_function is None:
                with _library_stdout_to_stderr():
                    if contract.get("format") == "native-video-retrieval-contract-2":
                        from scripts.search_native_video_retrieval_v2 import (
                            search_retrieval_v2_index_readonly,
                        )

                        search_function = search_retrieval_v2_index_readonly
                    else:
                        from scripts.search_native_video_retrieval import (
                            search_retrieval_index_readonly,
                        )

                        search_function = search_retrieval_index_readonly
            with _library_stdout_to_stderr():
                core = search_function(
                    library.database,
                    contract=library.contract,
                    encoder=encoder,
                    query=query,
                    top_k=top_k,
                )
            enriched = self._hydrate_results(library, core, contract=contract)
        return {
            "build_id": core["build_id"],
            "model_key": core["model_key"],
            "database_sha256_before": core["database_sha256_before"],
            "database_sha256_after": core["database_sha256_after"],
            "result_count": len(enriched),
            "results": enriched,
        }

    def _hydrate_results(
        self,
        library: LibraryState,
        core: Mapping[str, Any],
        *,
        contract: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        results = core.get("results")
        if not isinstance(results, list):
            raise BridgeError("search_invalid", "冻结检索函数返回了无效结果。")
        before_size = library.database.stat().st_size
        before_sha = _sha256_file(library.database)
        connection = _open_immutable(library.database)
        hydrated: list[dict[str, Any]] = []
        v2_segment_states: dict[tuple[str, str, int], Mapping[str, Any]] = {}
        if contract is not None and contract.get("format") == "native-video-retrieval-contract-2":
            coverage = contract.get("coverage")
            segments = coverage.get("segments") if isinstance(coverage, Mapping) else None
            if not isinstance(segments, list):
                raise BridgeError("contract_mismatch", "v2 检索合同缺少片段状态覆盖。")
            for segment in segments:
                if not isinstance(segment, Mapping):
                    raise BridgeError("contract_mismatch", "v2 片段状态覆盖无效。")
                key = (
                    str(segment.get("clip_id", "")),
                    str(segment.get("attempt_id", "")),
                    int(segment.get("segment_index", -1)),
                )
                if key in v2_segment_states:
                    raise BridgeError("contract_mismatch", "v2 片段状态覆盖存在重复身份。")
                v2_segment_states[key] = segment
        try:
            for expected_rank, result in enumerate(results, start=1):
                if not isinstance(result, dict) or int(result.get("rank", -1)) != expected_rank:
                    raise BridgeError("search_invalid", "检索排序身份无效。")
                identity = (
                    str(result.get("clip_id", "")),
                    str(result.get("attempt_id", "")),
                    int(result.get("segment_index", -1)),
                )
                rows = connection.execute(
                    """
                    SELECT
                        e.clip_id,e.attempt_id,e.segment_index,e.source_sha256,
                        a.relative_path,a.source_root_id,a.source_size,a.source_duration,
                        sr.host_root_path,
                        s.start_seconds,s.end_seconds,s.stable_facts_json,
                        s.candidate_facts_json,s.disputed_facts_json,s.motion_json,
                        s.lighting_json,s.quality_json,s.editor_tags_json,
                        s.provenance_json,
                        i.semantic_status,i.editing_status,
                        r.final_report_json
                    FROM native_video_segment_embeddings e
                    JOIN native_video_editing_segments s
                      ON s.clip_id=e.clip_id AND s.attempt_id=e.attempt_id
                     AND s.segment_index=e.segment_index
                    JOIN native_video_editing_indexes i
                      ON i.clip_id=e.clip_id AND i.attempt_id=e.attempt_id
                     AND i.is_current=1 AND i.editing_status!='technical_failure'
                    JOIN native_video_attempts a ON a.attempt_id=e.attempt_id
                    JOIN source_roots sr ON sr.source_root_id=a.source_root_id
                    JOIN native_video_reports r
                      ON r.clip_id=e.clip_id AND r.attempt_id=e.attempt_id
                     AND r.is_current=1
                    WHERE e.clip_id=? AND e.attempt_id=? AND e.segment_index=?
                      AND e.build_id=? AND e.model_key=?
                    """,
                    (*identity, str(core["build_id"]), str(core["model_key"])),
                ).fetchall()
                if len(rows) != 1:
                    raise BridgeError("search_identity_mismatch", "检索结果无法唯一映射到当前原片片段。")
                row = rows[0]
                report = _json_value(row["final_report_json"], label="final_report_json", default={})
                tags = _json_value(row["editor_tags_json"], label="editor_tags_json", default=[])
                stable = _json_value(row["stable_facts_json"], label="stable_facts_json", default=[])
                candidate = _json_value(row["candidate_facts_json"], label="candidate_facts_json", default=[])
                disputed = _json_value(row["disputed_facts_json"], label="disputed_facts_json", default=[])
                motion = _json_value(row["motion_json"], label="motion_json", default={})
                lighting = _json_value(row["lighting_json"], label="lighting_json", default={})
                quality = _json_value(row["quality_json"], label="quality_json", default={})
                provenance = _json_value(row["provenance_json"], label="provenance_json", default={})
                if not isinstance(report, dict) or not isinstance(provenance, dict):
                    raise BridgeError("database_invalid", "片段语义必须是 JSON 对象。")
                if not isinstance(tags, list):
                    raise BridgeError("database_invalid", "editor_tags_json 必须是数组。")
                root = library.source_root_override or Path(str(row["host_root_path"]))
                media_state = "ready"
                try:
                    path = _safe_media_path(root, str(row["relative_path"]), require_exists=True)
                    if path.stat().st_size != int(row["source_size"]):
                        media_state = "changed"
                except BridgeError as exc:
                    media_state = "offline" if exc.code == "media_offline" else "unsafe"
                start = float(row["start_seconds"])
                end = float(row["end_seconds"])
                chunk_id = provenance.get("chunk_id")
                if not isinstance(chunk_id, str) or not chunk_id:
                    raise BridgeError("database_invalid", "editing segment provenance chunk_id is invalid")
                adjudicator_row = connection.execute(
                    """
                    SELECT run.parsed_output_json
                    FROM native_video_chunks chunk
                    JOIN native_video_runs run ON run.run_id=chunk.adjudicator_run_id
                    WHERE chunk.chunk_id=? AND chunk.attempt_id=?
                      AND run.role='adjudicator' AND run.status='parsed'
                    """,
                    (chunk_id, identity[1]),
                ).fetchone()
                candidate_report = (
                    _json_value(
                        adjudicator_row["parsed_output_json"],
                        label="adjudicator parsed_output_json",
                        default={},
                    )
                    if adjudicator_row is not None
                    else {}
                )
                conflicts = [
                    dict(item)
                    for item in connection.execute(
                        """
                        SELECT kind,field,detail
                        FROM native_video_conflicts
                        WHERE attempt_id=? AND chunk_id=?
                        ORDER BY conflict_index
                        """,
                        (identity[1], chunk_id),
                    )
                ]
                segment_state = v2_segment_states.get(identity)
                if v2_segment_states and segment_state is None:
                    raise BridgeError("contract_mismatch", "检索结果不在 v2 片段状态覆盖中。")
                semantic_status = str(
                    segment_state["semantic_status"]
                    if segment_state is not None
                    else row["semantic_status"]
                )
                editing_status = str(
                    segment_state["editing_status"]
                    if segment_state is not None
                    else row["editing_status"]
                )
                adjudication_reasons = (
                    [str(value) for value in segment_state["adjudication_reasons"]]
                    if segment_state is not None
                    else []
                )
                auto_edit_eligible = bool(
                    segment_state["auto_edit_eligible"]
                    if segment_state is not None
                    else editing_status == "index_ready"
                )
                valid_status_pair = (
                    semantic_status == "rejected_machine_conflict"
                    and editing_status == "index_limited"
                    or semantic_status == "unverified"
                    and editing_status == "index_limited"
                    or semantic_status == "needs_review"
                    and editing_status == "index_limited"
                    or (
                        semantic_status == "machine_reviewed"
                        and editing_status in {"index_ready", "index_limited"}
                    )
                )
                if not valid_status_pair:
                    raise BridgeError("database_invalid", "semantic/editing status pair is inconsistent")
                stable_description = "; ".join(
                    f"{fact.get('field')}={fact.get('value')}"
                    for fact in sorted(
                        (fact for fact in stable if isinstance(fact, dict)),
                        key=lambda value: (
                            str(value.get("field", "")),
                            json.dumps(value.get("value"), ensure_ascii=False, sort_keys=True),
                        ),
                    )
                ) or "No independently stable semantic facts."
                candidate_description = (
                    str(candidate_report.get("summary") or "")
                    if isinstance(candidate_report, dict)
                    else ""
                )
                hydrated.append(
                    {
                        "rank": expected_rank,
                        "similarity": float(result["similarity"]),
                        "clip_id": identity[0],
                        "attempt_id": identity[1],
                        "segment_index": identity[2],
                        "relative_path": str(row["relative_path"]),
                        "file_name": Path(str(row["relative_path"])).name,
                        "start_seconds": start,
                        "end_seconds": end,
                        "time_range": f"{_format_timecode(start)} – {_format_timecode(end)}",
                        "source_duration": float(row["source_duration"]),
                        "description": stable_description,
                        "candidate_description": candidate_description,
                        "summary": stable_description,
                        "subjects": [],
                        "actions": [],
                        "tags": [str(value) for value in tags],
                        "stable_facts": stable,
                        "candidate_facts": candidate,
                        "disputed_facts": disputed,
                        "motion": motion,
                        "lighting": lighting,
                        "quality": quality,
                        "semantic_status": semantic_status,
                        "editing_status": editing_status,
                        "adjudication_reasons": adjudication_reasons,
                        "auto_edit_eligible": auto_edit_eligible,
                        "conflicts": conflicts,
                        "media_state": media_state,
                    }
                )
        except sqlite3.Error as exc:
            raise BridgeError("database_invalid", f"结果补全查询失败：{exc}") from exc
        finally:
            connection.close()
        _require_no_sidecars(library.database)
        after_size = library.database.stat().st_size
        after_sha = _sha256_file(library.database)
        if (before_size, before_sha) != (after_size, after_sha):
            raise BridgeError("database_changed", "结果补全改变了检索数据库。")
        return hydrated

    def resolve_media(self, params: Mapping[str, Any]) -> dict[str, Any]:
        try:
            identity = (
                str(params["clip_id"]),
                str(params["attempt_id"]),
                int(params["segment_index"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BridgeError("identity_invalid", "片段身份不完整。") from exc
        with self._state_lock:
            library = self._library
        contract = self._load_contract(library)
        before_size = library.database.stat().st_size
        before_sha = _sha256_file(library.database)
        connection = _open_immutable(library.database)
        try:
            rows = connection.execute(
                """
                SELECT a.relative_path,a.source_size,a.source_sha256,sr.host_root_path,
                       s.start_seconds,s.end_seconds
                FROM native_video_segment_embeddings e
                JOIN native_video_editing_segments s
                  ON s.clip_id=e.clip_id AND s.attempt_id=e.attempt_id
                 AND s.segment_index=e.segment_index
                JOIN native_video_editing_indexes i
                  ON i.clip_id=e.clip_id AND i.attempt_id=e.attempt_id
                 AND i.is_current=1 AND i.editing_status!='technical_failure'
                JOIN native_video_attempts a ON a.attempt_id=e.attempt_id
                JOIN source_roots sr ON sr.source_root_id=a.source_root_id
                WHERE e.clip_id=? AND e.attempt_id=? AND e.segment_index=?
                  AND e.build_id=? AND e.model_key=?
                """,
                (*identity, contract["build_id"], contract["model"]["model_key"]),
            ).fetchall()
        except sqlite3.Error as exc:
            raise BridgeError("database_invalid", f"无法定位原片：{exc}") from exc
        finally:
            connection.close()
        _require_no_sidecars(library.database)
        if (
            library.database.stat().st_size != before_size
            or _sha256_file(library.database) != before_sha
        ):
            raise BridgeError("database_changed", "原片定位改变了检索数据库。")
        if len(rows) != 1:
            raise BridgeError("identity_invalid", "片段身份不属于当前 accepted 素材库。")
        row = rows[0]
        root = library.source_root_override or Path(str(row["host_root_path"]))
        path = _safe_media_path(root, str(row["relative_path"]), require_exists=True)
        if path.stat().st_size != int(row["source_size"]):
            raise BridgeError("media_changed", "原片大小已变化，请重新分析。")
        if _sha256_file(path) != str(row["source_sha256"]):
            raise BridgeError("media_changed", "原片内容已变化，请重新分析。")
        return {
            "path": str(path),
            "start_seconds": float(row["start_seconds"]),
            "end_seconds": float(row["end_seconds"]),
            "time_range": (
                f"{_format_timecode(float(row['start_seconds']))} – "
                f"{_format_timecode(float(row['end_seconds']))}"
            ),
        }

    def _emit_telemetry_payload(self, payload: dict[str, Any]) -> None:
        operation_id = str(payload.get("operation_id") or "")
        if not operation_id:
            return
        with self._state_lock:
            sampler = self._telemetry_sampler
            if sampler is None or sampler.operation_id != operation_id or self._closed:
                return
            self._latest_telemetry = copy.deepcopy(payload)
            sink = self._event_sink
        sink(
            {
                "protocol": PROTOCOL,
                "type": "event",
                "event": "analysis.telemetry",
                "data": payload,
            }
        )

    def _start_analysis_telemetry(self, operation_id: str) -> None:
        with self._state_lock:
            tracker = self._analysis_tracker
            if tracker is None or tracker.operation_id != operation_id:
                tracker = AnalysisProgressTracker(operation_id)
                self._analysis_tracker = tracker
            tracker.begin_stage("semantic_analysis")
            existing = self._telemetry_sampler
            if existing is not None and existing.operation_id == operation_id:
                return
            sampler = AnalysisTelemetrySampler(
                operation_id,
                tracker,
                self._emit_telemetry_payload,
            )
            self._telemetry_sampler = sampler
        try:
            sampler.start()
        except Exception:
            with self._state_lock:
                if self._telemetry_sampler is sampler:
                    self._telemetry_sampler = None

    def _stop_analysis_telemetry(self, operation_id: str | None) -> bool:
        with self._state_lock:
            sampler = self._telemetry_sampler
            if sampler is None or (
                operation_id is not None and sampler.operation_id != operation_id
            ):
                return True
        try:
            stopped = sampler.stop(timeout=3.0)
        except Exception:
            stopped = False
        latest = sampler.latest_snapshot()
        with self._state_lock:
            if latest is not None:
                self._latest_telemetry = latest
            if self._telemetry_sampler is sampler and stopped:
                self._telemetry_sampler = None
        return stopped

    def _emit_analysis(
        self,
        event_name: str,
        *,
        operation_id: str,
        stage: str,
        state: str,
        message: str,
        completed: int | None = None,
        total: int | None = None,
        progress: float | None = None,
        current_file: str | None = None,
        role: str | None = None,
        chunk_index: int | None = None,
        elapsed_seconds: float | None = None,
        last_unit_seconds: float | None = None,
        average_unit_seconds: float | None = None,
        units_per_minute: float | None = None,
        eta_seconds: float | None = None,
        video_completed: int | None = None,
        video_total: int | None = None,
        video_remaining: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        data: dict[str, Any] = {
            "operation_id": operation_id,
            "stage": stage,
            "state": state,
            "message": message,
            "completed": completed,
            "total": total,
            "progress": progress,
            "current_file": current_file,
            "role": role,
            "chunk_index": chunk_index,
            "elapsed_seconds": elapsed_seconds,
            "last_unit_seconds": last_unit_seconds,
            "average_unit_seconds": average_unit_seconds,
            "units_per_minute": units_per_minute,
            "eta_seconds": eta_seconds,
            "video_completed": video_completed,
            "video_total": video_total,
            "video_remaining": video_remaining,
        }
        if extra:
            data.update(extra)
        self._event_sink(
            {
                "protocol": PROTOCOL,
                "type": "event",
                "event": event_name,
                "data": data,
            }
        )

    def _emit_media_inspection_progress(self, data: Mapping[str, Any]) -> None:
        """Forward one bounded folder-inspection update over the event channel."""

        self._event_sink(
            {
                "protocol": PROTOCOL,
                "type": "event",
                "event": "media.inspection_progress",
                "data": dict(data),
            }
        )

    def _resolve_media_root(self, media_root: str) -> Path:
        if not isinstance(media_root, str) or not media_root.strip():
            raise BridgeError("media_root_invalid", "请选择本地视频文件夹。")
        try:
            root = _resolve_supplied_path(
                media_root,
                label="素材目录",
                must_exist=True,
            )
        except BridgeError as exc:
            if exc.code == "path_unsafe":
                raise BridgeError(
                    "media_root_unsafe",
                    "素材目录不能经过重解析点。",
                ) from exc
            raise BridgeError("media_root_missing", "所选素材目录不存在。") from exc
        if not root.is_dir():
            raise BridgeError("media_root_invalid", "素材路径必须是文件夹。")
        return root

    def _discover_media(self, root: Path, *, allow_empty: bool = False) -> list[Path]:
        if _is_reparse_point(root):
            raise BridgeError("media_root_unsafe", "素材目录不能是重解析点。")

        def fail_enumeration(error: OSError) -> None:
            raise BridgeError(
                "media_enumeration_failed",
                "无法完整读取素材目录，请检查访问权限或稍后重试。",
            ) from error

        discovered: list[Path] = []
        for directory, directory_names, file_names in os.walk(
            root,
            followlinks=False,
            onerror=fail_enumeration,
        ):
            directory_path = Path(directory)
            for name in directory_names:
                if _is_reparse_point(directory_path / name):
                    raise BridgeError(
                        "media_path_unsafe",
                        "素材目录包含重解析点，已拒绝继续。",
                    )
            for name in file_names:
                candidate = directory_path / name
                # macOS writes AppleDouble metadata sidecars next to copied files
                # using the original extension (for example ``._clip.mov``).
                # They are not playable media and must never enter probing or a
                # default-all analysis selection.
                if (
                    name.startswith("._")
                    or candidate.suffix.lower() not in MEDIA_EXTENSIONS
                ):
                    continue
                if _is_reparse_point(candidate):
                    raise BridgeError("media_path_unsafe", "素材不能是重解析点。")
                try:
                    resolved = candidate.resolve(strict=True)
                except OSError as exc:
                    raise BridgeError(
                        "media_changed",
                        "素材在读取文件夹时发生变化，请重新读取。",
                    ) from exc
                try:
                    resolved.relative_to(root)
                except ValueError as exc:
                    raise BridgeError("media_path_unsafe", "素材路径逃出了所选目录。") from exc
                discovered.append(resolved)
                if len(discovered) > MAX_MEDIA_COUNT:
                    raise BridgeError(
                        "media_limit",
                        f"单个素材库最多支持 {MAX_MEDIA_COUNT} 个视频。",
                    )
        discovered.sort(
            key=lambda value: (
                value.relative_to(root).as_posix().casefold(),
                value.relative_to(root).as_posix(),
            )
        )
        if not discovered and not allow_empty:
            raise BridgeError("media_empty", "所选目录中没有支持的视频。")
        return discovered

    def _inspection_ffprobe(self) -> Path | None:
        candidates: list[Path] = []
        executable_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
        if self.config.ffplay_executable is not None:
            candidates.append(
                self.config.ffplay_executable.with_name(executable_name)
            )
        candidates.extend(
            [
                self.config.project_root
                / ".venv"
                / "Library"
                / "bin"
                / executable_name,
                self.config.project_root / ".venv" / "bin" / executable_name,
            ]
        )
        for candidate in candidates:
            try:
                resolved = _resolve_supplied_path(
                    candidate,
                    label="ffprobe",
                    must_exist=True,
                )
            except BridgeError:
                continue
            if resolved.is_file():
                return resolved
        return None

    def _inventory_entry(
        self,
        root: Path,
        path: Path,
        *,
        include_probe: bool,
        ffprobe_executable: Path | None = None,
    ) -> tuple[MediaSelectionEntry, dict[str, Any]]:
        try:
            resolved = path.resolve(strict=True)
            relative_path = resolved.relative_to(root).as_posix()
        except (OSError, ValueError) as exc:
            raise BridgeError("media_path_unsafe", "素材路径逃出了所选目录。") from exc
        if (
            len(relative_path) > MAX_SELECTION_RELATIVE_PATH_CHARS
            or len(resolved.name) > MAX_MEDIA_FILE_NAME_CHARS
        ):
            raise BridgeError("media_path_invalid", "素材相对路径过长，无法安全列出。")
        safe_path = _safe_media_path(root, relative_path, require_exists=True)
        try:
            before = _media_fingerprint(safe_path)
        except OSError as exc:
            raise BridgeError("media_changed", "素材在读取文件夹时发生变化，请重试。") from exc
        selection_id = media_selection_id(
            relative_path,
            before[2],
            before[3],
            before[0],
            before[1],
        )
        parameters = (
            probe_media_parameters(ffprobe_executable, safe_path)
            if include_probe
            else _unknown_media_probe()
        )
        try:
            after = _media_fingerprint(safe_path)
        except OSError:
            after = None
        if after != before:
            parameters = _unknown_media_probe()
        return (
            MediaSelectionEntry(
                path=safe_path,
                relative_path=relative_path,
                selection_id=selection_id,
                fingerprint=before,
            ),
            parameters,
        )

    def _inventory_media(
        self,
        root: Path,
        *,
        include_probe: bool,
        allow_empty: bool = False,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[tuple[MediaSelectionEntry, dict[str, Any]]]:
        ffprobe_executable = self._inspection_ffprobe() if include_probe else None
        paths = self._discover_media(root, allow_empty=allow_empty)
        total = len(paths)

        def report_progress(completed: int, current_path: Path | None) -> None:
            if progress_callback is None:
                return
            current_file: str | None = None
            if current_path is not None:
                try:
                    current_file = safe_progress_basename(current_path)
                except ValueError:
                    # Never expose an unsafe or unbounded file name over IPC.
                    current_file = None
            remaining = total - completed
            progress_callback(
                {
                    "completed": completed,
                    "total": total,
                    "remaining": remaining,
                    "progress": (completed / total) if total else 1.0,
                    "current_file": current_file,
                    "state": "completed" if completed >= total else "running",
                    "message": (
                        "Video parameter inspection complete"
                        if completed >= total
                        else "Reading video parameters"
                    ),
                }
            )

        report_progress(0, None)

        def inspect(path: Path) -> tuple[MediaSelectionEntry, dict[str, Any]]:
            return self._inventory_entry(
                root,
                path,
                include_probe=include_probe,
                ffprobe_executable=ffprobe_executable,
            )

        if not include_probe or len(paths) <= 1:
            inventory: list[tuple[MediaSelectionEntry, dict[str, Any]]] = []
            for completed, path in enumerate(paths, start=1):
                inventory.append(inspect(path))
                report_progress(completed, path)
            return inventory
        worker_count = min(MAX_MEDIA_PROBE_WORKERS, len(paths))
        progress_lock = threading.Lock()
        completed_count = 0

        def inspect_with_progress(
            path: Path,
        ) -> tuple[MediaSelectionEntry, dict[str, Any]]:
            nonlocal completed_count
            result = inspect(path)
            # Completion order is intentionally real (not input order), while
            # executor.map below preserves the stable inventory result order.
            with progress_lock:
                completed_count += 1
                report_progress(completed_count, path)
            return result

        with ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="native-video-ffprobe",
        ) as executor:
            return list(executor.map(inspect_with_progress, paths))

    def inspect_folder(self, media_root: str) -> dict[str, Any]:
        root = self._resolve_media_root(media_root)
        inventory = self._inventory_media(
            root,
            include_probe=True,
            allow_empty=True,
            progress_callback=self._emit_media_inspection_progress,
        )
        videos: list[dict[str, Any]] = []
        total_bytes = 0
        for entry, parameters in inventory:
            total_bytes += entry.fingerprint[2]
            videos.append(
                {
                    "selection_id": entry.selection_id,
                    "file_name": entry.path.name,
                    "relative_path": entry.relative_path,
                    "size_bytes": entry.fingerprint[2],
                    **parameters,
                }
            )
        return {
            "media_root": str(root),
            "video_count": len(videos),
            "total_bytes": total_bytes,
            "videos": videos,
        }

    def _selected_inventory(
        self,
        root: Path,
        selected_video_ids: Any,
    ) -> tuple[MediaSelectionEntry, ...]:
        inventory = [entry for entry, _probe in self._inventory_media(root, include_probe=False)]
        if selected_video_ids is None:
            return tuple(inventory)
        if not isinstance(selected_video_ids, list):
            raise BridgeError(
                "selection_invalid",
                "selected_video_ids 必须是文件夹预览返回的 ID 列表。",
            )
        if not selected_video_ids:
            raise BridgeError("selection_empty", "请至少选择一个视频再开始分析。")
        if len(selected_video_ids) > MAX_MEDIA_COUNT or len(selected_video_ids) > len(inventory):
            raise BridgeError("selection_invalid", "所选视频数量超出当前文件夹范围。")
        seen: set[str] = set()
        for selection_id in selected_video_ids:
            if (
                not isinstance(selection_id, str)
                or len(selection_id) != 64
                or any(character not in "0123456789abcdef" for character in selection_id)
            ):
                raise BridgeError("selection_invalid", "所选视频 ID 格式无效。")
            if selection_id in seen:
                raise BridgeError("selection_duplicate", "所选视频列表包含重复项。")
            seen.add(selection_id)
        available = {entry.selection_id: entry for entry in inventory}
        if not seen.issubset(available):
            raise BridgeError(
                "selection_stale",
                "文件夹内容已变化，请重新选择文件夹并确认视频。",
            )
        return tuple(entry for entry in inventory if entry.selection_id in seen)

    def _revalidate_selected_inventory(
        self,
        root: Path,
        expected: Sequence[MediaSelectionEntry],
    ) -> tuple[MediaSelectionEntry, ...]:
        current = self._selected_inventory(
            root,
            [entry.selection_id for entry in expected],
        )
        if len(current) != len(expected):
            raise BridgeError("selection_stale", "所选视频已变化，请重新确认。")
        expected_by_id = {entry.selection_id: entry for entry in expected}
        for entry in current:
            previous = expected_by_id.get(entry.selection_id)
            if previous is None or (
                previous.relative_path != entry.relative_path
                or previous.fingerprint != entry.fingerprint
            ):
                raise BridgeError("selection_stale", "所选视频已变化，请重新确认。")
        return current

    def _write_selection_manifest(
        self,
        destination: Path,
        entries: Sequence[MediaSelectionEntry],
    ) -> tuple[Path, str]:
        if not entries:
            raise BridgeError("selection_empty", "请至少选择一个视频再开始分析。")
        payload = {
            "artifact": SELECTION_MANIFEST_ARTIFACT,
            "schema_version": SELECTION_MANIFEST_SCHEMA_VERSION,
            "entries": [
                {
                    "selection_id": entry.selection_id,
                    "relative_path": entry.relative_path,
                    "device_id": entry.fingerprint[0],
                    "inode": entry.fingerprint[1],
                    "size_bytes": entry.fingerprint[2],
                    "mtime_ns": entry.fingerprint[3],
                }
                for entry in entries
            ],
        }
        raw = (
            json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        if len(raw) > MAX_SELECTION_MANIFEST_BYTES:
            raise BridgeError("selection_invalid", "所选视频清单过大。")
        _require_new_output_paths(destination)
        try:
            with destination.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            metadata = destination.stat()
        except OSError as exc:
            raise BridgeError("output_failed", "无法写入安全的视频选择清单。") from exc
        if (
            _is_reparse_point(destination)
            or not destination.is_file()
            or int(metadata.st_nlink) != 1
        ):
            raise BridgeError("path_unsafe", "视频选择清单不是安全的普通文件。")
        return destination.resolve(strict=True), hashlib.sha256(raw).hexdigest()

    def start_analysis(
        self,
        media_root: str,
        selected_video_ids: Any = None,
        review_mode: str | None = None,
    ) -> dict[str, Any]:
        try:
            normalized_review_mode = normalize_review_mode(
                review_mode,
                # Keep direct in-process callers compatible with the
                # historical three-role workflow.  The JSON bridge always
                # supplies DEFAULT_REVIEW_MODE explicitly, so a user-facing
                # request remains standard by default and cannot select the
                # private legacy alias.
                legacy_default=review_mode is None,
            )
        except ValueError as exc:
            raise BridgeError("params_invalid", "审核级别无效。") from exc
        root = self._resolve_media_root(media_root)
        media = self._selected_inventory(root, selected_video_ids)
        with self._state_lock:
            if self._analysis_thread is not None and self._analysis_thread.is_alive():
                raise BridgeError("analysis_running", "已有分析任务正在运行。")
            operation_id = str(uuid.uuid4())
            self._analysis_cancel = threading.Event()
            self._analysis_operation_id = operation_id
            self._analysis_review_mode = normalized_review_mode
            self._analysis_tracker = AnalysisProgressTracker(operation_id)
            self._latest_telemetry = None
            thread = threading.Thread(
                target=self._analysis_worker,
                args=(operation_id, root, media),
                name="native-video-analysis",
                daemon=True,
            )
            self._analysis_thread = thread
            thread.start()
        return {
            "operation_id": operation_id,
            "state": "started",
            "media_root": str(root),
            "video_count": len(media),
            "review_mode": normalized_review_mode,
        }

    def cancel_analysis(self) -> dict[str, Any]:
        with self._state_lock:
            thread = self._analysis_thread
            operation_id = self._analysis_operation_id
            child = self._active_child
            if thread is None or not thread.is_alive() or operation_id is None:
                return {"state": "idle", "operation_id": None}
            self._analysis_cancel.set()
        if child is not None:
            self._terminate_process_tree(child)
        self._stop_analysis_telemetry(operation_id)
        return {"state": "cancelling", "operation_id": operation_id}

    def _terminate_process_tree(self, process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
        else:
            process.terminate()

    def _run_child(
        self,
        command: Sequence[str],
        *,
        operation_id: str,
        stage: str,
        message: str,
        completed: int,
        total: int,
    ) -> None:
        if self._analysis_cancel.is_set():
            raise BridgeError("analysis_cancelled", "分析已取消。")
        with self._state_lock:
            tracker = self._analysis_tracker
        tracker_snapshot = (
            tracker.begin_stage(stage)
            if tracker is not None and tracker.operation_id == operation_id
            else {}
        )
        self._emit_analysis(
            "analysis.progress",
            operation_id=operation_id,
            stage=stage,
            state="running",
            message=message,
            completed=None,
            total=None,
            progress=None,
            elapsed_seconds=tracker_snapshot.get("elapsed_seconds"),
            video_completed=tracker_snapshot.get("video_completed"),
            video_total=tracker_snapshot.get("video_total"),
            video_remaining=tracker_snapshot.get("video_remaining"),
        )
        environment = os.environ.copy()
        environment.update(
            {
                "PYTHONUTF8": "1",
                "PYTHONUNBUFFERED": "1",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "TOKENIZERS_PARALLELISM": "false",
                PROGRESS_ENV: "1",
            }
        )
        model_cache_root = getattr(self.config, "model_cache_root", None)
        if model_cache_root is not None:
            # The configured value is the HF_HOME root (not a model id or a
            # model-specific directory).  Set the hub cache explicitly so a
            # pre-existing process environment cannot redirect offline model
            # resolution back into the source tree or another cache.
            environment["HF_HOME"] = str(model_cache_root)
            environment["HF_HUB_CACHE"] = str(model_cache_root / "hub")
            environment.pop("TRANSFORMERS_CACHE", None)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = subprocess.Popen(
            list(command),
            cwd=str(self.config.project_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=environment,
            creationflags=flags,
        )
        output_queue: queue.Queue[str | None] = queue.Queue()
        diagnostic_tail: list[str] = []

        def read_output() -> None:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    output_queue.put(line.rstrip())
            finally:
                output_queue.put(None)

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        with self._state_lock:
            self._active_child = process
        try:
            stream_closed = False
            process_exited_at: float | None = None
            while process.poll() is None or not stream_closed:
                if process.poll() is not None:
                    if process_exited_at is None:
                        process_exited_at = time.monotonic()
                    elif time.monotonic() - process_exited_at >= 2.0:
                        break
                if self._analysis_cancel.is_set() and process.poll() is None:
                    self._terminate_process_tree(process)
                try:
                    line = output_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line is None:
                    stream_closed = True
                    continue
                if line:
                    # Never forward model prompts, raw semantic text, or paths.
                    # Only an exact bounded schema-v1 marker is accepted.
                    marker = (
                        parse_progress_marker(line)
                        if line.startswith(PROGRESS_MARKER_PREFIX)
                        else None
                    )
                    if marker is None:
                        diagnostic_tail.append(line[-2048:])
                        if len(diagnostic_tail) > 40:
                            del diagnostic_tail[:-40]
                    if marker is not None and marker["stage"] == stage:
                        with self._state_lock:
                            tracker = self._analysis_tracker
                        if tracker is None or tracker.operation_id != operation_id:
                            continue
                        try:
                            detail = tracker.update(marker)
                        except ValueError:
                            continue
                        role_messages = {
                            "generator": "Qwen 正在生成视频语义",
                            "blind_reviewer": "Gemma 正在盲审确认",
                            "adjudicator": "Gemma 正在裁决争议",
                            "video": "视频语义识别已完成",
                            "editing": "正在确认可检索的原片时间段",
                            "retrieval": "正在生成 SigLIP2 检索向量",
                        }
                        self._emit_analysis(
                            "analysis.progress",
                            operation_id=operation_id,
                            stage=stage,
                            state="running",
                            message=role_messages[marker["role"]],
                            completed=detail["completed"],
                            total=detail["total"],
                            progress=detail["progress"],
                            current_file=detail["current_file"],
                            role=detail["role"],
                            chunk_index=detail["chunk_index"],
                            elapsed_seconds=detail["elapsed_seconds"],
                            last_unit_seconds=detail["last_unit_seconds"],
                            average_unit_seconds=detail["average_unit_seconds"],
                            units_per_minute=detail["units_per_minute"],
                            eta_seconds=detail["eta_seconds"],
                            video_completed=detail["video_completed"],
                            video_total=detail["video_total"],
                            video_remaining=detail["video_remaining"],
                        )
            try:
                return_code = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._terminate_process_tree(process)
                raise BridgeError(
                    "analysis_stage_timeout",
                    f"{message}停止超时。",
                    {"stage": stage},
                )
        finally:
            with self._state_lock:
                if self._active_child is process:
                    self._active_child = None
        if self._analysis_cancel.is_set():
            raise BridgeError("analysis_cancelled", "分析已取消，原有可搜索素材库保持不变。")
        if return_code != 0:
            error_summary = _safe_child_error_summary(diagnostic_tail)
            failure_message = f"{message}失败（退出码 {return_code}）。"
            if error_summary:
                failure_message += f" 详情：{error_summary}"
            raise BridgeError(
                "analysis_stage_failed",
                failure_message,
                {
                    "stage": stage,
                    "exit_code": return_code,
                    "error_summary": error_summary,
                },
            )

    def _analysis_worker(
        self,
        operation_id: str,
        media_root: Path,
        selected_media: Sequence[MediaSelectionEntry],
    ) -> None:
        try:
            with self._state_lock:
                review_mode = self._analysis_review_mode
            try:
                self._start_analysis_telemetry(operation_id)
            except Exception:
                # Telemetry is observational and must never block analysis.
                pass
            if self._analysis_cancel.is_set():
                raise BridgeError("analysis_cancelled", "分析已取消。")
            selected_media = self._revalidate_selected_inventory(
                media_root,
                selected_media,
            )
            count = len(selected_media)
            with self._state_lock:
                tracker = self._analysis_tracker
            if tracker is not None and tracker.operation_id == operation_id:
                tracker.set_video_total(count)
            generation_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex
            library_id = hashlib.sha256(
                str(media_root).lower().encode("utf-8")
            ).hexdigest()[:16]
            generations = _safe_app_directory(
                self.config.data_root,
                "Libraries",
                library_id,
                "generations",
            )
            generation = generations / generation_id
            try:
                generation.mkdir(exist_ok=False)
                generation = generation.resolve(strict=True)
                generation.relative_to(
                    _ensure_safe_directory(
                        self.config.data_root,
                        label="App 数据目录",
                    )
                )
            except (FileExistsError, OSError, ValueError) as exc:
                raise BridgeError(
                    "output_collision",
                    "无法创建唯一且安全的分析 generation。",
                ) from exc
            if _is_reparse_point(generation):
                raise BridgeError("path_unsafe", "分析 generation 不能是重解析点。")
            selection_manifest, selection_manifest_sha256 = self._write_selection_manifest(
                generation / "VIDEO_SELECTION.json",
                selected_media,
            )
            with self._gpu_lock:
                self._close_encoder()
                base = generation / "semantic-index-v8.sqlite"
                editing = generation / "semantic-index-v9.sqlite"
                retrieval = generation / "semantic-index.sqlite"
                editing_summary = generation / "EDITING_INDEX_SUMMARY.json"
                retrieval_summary = generation / (
                    "RETRIEVAL_V2_BUILD_SUMMARY.json"
                    if review_mode in REVIEW_MODES
                    else "RETRIEVAL_BUILD_SUMMARY.json"
                )
                retrieval_contract = generation / (
                    "RETRIEVAL_V2_CONTRACT.json"
                    if review_mode in REVIEW_MODES
                    else "RETRIEVAL_CONTRACT.json"
                )
                _require_new_output_paths(base)
                analysis_command = [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(self.config.project_root / "scripts" / "analyze_videos.ps1"),
                    "-InputRoot",
                    str(media_root),
                    "-OutputDatabase",
                    str(base),
                    "-Detail",
                    "balanced",
                    "-SelectionManifest",
                    str(selection_manifest),
                    "-SelectionManifestSha256",
                    selection_manifest_sha256,
                    "-ExpectedCount",
                    str(count),
                ]
                if review_mode == LEGACY_REVIEW_MODE:
                    # Preserve the historical direct Python API behavior
                    # without exposing the private alias as a UI mode.
                    analysis_command.append("-LegacyFull")
                else:
                    analysis_command.extend(["-ReviewMode", review_mode])
                if self.config.model_cache_root is not None:
                    analysis_command.extend(
                        ["-ModelCacheRoot", str(self.config.model_cache_root)]
                    )
                self._run_child(
                    analysis_command,
                    operation_id=operation_id,
                    stage="semantic_analysis",
                    message={
                        # Direct in-process callers that omit ``review_mode``
                        # intentionally retain the historical full three-role
                        # workflow.  Keep a message for that private legacy
                        # alias as well as the three user-selectable modes.
                        LEGACY_REVIEW_MODE: "Qwen 生成、Gemma 盲审与冲突复核",
                        "fast": "Qwen 快速识别（未审核）",
                        "standard": "Qwen 语义生成与 Gemma 盲审确认",
                        "conflict_review": "Qwen+Gemma 双审与冲突复核",
                    }[review_mode],
                    completed=0,
                    total=3,
                )
                _require_new_output_paths(editing, editing_summary)
                self._run_child(
                    [
                        str(self.config.python_executable),
                        str(
                            self.config.project_root
                            / "scripts"
                            / "build_native_video_editing_index.py"
                        ),
                        str(base),
                        "--output-database",
                        str(editing),
                        "--source-root-override",
                        str(media_root),
                        "--output-json",
                        str(editing_summary),
                    ],
                    operation_id=operation_id,
                    stage="editing_index",
                    message="确认可检索的原片时间段",
                    completed=1,
                    total=3,
                )
                editing_receipt = _strict_json_bytes(
                    editing_summary.read_bytes(), label="v9 编辑索引回执"
                )
                if editing_receipt.get("acceptance_passed") is not True:
                    raise BridgeError("editing_not_accepted", "v9-r2 编辑索引未通过验收。")
                command = [
                    str(self.config.python_executable),
                    str(
                        self.config.project_root
                        / "scripts"
                        / (
                            "build_native_video_retrieval_v2.py"
                            if review_mode in REVIEW_MODES
                            else "build_native_video_retrieval_production.py"
                        )
                    ),
                    str(editing),
                    "--output-database",
                    str(retrieval),
                    "--bundle-lock",
                    str(self.config.model_bundle_lock),
                    "--expected-bundle-sha256",
                    self.config.expected_bundle_sha256,
                    "--source-root-override",
                    str(media_root),
                    "--device",
                    self.config.device,
                ]
                if review_mode in REVIEW_MODES:
                    command.extend(
                        [
                            "--review-mode",
                            review_mode,
                            "--v9-acceptance-receipt",
                            str(editing_summary),
                        ]
                    )
                command.extend(
                    [
                        "--output-json",
                        str(retrieval_summary),
                        "--output-contract",
                        str(retrieval_contract),
                    ]
                )
                _require_new_output_paths(
                    retrieval,
                    retrieval_summary,
                    retrieval_contract,
                )
                self._run_child(
                    command,
                    operation_id=operation_id,
                    stage="retrieval_index",
                    message="生成 SigLIP2 真实像素检索向量",
                    completed=2,
                    total=3,
                )
                retrieval_receipt = _strict_json_bytes(
                    retrieval_summary.read_bytes(),
                    label=("Retrieval v2 构建回执" if review_mode in REVIEW_MODES else "检索生产回执"),
                )
                accepted_key = "v2_accepted" if review_mode in REVIEW_MODES else "production_accepted"
                if retrieval_receipt.get(accepted_key) is not True:
                    raise BridgeError("retrieval_not_accepted", "检索生产构建未通过验收。")
                candidate = LibraryState(
                    database=retrieval.resolve(strict=True),
                    contract=retrieval_contract.resolve(strict=True),
                    source_root_override=media_root,
                    generation_id=generation_id,
                )
                library_summary = self._inspect_library(candidate)
                contract_file_sha = _sha256_file(candidate.contract)
                manifest = {
                    "artifact": "NATIVE_VIDEO_SEMANTIC_ACTIVE_LIBRARY",
                    "schema_version": 1,
                    "generation_id": generation_id,
                    "media_root": str(media_root),
                    "database": str(candidate.database),
                    "contract": str(candidate.contract),
                    "database_sha256": library_summary["database_sha256"],
                    "contract_file_sha256": contract_file_sha,
                    "build_id": library_summary["build_id"],
                    "model_id": library_summary["model_id"],
                }
                with self._state_lock:
                    if self._analysis_cancel.is_set():
                        raise BridgeError("analysis_cancelled", "分析已取消。")
                    committed_database = _contained_app_artifact(
                        candidate.database,
                        self.config.data_root,
                        label="database",
                    )
                    committed_contract = _contained_app_artifact(
                        candidate.contract,
                        self.config.data_root,
                        label="contract",
                    )
                    _require_no_sidecars(committed_database)
                    if not (
                        committed_database == candidate.database
                        and committed_contract == candidate.contract
                        and _sha256_file(committed_database)
                        == library_summary["database_sha256"]
                        and _sha256_file(committed_contract) == contract_file_sha
                    ):
                        raise BridgeError(
                            "library_changed",
                            "accepted 素材库在晋级前发生变化。",
                        )
                    # This locked replace is the commit point.  Cancellation
                    # after it observes operation_id=None and cannot roll back
                    # an already accepted active generation.
                    self._write_active_manifest(manifest)
                    self._library = candidate
                    self._analysis_operation_id = None
                self._stop_analysis_telemetry(operation_id)
                self._emit_analysis(
                    "analysis.completed",
                    operation_id=operation_id,
                    stage="ready",
                    state="completed",
                    message=(
                        (
                            "快速识别已完成；Retrieval v2 候选检索库已发布，"
                            "结果未审核且不可自动剪辑。"
                        )
                        if review_mode == "fast"
                        else (
                            "标准双审已完成；Retrieval v2 检索库已发布，"
                            f"{library_summary['index_ready_segment_count']} 段可自动使用，"
                            f"{library_summary['index_limited_segment_count']} 段保留为候选/分歧。"
                        )
                        if review_mode == "standard"
                        else (
                            "冲突复核已完成；Retrieval v2 检索库已发布，"
                            "仅真实分歧调用裁决，原始分歧仍保留。"
                        )
                        if review_mode == "conflict_review"
                        else (
                            "检索库已生成；"
                            f"{library_summary['index_ready_segment_count']} 段可自动使用，"
                            f"{library_summary['index_limited_segment_count']} 段仅供候选检索。"
                        )
                    ),
                    completed=3,
                    total=3,
                    progress=1.0,
                    video_completed=count,
                    video_total=count,
                    video_remaining=0,
                    extra={
                        "library": library_summary,
                        "library_published": True,
                        "active_library_unchanged": False,
                        "review_mode": review_mode,
                        "retrieval_format": library_summary.get("retrieval_format"),
                    },
                )
        except BridgeError as exc:
            self._stop_analysis_telemetry(operation_id)
            event = "analysis.progress" if exc.code == "analysis_cancelled" else "analysis.failed"
            self._emit_analysis(
                event,
                operation_id=operation_id,
                stage="cancelled" if exc.code == "analysis_cancelled" else "failed",
                state="cancelled" if exc.code == "analysis_cancelled" else "failed",
                message=exc.message,
                extra={
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": {
                            key: value
                            for key, value in exc.details.items()
                            if key in {"stage", "exit_code", "error_summary"}
                        },
                    }
                },
            )
        except Exception as exc:  # defensive protocol boundary
            self._stop_analysis_telemetry(operation_id)
            self._emit_analysis(
                "analysis.failed",
                operation_id=operation_id,
                stage="failed",
                state="failed",
                message="分析发生未预期错误。",
                extra={
                    "error": {
                        "code": "internal_error",
                        "message": "分析发生未预期错误。",
                        "details": {"type": type(exc).__name__},
                    }
                },
            )
        finally:
            self._stop_analysis_telemetry(operation_id)
            with self._state_lock:
                self._active_child = None
                self._analysis_operation_id = None
                if (
                    self._analysis_tracker is not None
                    and self._analysis_tracker.operation_id == operation_id
                ):
                    self._analysis_tracker = None

    def _write_active_manifest(self, payload: Mapping[str, Any]) -> None:
        root = _safe_app_directory(self.config.data_root)
        destination = root / "active-library.json"
        if os.path.lexists(destination) and _is_reparse_point(destination):
            raise BridgeError("path_unsafe", "活动素材库指针不能是重解析点。")
        rendered = json.dumps(
            dict(payload), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
        ) + "\n"
        descriptor, temporary_name = tempfile.mkstemp(
            dir=str(destination.parent),
            prefix=".active-library.",
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(rendered)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    def dispatch(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if self._closed and method != "shutdown":
            raise BridgeError("service_closed", "App 后端已经关闭。")
        if method == "system.hello":
            if params:
                raise BridgeError("params_invalid", "状态请求不接受参数。")
            return self.hello()
        if method == "retrieval.search":
            allowed = {"query", "top_k"}
            if set(params) - allowed:
                raise BridgeError("params_invalid", "搜索请求含未知字段。")
            return self.search(params.get("query"), params.get("top_k", 10))
        if method == "media.resolve":
            allowed = {"clip_id", "attempt_id", "segment_index"}
            if set(params) - allowed:
                raise BridgeError("params_invalid", "原片定位请求含未知字段。")
            return self.resolve_media(params)
        if method == "media.inspect_folder":
            if set(params) != {"media_root"}:
                raise BridgeError(
                    "params_invalid",
                    "文件夹预览请求只接受 media_root。",
                )
            return self.inspect_folder(params["media_root"])
        if method == "analysis.start":
            if "media_root" not in params or set(params) - {
                "media_root",
                "selected_video_ids",
                "review_mode",
            }:
                raise BridgeError(
                    "params_invalid",
                    "分析请求只接受 media_root、selected_video_ids 和 review_mode。",
                )
            if "selected_video_ids" in params and params["selected_video_ids"] is None:
                raise BridgeError(
                    "selection_invalid",
                    "selected_video_ids 一旦提供就必须是视频 ID 列表。",
                )
            return self.start_analysis(
                params["media_root"],
                params.get("selected_video_ids"),
                params.get("review_mode", DEFAULT_REVIEW_MODE),
            )
        if method == "analysis.cancel":
            if params:
                raise BridgeError("params_invalid", "取消请求不接受参数。")
            return self.cancel_analysis()
        if method == "shutdown":
            if params:
                raise BridgeError("params_invalid", "关闭请求不接受参数。")
            self.close()
            return {"state": "closed"}
        raise BridgeError("method_unknown", "App 请求了不受支持的功能。")

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.cancel_analysis()
            self._stop_analysis_telemetry(None)
            thread = self._analysis_thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)
            if thread is not None and thread.is_alive():
                child = self._active_child
                if child is not None:
                    self._terminate_process_tree(child)
                thread.join(timeout=2)
            acquired = self._gpu_lock.acquire(timeout=2)
            if acquired:
                try:
                    self._close_encoder()
                finally:
                    self._gpu_lock.release()
        finally:
            self._stop_analysis_telemetry(None)
            self._closed = True
            self._release_instance_lock()


def handle_request(
    service: DesktopBridgeService,
    request: Mapping[str, Any],
) -> dict[str, Any]:
    request_id: str | None = None
    try:
        if not isinstance(request, Mapping):
            raise BridgeError("request_invalid", "请求必须是 JSON 对象。")
        allowed = {"protocol", "type", "id", "method", "params"}
        if set(request) - allowed:
            raise BridgeError("request_invalid", "请求含未知字段。")
        if request.get("protocol") != PROTOCOL or request.get("type") != "request":
            raise BridgeError("protocol_invalid", "协议或消息类型不匹配。")
        candidate_id = request.get("id")
        if not isinstance(candidate_id, str) or not candidate_id or len(candidate_id) > 128:
            raise BridgeError("request_invalid", "请求 id 无效。")
        request_id = candidate_id
        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(method, str) or not isinstance(params, Mapping):
            raise BridgeError("request_invalid", "method/params 类型无效。")
        result = service.dispatch(method, params)
        return {
            "protocol": PROTOCOL,
            "type": "response",
            "id": request_id,
            "ok": True,
            "result": result,
        }
    except BridgeError as exc:
        return {
            "protocol": PROTOCOL,
            "type": "response",
            "id": request_id,
            "ok": False,
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            },
        }
    except Exception as exc:  # never expose a Python traceback on stdout
        return {
            "protocol": PROTOCOL,
            "type": "response",
            "id": request_id,
            "ok": False,
            "error": {
                "code": "internal_error",
                "message": "App 后端发生未预期错误。",
                "details": {"type": type(exc).__name__},
            },
        }


class _ProtocolWriter:
    def __init__(self, output: IO[str]) -> None:
        self._owned_output: IO[str] | None = None
        try:
            duplicated = os.dup(output.fileno())
            self._owned_output = os.fdopen(
                duplicated,
                "w",
                encoding="utf-8",
                errors="strict",
                newline="\n",
                buffering=1,
            )
            self.output = self._owned_output
        except (AttributeError, OSError, ValueError):
            self.output = output
        self.lock = threading.Lock()

    def write(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(
            dict(message),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        with self.lock:
            self.output.write(line + "\n")
            self.output.flush()

    def close(self) -> None:
        with self.lock:
            if self._owned_output is not None:
                self._owned_output.close()
                self._owned_output = None


def run_protocol(
    service: DesktopBridgeService,
    input_stream: IO[str],
    output_stream: IO[str],
) -> int:
    writer = _ProtocolWriter(output_stream)
    service.set_event_sink(writer.write)
    seen_request_ids: set[str] = set()
    try:
        while True:
            raw_line = input_stream.readline(MAX_LINE_BYTES + 1)
            if raw_line == "":
                break
            continued = (
                len(raw_line) >= MAX_LINE_BYTES + 1
                and not raw_line.endswith(("\n", "\r"))
            )
            oversized = continued or len(raw_line.encode("utf-8")) > MAX_LINE_BYTES
            if continued:
                while True:
                    remainder = input_stream.readline(MAX_LINE_BYTES + 1)
                    if remainder == "" or remainder.endswith(("\n", "\r")):
                        break
            if oversized:
                writer.write(
                    {
                        "protocol": PROTOCOL,
                        "type": "response",
                        "id": None,
                        "ok": False,
                        "error": {
                            "code": "request_too_large",
                            "message": "请求超过 1 MiB 限制。",
                            "details": {},
                        },
                    }
                )
                continue
            try:
                # Use the same strict v2 loader as artifact/contract reads so
                # duplicate keys cannot be interpreted differently by the
                # Bridge and the standalone CLI.
                request = strict_v2_json_loads(raw_line, label="请求")
            except (json.JSONDecodeError, RetrievalV2ContractError, ValueError, TypeError):
                writer.write(
                    {
                        "protocol": PROTOCOL,
                        "type": "response",
                        "id": None,
                        "ok": False,
                        "error": {
                            "code": "json_invalid",
                            "message": "请求不是有效 JSON。",
                            "details": {},
                        },
                    }
                )
                continue
            request_id = request.get("id") if isinstance(request, dict) else None
            if isinstance(request_id, str) and request_id in seen_request_ids:
                writer.write(
                    {
                        "protocol": PROTOCOL,
                        "type": "response",
                        "id": request_id,
                        "ok": False,
                        "error": {
                            "code": "request_duplicate",
                            "message": "请求 id 已使用。",
                            "details": {},
                        },
                    }
                )
                continue
            if isinstance(request_id, str):
                seen_request_ids.add(request_id)
            response = handle_request(service, request)
            writer.write(response)
            if (
                response.get("ok") is True
                and isinstance(request, dict)
                and request.get("method") == "shutdown"
            ):
                return 0
        service.close()
        return 0
    finally:
        writer.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="native-video-semantic.ini")
    return parser


def _write_startup_fatal(error: BridgeError) -> int:
    json.dump(
        {
            "protocol": PROTOCOL,
            "type": "event",
            "event": "system.fatal",
            "data": {
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "details": error.details,
                }
            },
        },
        sys.stdout,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 2


def main() -> int:
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["PYTHONUTF8"] = "1"
    reconfigure_stdin = getattr(sys.stdin, "reconfigure", None)
    reconfigure_stdout = getattr(sys.stdout, "reconfigure", None)
    reconfigure_stderr = getattr(sys.stderr, "reconfigure", None)
    if callable(reconfigure_stdin):
        reconfigure_stdin(encoding="utf-8", errors="strict")
    if callable(reconfigure_stdout):
        reconfigure_stdout(encoding="utf-8", errors="strict", newline="\n")
    if callable(reconfigure_stderr):
        reconfigure_stderr(encoding="utf-8", errors="backslashreplace", newline="\n")
    args = _build_parser().parse_args()
    try:
        config = DesktopConfig.from_ini(args.config)
        service = DesktopBridgeService(config)
    except BridgeError as exc:
        # Startup failures are protocol messages too, allowing the native UI to
        # present a useful fail-closed state without scraping stderr.
        return _write_startup_fatal(exc)
    except Exception as exc:
        return _write_startup_fatal(
            BridgeError(
                "startup_failed",
                "App 后端启动失败。",
                {"type": type(exc).__name__},
            )
        )
    try:
        return run_protocol(service, sys.stdin, sys.stdout)
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
