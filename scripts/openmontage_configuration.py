"""App-only local path configuration. No inference, database or media writes."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import tempfile
import uuid

FIELDS = ("engine_root", "media_root", "model_bundle_lock")
ENGINE_FILES = (
    "pipeline_defs/documentary-montage.yaml",
    "skills/meta/video-reference-analyst.md",
    *(f"skills/pipelines/documentary-montage/{stage}-director.md"
      for stage in ("idea", "scene", "asset", "edit", "compose")),
    *(f"schemas/artifacts/{name}.schema.json"
      for name in ("brief", "scene_plan", "asset_manifest", "edit_decisions")),
    "tools/audio/music_library.py", "tools/audio/audio_mixer.py",
    "tools/analysis/audio_energy.py",
)


def _config_path(workspace: Path) -> Path:
    config = workspace / "config"
    path = config / "openmontage-engine.json"
    if config.is_symlink() or path.is_symlink():
        raise ValueError("配置目录或文件不能是链接；不会写入工作区外的配置")
    return path


def _load(path: Path) -> tuple[dict, bytes | None, str]:
    try:
        with path.open("rb") as stream:
            raw = stream.read()
            stat = os.fstat(stream.fileno())
    except FileNotFoundError:
        return {}, None, "missing"
    document = json.loads(raw)
    if not isinstance(document, dict):
        raise ValueError("已有引擎配置必须是 JSON 对象；原文件未修改")
    revision = f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
    return document, raw, revision


def read_configuration(workspace: Path) -> dict:
    path = _config_path(workspace)
    document, _, revision = _load(path)
    return {"workspace_root": str(workspace), "revision": revision,
            "paths": {key: document.get(key, "") if isinstance(document.get(key, ""), str) else ""
                      for key in FIELDS}}


def validate_paths(paths: dict) -> dict:
    if not isinstance(paths, dict) or set(paths) != set(FIELDS):
        raise ValueError("仅接受 engine_root、media_root 和 model_bundle_lock")
    for key, value in paths.items():
        if not isinstance(value, str) or not value or "\0" in value or not Path(value).is_absolute():
            raise ValueError(f"{key} 必须是本地绝对路径")
    engine, media, lock = (Path(paths[key]) for key in FIELDS)
    missing = [name for name in ENGINE_FILES if not (engine / name).is_file()]
    if missing:
        raise ValueError("OpenMontage 引擎缺少文件：" + ", ".join(missing))
    for name in ENGINE_FILES:
        if name.endswith(".schema.json"):
            if not isinstance(json.loads((engine / name).read_text(encoding="utf-8")), dict):
                raise ValueError(f"引擎 Schema 不是 JSON 对象：{name}")
    if not media.is_dir():
        raise ValueError("素材根目录不存在或磁盘尚未连接")
    # Compare the small frozen lock only. Actual search retains the production
    # bundle verifier; saving settings does not scan 1.5 GB of model weights.
    expected = json.loads((Path(__file__).resolve().parents[1] /
                           "contracts/siglip2_model_lock_metadata.json").read_text(encoding="utf-8"))
    if json.loads(lock.read_text(encoding="utf-8")) != expected:
        raise ValueError("SigLIP2 锁文件与冻结模型配置不匹配；不会下载或替换模型")
    return dict(paths)


def save_configuration(workspace: Path, paths: dict, expected_revision: str) -> dict:
    selected = validate_paths(paths)
    if not isinstance(expected_revision, str) or not expected_revision:
        raise ValueError("请先读取当前配置，再确认保存")
    path = _config_path(workspace)
    path.parent.mkdir(exist_ok=True)
    lock_path = path.parent / ".openmontage-engine.lock"
    # Serialize App saves; read the latest extra fields inside the lock rather
    # than sending private configuration through the UI.
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock_stream:
        fcntl.flock(lock_stream, fcntl.LOCK_EX)
        _config_path(workspace)
        document, raw, revision = _load(path)
        if revision != expected_revision:
            raise ValueError("配置已被其他操作修改；请重新读取后保存")
        changed = any(document.get(key) != value for key, value in selected.items())
        backup = None
        if changed:
            document.update(selected)
            payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".openmontage-engine-", delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                if raw is not None:
                    backup = path.parent / f"openmontage-engine.previous-{uuid.uuid4().hex}.json"
                    with backup.open("xb") as stream:
                        os.chmod(backup, 0o600)
                        stream.write(raw)
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        result = read_configuration(workspace)
        result.update({"changed": changed, "backup_path": str(backup) if backup else None,
                       "model_weights_verified": False, "database_modified": False})
        return result
