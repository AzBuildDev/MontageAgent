#!/usr/bin/env python3
"""Create and revalidate a release-bound receipt for external local tools.

The receipt records only executable identity, version and code-signing facts.
It never launches Resolve, reads media, inspects credentials or contacts a
provider.  Immutable receipts are retained under managed runtime storage; the
workspace pointer may advance only after a complete new attestation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import montage_release


FORMAT = "montage-external-tools-runtime-1"
POINTER = Path("external_tools/runtime-current.json")
STORE = Path(montage_release.STORE) / "runtimes/external-tools"


class ExternalToolError(ValueError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def clean_environment() -> dict[str, str]:
    keep = ("HOME", "PATH", "TMPDIR")
    environment = {key: os.environ[key] for key in keep if key in os.environ}
    environment.update({"LANG": "C", "LC_ALL": "C"})
    return environment


def executable_identity(path: Path, label: str) -> dict[str, Any]:
    if not path.is_absolute():
        raise ExternalToolError(label + " path must be absolute")
    if not path.exists() or not path.is_file() or not os.access(path, os.X_OK):
        raise ExternalToolError(label + " executable is unavailable")
    resolved = path.resolve()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ExternalToolError(label + " executable target is unavailable")
    return {"path": str(path), "resolved_path": str(resolved),
            "bytes": resolved.stat().st_size, "sha256": sha256(resolved)}


def run_version(path: Path, arguments: list[str], label: str) -> str:
    result = subprocess.run([str(path), *arguments], capture_output=True, text=True,
                            env=clean_environment(), timeout=20, check=False)
    output = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode or not output:
        raise ExternalToolError(label + " version probe failed")
    return output.splitlines()[0].strip()


def ffmpeg_identity(ffmpeg: Path, ffprobe: Path) -> dict[str, Any]:
    executable = executable_identity(ffmpeg, "FFmpeg")
    probe = executable_identity(ffprobe, "ffprobe")
    line = run_version(ffmpeg, ["-version"], "FFmpeg")
    probe_line = run_version(ffprobe, ["-version"], "ffprobe")
    match = re.fullmatch(r"ffmpeg version ([^ ]+)(?: .*)?", line)
    probe_match = re.fullmatch(r"ffprobe version ([^ ]+)(?: .*)?", probe_line)
    if match is None or probe_match is None or match.group(1) != probe_match.group(1):
        raise ExternalToolError("FFmpeg and ffprobe versions differ or are unsupported")
    return {"version": match.group(1), "ffmpeg": executable, "ffprobe": probe}


def claude_identity(claude: Path) -> dict[str, Any]:
    executable = executable_identity(claude, "Claude CLI")
    line = run_version(claude, ["--version"], "Claude CLI")
    match = re.fullmatch(r"(\d+\.\d+\.\d+) \(Claude Code\)", line)
    if match is None:
        raise ExternalToolError("Claude CLI version output is unsupported")
    return {"version": match.group(1), "executable": executable}


def resolve_signature(app: Path) -> dict[str, Any]:
    verified = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
                              capture_output=True, text=True, timeout=60, check=False)
    if verified.returncode:
        raise ExternalToolError("Resolve strict code-signature verification failed")
    result = subprocess.run(["/usr/bin/codesign", "-d", "--verbose=4", str(app)],
                            capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        raise ExternalToolError("Resolve code signature is unavailable")
    output = result.stdout + result.stderr
    cdhash = re.search(r"^CDHash=(.+)$", output, flags=re.MULTILINE)
    identifier = re.search(r"^Identifier=(.+)$", output, flags=re.MULTILINE)
    team = re.search(r"^TeamIdentifier=(.+)$", output, flags=re.MULTILINE)
    signature = re.search(r"^Signature=(.+)$", output, flags=re.MULTILINE)
    authorities = re.findall(r"^Authority=(.+)$", output, flags=re.MULTILINE)
    if cdhash is None or identifier is None or signature is None:
        raise ExternalToolError("Resolve code signature identity is incomplete")
    return {"cdhash": cdhash.group(1), "identifier": identifier.group(1),
            "signature": signature.group(1),
            "team_identifier": team.group(1) if team else "", "authorities": authorities,
            "strict_valid": True}


def resolve_identity(app: Path) -> dict[str, Any]:
    if not app.is_absolute() or app.is_symlink() or not app.is_dir():
        raise ExternalToolError("Resolve App path must be an absolute local bundle")
    plist_path = app / "Contents/Info.plist"
    if plist_path.is_symlink() or not plist_path.is_file():
        raise ExternalToolError("Resolve Info.plist is unavailable")
    with plist_path.open("rb") as source:
        info = plistlib.load(source)
    required = ("CFBundleShortVersionString", "CFBundleVersion", "CFBundleIdentifier",
                "CFBundleExecutable")
    if any(not isinstance(info.get(key), str) or not info[key] for key in required):
        raise ExternalToolError("Resolve bundle identity is incomplete")
    executable = app / "Contents/MacOS" / info["CFBundleExecutable"]
    binary = executable_identity(executable, "Resolve")
    return {"version": info["CFBundleShortVersionString"], "build": info["CFBundleVersion"],
            "bundle_identifier": info["CFBundleIdentifier"], "app_path": str(app),
            "info_plist_sha256": sha256(plist_path), "binary": binary,
            "signature": resolve_signature(app)}


def active_release(workspace: Path) -> tuple[Path, dict[str, Any]]:
    workspace = montage_release.managed_workspace(workspace)
    active = workspace / montage_release.STORE / "active"
    release = active.resolve()
    document = montage_release.validate_release(release, installed_workspace=workspace)
    return release, document


def build_record(workspace: Path, *, ffmpeg: Path, ffprobe: Path, claude: Path,
                 resolve_app: Path) -> dict[str, Any]:
    release, document = active_release(workspace)
    return {"format": FORMAT, "release_version": document["version"],
            "release_manifest_sha256": sha256(release / "RELEASE.json"),
            "tools": {"FFmpeg": ffmpeg_identity(ffmpeg, ffprobe),
                      "Claude CLI": claude_identity(claude),
                      "DaVinci Resolve": resolve_identity(resolve_app)}}


def _canonical(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n").encode("utf-8")


def _validate_executable(value: Any, label: str) -> None:
    if not isinstance(value, dict) or set(value) != {"path", "resolved_path", "bytes", "sha256"}:
        raise ExternalToolError(label + " executable receipt is invalid")
    if (not isinstance(value["bytes"], int) or value["bytes"] < 0
            or not isinstance(value["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is None
            or any(not isinstance(value[key], str) or not Path(value[key]).is_absolute()
                   for key in ("path", "resolved_path"))):
        raise ExternalToolError(label + " executable receipt is invalid")


def validate_record(record: Any) -> None:
    if (not isinstance(record, dict)
            or set(record) != {"format", "release_version", "release_manifest_sha256", "tools"}
            or record.get("format") != FORMAT):
        raise ExternalToolError("external-tool runtime receipt has unsupported content")
    try:
        montage_release.checked_version(record["release_version"])
    except (TypeError, montage_release.ReleaseError) as exc:
        raise ExternalToolError("external-tool release version is invalid") from exc
    if (not isinstance(record["release_manifest_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", record["release_manifest_sha256"]) is None):
        raise ExternalToolError("external-tool release manifest hash is invalid")
    selected = record.get("tools")
    if not isinstance(selected, dict) or set(selected) != {"FFmpeg", "Claude CLI", "DaVinci Resolve"}:
        raise ExternalToolError("external-tool runtime receipt has unsupported content")
    ffmpeg = selected["FFmpeg"]
    if not isinstance(ffmpeg, dict) or set(ffmpeg) != {"version", "ffmpeg", "ffprobe"}:
        raise ExternalToolError("FFmpeg receipt is invalid")
    _validate_executable(ffmpeg["ffmpeg"], "FFmpeg")
    _validate_executable(ffmpeg["ffprobe"], "ffprobe")
    claude = selected["Claude CLI"]
    if not isinstance(claude, dict) or set(claude) != {"version", "executable"}:
        raise ExternalToolError("Claude CLI receipt is invalid")
    _validate_executable(claude["executable"], "Claude CLI")
    resolve = selected["DaVinci Resolve"]
    if (not isinstance(resolve, dict) or set(resolve) != {"version", "build", "bundle_identifier",
            "app_path", "info_plist_sha256", "binary", "signature"}):
        raise ExternalToolError("Resolve receipt is invalid")
    _validate_executable(resolve["binary"], "Resolve")
    signature = resolve["signature"]
    if (not isinstance(signature, dict) or set(signature) != {"cdhash", "identifier", "signature",
            "team_identifier", "authorities", "strict_valid"}
            or signature["strict_valid"] is not True
            or not isinstance(signature["authorities"], list)
            or any(not isinstance(value, str) for value in signature["authorities"])):
        raise ExternalToolError("Resolve signature receipt is invalid")
    text_fields = [ffmpeg["version"], claude["version"], resolve["version"], resolve["build"],
                   resolve["bundle_identifier"], resolve["app_path"], resolve["info_plist_sha256"],
                   signature["cdhash"], signature["identifier"], signature["signature"],
                   signature["team_identifier"]]
    if any(not isinstance(value, str) for value in text_fields) or not all(text_fields[:10]):
        raise ExternalToolError("external-tool text identity is invalid")
    if not Path(resolve["app_path"]).is_absolute() or re.fullmatch(
            r"[0-9a-f]{64}", resolve["info_plist_sha256"]) is None:
        raise ExternalToolError("Resolve bundle receipt is invalid")


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ExternalToolError("external-tool receipt storage is redirected")
    descriptor, temporary_name = tempfile.mkstemp(prefix=".external-tools-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def attest(workspace: Path, *, ffmpeg: Path, ffprobe: Path, claude: Path,
           resolve_app: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    with montage_release.update_lock(workspace):
        record = build_record(workspace, ffmpeg=ffmpeg, ffprobe=ffprobe,
                              claude=claude, resolve_app=resolve_app)
        validate_record(record)
        payload = _canonical(record)
        digest = hashlib.sha256(payload).hexdigest()
        immutable = workspace / STORE / (digest + ".json")
        immutable.parent.mkdir(parents=True, exist_ok=True)
        if immutable.exists():
            if immutable.is_symlink() or immutable.read_bytes() != payload:
                raise ExternalToolError("immutable external-tool receipt differs")
        else:
            _atomic_write(immutable, payload)
        # Rebuild after probing so an active-release switch cannot receive the
        # earlier release's receipt.
        repeated = build_record(workspace, ffmpeg=ffmpeg, ffprobe=ffprobe,
                                claude=claude, resolve_app=resolve_app)
        validate_record(repeated)
        if repeated != record:
            raise ExternalToolError("release or external tool changed during attestation")
        _atomic_write(workspace / POINTER, payload)
    return record


def runtime(workspace: Path) -> dict[str, Any]:
    workspace = montage_release.managed_workspace(workspace)
    pointer = workspace / POINTER
    if pointer.is_symlink() or not pointer.is_file():
        raise ExternalToolError("external-tool runtime receipt is unavailable")
    try:
        record = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExternalToolError("external-tool runtime receipt is invalid") from exc
    validate_record(record)
    payload = _canonical(record)
    immutable = workspace / STORE / (hashlib.sha256(payload).hexdigest() + ".json")
    if immutable.is_symlink() or not immutable.is_file() or immutable.read_bytes() != payload:
        raise ExternalToolError("immutable external-tool receipt is unavailable")
    release, document = active_release(workspace)
    if (record.get("release_version") != document["version"]
            or record.get("release_manifest_sha256") != sha256(release / "RELEASE.json")):
        raise ExternalToolError("external-tool receipt is not bound to the active release")
    tools = record["tools"]
    current = {"FFmpeg": ffmpeg_identity(Path(tools["FFmpeg"]["ffmpeg"]["path"]),
                                           Path(tools["FFmpeg"]["ffprobe"]["path"])),
               "Claude CLI": claude_identity(Path(tools["Claude CLI"]["executable"]["path"])),
               "DaVinci Resolve": resolve_identity(Path(tools["DaVinci Resolve"]["app_path"]))}
    if current != tools:
        raise ExternalToolError("external tool changed after attestation")
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--ffmpeg", required=True, type=Path)
    parser.add_argument("--ffprobe", required=True, type=Path)
    parser.add_argument("--claude", required=True, type=Path)
    parser.add_argument("--resolve-app", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        record = attest(args.workspace, ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
                        claude=args.claude, resolve_app=args.resolve_app)
    except (ExternalToolError, montage_release.ReleaseError, OSError,
            subprocess.SubprocessError, ValueError) as exc:
        print("error: " + str(exc), file=os.sys.stderr)
        return 2
    print(json.dumps(record, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
