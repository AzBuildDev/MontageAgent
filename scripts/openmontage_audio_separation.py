"""Optional local Demucs worker and explicit, isolated dependency preparation.

Inference never downloads, changes an existing environment, or falls back to the
full mix. Outputs are candidates, not listening/rights/final-film approvals.
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request
import uuid

FORMAT = "montage-local-audio-separation-1"
LEGACY_RUNTIME_FORMAT = "montage-audio-separation-runtime-1"
RUNTIME_FORMAT = "montage-audio-separation-runtime-2"
MODEL = "htdemucs"
MODEL_FILE = "955717e8-8726e21a.th"
MODEL_URL = "https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/" + MODEL_FILE
PACKAGES = {"demucs": "4.0.1", "torch": "2.9.1", "torchaudio": "2.9.1",
            "soundfile": "0.14.0", "numpy": "2.2.6"}
SOURCE_NAMES = ["drums", "bass", "other", "vocals"]
LOCK_NAME = "requirements-macos-separation.lock"
ARTIFACT_NAME = "packaging/separation-runtime-artifacts.json"


def runtime_inputs(workspace: Path) -> tuple[Path, Path, dict]:
    """Return the active release lock/wheelhouse, or source-tree inputs in development."""
    workspace = workspace.resolve()
    active = workspace / ".montage-release/active"
    if active.is_symlink() and active.is_dir():
        support = active.resolve() / "support"
        versions = (workspace / ".montage-release/versions").resolve()
        if not support.parent.is_relative_to(versions):
            raise ValueError("audio-separation runtime inputs escape managed release storage")
    else:
        support = Path(__file__).resolve().parents[1]
    lock = support / LOCK_NAME
    artifact_path = support / ARTIFACT_NAME
    if any(path.is_symlink() or not path.is_file() for path in (lock, artifact_path)):
        raise ValueError("audio-separation lock inputs are unavailable")
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    wheel = support / artifact.get("demucs_wheel", {}).get("file", "")
    if (artifact.get("format") != "montage-separation-runtime-artifacts-1"
            or artifact.get("transitive_lock", {}).get("file") != LOCK_NAME
            or artifact["transitive_lock"].get("sha256") != hashlib.sha256(lock.read_bytes()).hexdigest()
            or wheel.is_symlink() or not wheel.is_file()
            or artifact["demucs_wheel"].get("sha256") != hashlib.sha256(wheel.read_bytes()).hexdigest()):
        raise ValueError("audio-separation lock or reviewed Demucs wheel differs from its manifest")
    return lock, wheel.parent, artifact


def locked_packages(lock: Path) -> dict[str, dict[str, str]]:
    result = {}
    pattern = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+_-]*) --hash=sha256:([0-9a-f]{64})")
    for raw in lock.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = pattern.fullmatch(line)
        if match is None:
            raise ValueError("audio-separation lock must contain one fixed version and SHA-256 per line")
        name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        value = {"version": match.group(2), "sha256": match.group(3)}
        if name in result and result[name] != value:
            raise ValueError("audio-separation lock contains a duplicate package")
        result[name] = value
    if not result or any(result.get(name, {}).get("version") != version for name, version in PACKAGES.items()):
        raise ValueError("audio-separation lock differs from direct package pins")
    return result


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def clean_environment() -> dict:
    result = {key: value for key, value in os.environ.items()
              if key not in {"PYTHONPATH", "PYTHONHOME", "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD"}
              and not key.startswith("PIP_")}
    result.update(PIP_CONFIG_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1")
    return result


def runtime(workspace: Path) -> dict:
    pointer = workspace / "audio_separation/runtime-current.json"
    if not pointer.is_file() or pointer.is_symlink():
        raise ValueError("prepare the optional local audio-separation runtime before removing vocals")
    record = json.loads(pointer.read_text(encoding="utf-8"))
    root = Path(record["runtime_root"])
    parent = (workspace / ".montage-release/runtimes/audio-separation").resolve()
    if (record.get("format") not in {LEGACY_RUNTIME_FORMAT, RUNTIME_FORMAT}
            or record.get("packages") != PACKAGES
            or record.get("model_file") != MODEL_FILE or not root.is_absolute()
            or not parent.is_relative_to(workspace.resolve())
            or root.is_symlink() or root.resolve().parent != parent
            or json.loads((root / "RUNTIME.json").read_text()) != record
            or not (root / "bin/python").is_file() or not (root / "pyvenv.cfg").is_file()
            or not (root / "models" / MODEL_FILE).is_file()
            or (root / "models" / MODEL_FILE).is_symlink()):
        raise ValueError("optional audio-separation runtime is incomplete or differs from its preparation")
    if record["format"] == RUNTIME_FORMAT:
        lock, _, artifact = runtime_inputs(workspace)
        resolved = {name: item["version"] for name, item in locked_packages(lock).items()}
        if (record.get("lock_sha256") != hashlib.sha256(lock.read_bytes()).hexdigest()
                or record.get("resolved_packages") != resolved
                or record.get("demucs_wheel_sha256") != artifact["demucs_wheel"]["sha256"]):
            raise ValueError("optional audio-separation runtime differs from the active release lock")
    return record


def inspect_runtime(workspace: Path) -> dict:
    pointer = workspace / "audio_separation/runtime-current.json"
    if not pointer.exists() and not pointer.is_symlink():
        return {"available": False, "message": "尚未准备本地音轨分离组件。需要单独下载依赖和模型，不会改变现有剪辑环境。"}
    record = runtime(workspace)
    return {"available": True, "runtime_root": record["runtime_root"],
            "message": "本地分离组件已配置；实际运行时检查模型与输出。伴奏可能仍有旁白或环境声，需要试听。"}


def setup_runtime(workspace: Path, base_python: Path, *, allow_downloads: bool = False) -> dict:
    """Prepare a new owned venv/model; atomically select it only on success."""
    if allow_downloads is not True:
        raise ValueError("optional separator package/model downloads require explicit confirmation")
    workspace = workspace.resolve()
    lock, wheelhouse, artifact = runtime_inputs(workspace)
    selected = locked_packages(lock)
    resolved = {name: item["version"] for name, item in selected.items()}
    parent = workspace / ".montage-release/runtimes/audio-separation"
    store = workspace / "audio_separation"
    if (store.is_symlink() or (store / "runtime-current.json").is_symlink()
            or parent.is_symlink() or not parent.resolve().is_relative_to(workspace)):
        raise ValueError("audio-separation storage must remain inside the selected workspace")
    parent.mkdir(parents=True, exist_ok=True)
    root = parent / uuid.uuid4().hex
    root.mkdir()
    log = root / "setup.log"
    record = {"format": RUNTIME_FORMAT, "runtime_root": str(root), "packages": PACKAGES,
              "model": MODEL, "model_file": MODEL_FILE, "model_url": MODEL_URL,
              "device": "cpu", "log_path": str(log),
              "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
              "resolved_packages": resolved,
              "demucs_wheel_sha256": artifact["demucs_wheel"]["sha256"]}
    try:
        with log.open("w", encoding="utf-8") as output:
            commands = [
                [str(base_python), "-I", "-B", "-m", "venv", str(root)],
                [str(root / "bin/python"), "-I", "-B", "-m", "pip", "install",
                 "--disable-pip-version-check", "--no-input", "--only-binary=:all:",
                 "--require-hashes", "--find-links", str(wheelhouse),
                 "--index-url", "https://pypi.org/simple", "-r", str(lock)],
                [str(root / "bin/python"), "-I", "-B", "-m", "pip", "check"],
            ]
            for command in commands:
                result = subprocess.run(command, env=clean_environment(), stdout=output,
                                        stderr=subprocess.STDOUT, timeout=1800)
                if result.returncode:
                    raise ValueError(f"audio-separation setup exited {result.returncode}; log: {log}")
            code = ("import json,importlib.metadata as m; import torch,torchaudio,soundfile; "
                    "from demucs.htdemucs import HTDemucs; "
                    "print(json.dumps({n:m.version(n) for n in " + repr(sorted(resolved)) + "}))")
            result = subprocess.run([str(root / "bin/python"), "-I", "-B", "-c", code],
                                    env=clean_environment(), capture_output=True, text=True, timeout=90)
            output.write(result.stdout + result.stderr)
            if result.returncode or json.loads(result.stdout) != resolved:
                raise ValueError(f"audio-separation packages failed their import/version check; log: {log}")
        models = root / "models"
        models.mkdir()
        partial = models / (MODEL_FILE + ".partial")
        digest = hashlib.sha256()
        with urllib.request.urlopen(MODEL_URL, timeout=60) as response, partial.open("xb") as target:
            while chunk := response.read(1024 * 1024):
                target.write(chunk)
                digest.update(chunk)
        # One checksum on acquisition of this new official checkpoint, using the
        # upstream filename's checksum. No model/source sweeps on inference.
        if not digest.hexdigest().startswith("8726e21a"):
            raise ValueError("downloaded Demucs checkpoint differs from its upstream checksum")
        partial.rename(models / MODEL_FILE)
        with log.open("a", encoding="utf-8") as output:
            checked = subprocess.run([str(root / "bin/python"), "-I", "-B", str(Path(__file__).resolve()),
                                      "check-model", "--runtime", str(root)],
                                     env=clean_environment(), stdout=output, stderr=subprocess.STDOUT, timeout=90)
        if checked.returncode:
            raise ValueError(f"downloaded audio model could not be loaded locally; log: {log}")
        write_json(root / "RUNTIME.json", record)
        store.mkdir(exist_ok=True)
        staging = store / ("runtime-" + uuid.uuid4().hex + ".json")
        write_json(staging, record)
        os.replace(staging, store / "runtime-current.json")
        return record
    except BaseException as error:
        write_json(root / "SETUP_FAILED.json", {"error": str(error), "log_path": str(log)})
        raise


def validate_outputs(output: Path, expected_frames: int) -> dict:
    """Check the exact two float-WAV outputs; never accept old/missing stems."""
    from scripts.openmontage_audio import audio_probe
    result = {}
    for name in ("vocals", "accompaniment"):
        path = output / (name + ".wav")
        if path.is_symlink() or not path.is_file():
            raise ValueError("separator did not produce both new local stems")
        probe = audio_probe(path)
        if (probe["sample_rate"] != 44100 or probe["channels"] != 2
                or probe["codec"] != "pcm_f32le"
                or abs(probe["duration_seconds"] * 44100 - expected_frames) > 1):
            raise ValueError("separated stem does not match the input sample range")
        result[name] = {"path": str(path), "probe": probe}
    return result


def separate_audio(workspace: Path, source: Path, output: Path) -> dict:
    from scripts.openmontage_audio import audio_probe, run_command
    source = source.resolve()
    before = source.stat()
    audio_probe(source)
    record = runtime(workspace)
    # mkdir without exist_ok: reuse/overwrite of any earlier attempt is refused.
    output.mkdir()
    operation = {"format": FORMAT, "status": "started", "source_path": str(source),
                 "model": MODEL, "model_file": MODEL_FILE, "demucs_version": PACKAGES["demucs"],
                 "device": "cpu", "shifts": 0, "overlap": 0.25,
                 "audio_review": "audio_not_reviewed", "final_film": False,
                 "meaning": "Sum of drums, bass and other; speech or ambience may remain.",
                 "receipt_path": str(output / "operation.json")}
    write_json(output / "operation.json", operation)
    try:
        decoded = output / "input.wav"
        run_command(["ffmpeg", "-v", "error", "-n", "-i", str(source), "-vn", "-ar", "44100",
                     "-ac", "2", "-c:a", "pcm_f32le", str(decoded)])
        expected_frames = round(audio_probe(decoded)["duration_seconds"] * 44100)
        command = [str(Path(record["runtime_root"]) / "bin/python"), "-I", "-B", str(Path(__file__).resolve()),
                   "worker", "--runtime", record["runtime_root"], "--output", str(output.resolve())]
        with (output / "worker.log").open("w", encoding="utf-8") as log:
            completed = subprocess.run(command, env=clean_environment(), stdout=log,
                                       stderr=subprocess.STDOUT, timeout=3600)
        if completed.returncode:
            raise ValueError(f"local separator exited {completed.returncode}; inspect {output / 'worker.log'}")
        metrics = json.loads((output / "worker-result.json").read_text())
        if (metrics["sources"] != SOURCE_NAMES or metrics["sample_rate"] != 44100
                or type(metrics["frames"]) is not int or metrics["frames"] != expected_frames):
            raise ValueError("separator returned unexpected model sources or sample rate")
        stems = validate_outputs(output, expected_frames)
        after = source.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("source audio changed during local separation")
        operation.update(status="separated_candidates_not_reviewed", stems=stems, metrics=metrics)
        write_json(output / "operation.json", operation)
        return operation
    except BaseException as error:
        operation.update(status="failed_requires_inspection", error=str(error))
        write_json(output / "operation.json", operation)
        raise


def load_fixed_model(root: Path):
    import numpy as np
    import torch
    from demucs.htdemucs import HTDemucs
    from demucs.states import load_model

    actual = {name: importlib.metadata.version(name) for name in PACKAGES}
    if actual != PACKAGES:
        raise ValueError("separator worker packages differ from the selected runtime")
    # Never enable unrestricted pickle loading to accommodate an old checkpoint.
    with torch.serialization.safe_globals([HTDemucs, Fraction, np.dtype, np.dtypes.Float64DType,
                                           (np._core.multiarray.scalar, "numpy.core.multiarray.scalar")]):
        package = torch.load(root / "models" / MODEL_FILE, map_location="cpu", weights_only=True)
    if package["klass"] is not HTDemucs:
        raise ValueError("separator checkpoint has an unexpected model class")
    model = load_model(package, strict=True).cpu().eval()
    if list(model.sources) != SOURCE_NAMES or model.samplerate != 44100 or model.audio_channels != 2:
        raise ValueError("separator checkpoint does not match the fixed stereo four-source model")
    return model


def worker(root: Path, output: Path) -> None:
    """Fixed tensor adapter; upstream inference, restricted checkpoint loading."""
    import numpy as np
    import soundfile as sf
    import torch
    from demucs.apply import apply_model

    model = load_fixed_model(root)
    values, rate = sf.read(output / "input.wav", dtype="float32", always_2d=True)
    if rate != 44100 or values.shape[1] != 2 or len(values) < 2 or not np.isfinite(values).all():
        raise ValueError("separator input must be finite stereo 44100 Hz audio")
    wav = torch.from_numpy(values.T.copy())
    reference = wav.mean(0)
    mean, std = reference.mean(), reference.std()
    if not math.isfinite(float(std)) or float(std) <= 1e-8:
        raise ValueError("reference excerpt has no separable audio variation")
    torch.set_num_threads(min(8, os.cpu_count() or 1))
    with torch.inference_mode():
        sources = apply_model(model, ((wav - mean) / std)[None], device="cpu", shifts=0,
                              split=True, overlap=0.25, progress=True, num_workers=0)[0]
        sources = sources * std + mean
    if tuple(sources.shape) != (4, 2, len(values)) or not torch.isfinite(sources).all():
        raise ValueError("separator output is incomplete or non-finite")
    vocals = sources[3]
    accompaniment = sources[:3].sum(0)
    for name, samples in (("vocals", vocals), ("accompaniment", accompaniment)):
        sf.write(output / (name + ".wav"), samples.T.numpy(), 44100, subtype="FLOAT")
    write_json(output / "worker-result.json", {"sources": list(model.sources), "sample_rate": rate,
               "frames": len(values), "channels": 2,
               "vocals_rms": float(vocals.square().mean().sqrt()),
               "accompaniment_rms": float(accompaniment.square().mean().sqrt())})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup")
    setup.add_argument("--workspace", type=Path, required=True)
    setup.add_argument("--base-python", type=Path, required=True)
    setup.add_argument("--allow-downloads", action="store_true")
    task = commands.add_parser("worker")
    task.add_argument("--runtime", type=Path, required=True)
    task.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("check-model")
    check.add_argument("--runtime", type=Path, required=True)
    arguments = parser.parse_args()
    if arguments.command == "setup":
        print(json.dumps(setup_runtime(arguments.workspace, arguments.base_python,
                                     allow_downloads=arguments.allow_downloads), ensure_ascii=False))
    elif arguments.command == "worker":
        worker(arguments.runtime, arguments.output)
    else:
        load_fixed_model(arguments.runtime)
        print(json.dumps({"model": MODEL, "model_file": MODEL_FILE, "status": "loaded_local_weights_only"}))


if __name__ == "__main__":
    main()
