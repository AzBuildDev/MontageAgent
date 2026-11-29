"""Lightweight setup diagnostics, not an editing or model validation gate.

Only inspect local paths and module availability. Never open SQLite, load model
weights, contact a provider, connect Resolve, or create output directories.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import plistlib
import shutil
import sys


def inspect_environment(workspace: Path, *, resolve_app: Path | None = None) -> dict:
    items = []

    def add(key, title, present, detail, action):
        items.append(dict(id=key, title=title, status="present" if present else "missing",
                          detail=detail, action=action if not present else ""))

    config_path = workspace / "config/openmontage-engine.json"
    config = {}
    try:
        document = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("expected object")
        # Do not echo configuration contents: unrelated fields may hold secrets.
        config = document
        config_valid = True
    except (OSError, ValueError):
        config_valid = False
    add("engine_config", "OpenMontage 路径配置", config_valid, str(config_path),
        "在设置中打开“配置引擎与素材”，选择已有本地路径。")

    def configured_path(key):
        value = config.get(key)
        return Path(value) if isinstance(value, str) and value.startswith("/") else None

    engine = configured_path("engine_root")
    add("engine", "OpenMontage 引擎", bool(engine and (engine / "pipeline_defs/documentary-montage.yaml").is_file()),
        str(engine) if engine else "未配置绝对路径", "配置 engine_root，保留现有引擎，不自动下载。")
    media = configured_path("media_root")
    add("media", "素材根目录", bool(media and media.is_dir()), str(media) if media else "未配置绝对路径",
        "接上素材磁盘，或修正 media_root；不会重新分析素材。")
    lock = configured_path("model_bundle_lock")
    add("model_lock", "检索模型锁文件", bool(lock and lock.is_file()), str(lock) if lock else "未配置绝对路径",
        "配置已有 SigLIP2 bundle 的 model_bundle_lock；本检查不加载或校验权重。")

    pointer = workspace / "semantic_databases/native-video-retrieval-v2-active.json"
    database = None
    try:
        document = json.loads(pointer.read_text(encoding="utf-8"))
        value = document.get("database_path") if isinstance(document, dict) else None
        if isinstance(value, str) and value.startswith("/"):
            database = Path(value)
    except (OSError, ValueError):
        pass
    pair_present = bool(database and database.is_file() and
                        (database.parent / "RETRIEVAL_V2_CONTRACT.json").is_file())
    add("retrieval", "Windows 索引与合同文件", pair_present,
        str(database) if database else str(pointer),
        "导入 Windows 交接包或修正活动索引路径；这里不打开数据库，也不授予自动剪辑权限。")

    for name in ("ffmpeg", "ffprobe"):
        executable = shutil.which(name)
        add(name, name, executable is not None, executable or "未找到可执行文件",
            "安装或复用 FFmpeg，并让 App 启动环境的 PATH 能找到它；仅磁盘上存在不算可用，此检查不会安装软件。")
    for name in ("jsonschema", "mcp", "pydantic", "numpy", "torch", "transformers", "PIL"):
        available = importlib.util.find_spec(name) is not None
        add("python_" + name, "Python 模块：" + name, available,
            "可发现；未导入模型运行时" if available else "当前 Python 中缺失",
            "在设置所选 Python 环境中按 README 安装依赖；检索模块不影响纯对话。")

    resolve_app = resolve_app or Path("/Applications/DaVinci Resolve/DaVinci Resolve.app")
    version = None
    try:
        with (resolve_app / "Contents/Info.plist").open("rb") as stream:
            version = plistlib.load(stream).get("CFBundleShortVersionString")
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    add("resolve", "DaVinci Resolve 安装", resolve_app.is_dir(),
        f"{resolve_app} · {version or '版本未知'} · 尚未检查脚本连接",
        "检查现有 Resolve 安装路径；不要为了检查而升级或重装。")
    return {"items": items, "python_version": sys.version.split()[0]}
