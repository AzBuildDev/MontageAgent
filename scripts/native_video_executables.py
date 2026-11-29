"""Resolve local media executables without relying on shell search behavior."""

from __future__ import annotations

import os
from pathlib import Path
import shutil


_SUPPORTED_MEDIA_EXECUTABLES = {"ffmpeg", "ffprobe"}


def resolve_media_executable(name: str) -> str:
    if name not in _SUPPORTED_MEDIA_EXECUTABLES:
        raise ValueError(f"unsupported media executable: {name}")
    project_root = Path(__file__).resolve().parents[1]
    executable_name = f"{name}.exe" if os.name == "nt" else name
    override_name = f"NATIVE_VIDEO_{name.upper()}_PATH"
    override = os.environ.get(override_name)
    if override:
        override_path = Path(override).expanduser()
        if not override_path.is_absolute():
            raise ValueError(f"{override_name} must be an absolute path")
        candidates: list[Path | str | None] = [override_path]
    else:
        candidates = [
            project_root / ".venv" / "Library" / "bin" / executable_name,
            project_root / ".venv" / "bin" / executable_name,
            project_root / ".venv-native-video" / "bin" / executable_name,
            shutil.which(name),
        ]
    for candidate in candidates:
        if candidate is None:
            continue
        path = Path(candidate).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_file():
            return str(resolved)
    raise FileNotFoundError(
        f"{name} executable was not found in the project environment or PATH"
    )

