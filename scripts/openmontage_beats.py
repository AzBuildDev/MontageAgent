"""Local beat-event estimation from the already prepared soundtrack.

OpenMontage provides music preparation/energy/mixing, but no beat tracker.
Librosa supplies event estimation; this does not establish listening approval.
"""
from __future__ import annotations

from pathlib import Path
import subprocess

SAMPLE_RATE = 22050
HOP_LENGTH = 256
METHOD = "librosa_0_11_onset_tempo_dp"


def detect_beats(soundtrack: Path) -> dict:
    try:
        import librosa
        import numpy as np
    except ImportError as error:
        raise ValueError("节拍检测依赖未安装。请在 App 使用的 Python 环境安装 requirements-macos-beats.txt；原节奏保留。") from error
    result = subprocess.run(["ffmpeg", "-v", "error", "-i", str(soundtrack), "-vn",
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "pipe:1"],
        capture_output=True, timeout=180)
    if result.returncode:
        raise ValueError("prepared soundtrack beat decoding failed: " + result.stderr.decode(errors="replace")[-3000:])
    samples = np.frombuffer(result.stdout, dtype="<f4")
    if samples.size == 0 or not np.isfinite(samples).all():
        raise ValueError("prepared soundtrack has no finite decoded audio")
    onset = librosa.onset.onset_strength(y=samples, sr=SAMPLE_RATE, hop_length=HOP_LENGTH)
    tempo, frames = librosa.beat.beat_track(onset_envelope=onset, sr=SAMPLE_RATE,
        hop_length=HOP_LENGTH, trim=True)
    bpm = float(np.asarray(tempo).reshape(-1)[0])
    times = librosa.frames_to_time(frames, sr=SAMPLE_RATE, hop_length=HOP_LENGTH)
    peak = float(onset.max()) if onset.size else 0.0
    events = [{"time_seconds": float(time), "onset_strength": float(onset[frame] / peak)}
        for frame, time in zip(frames, times) if peak > 0 and 0 < time < samples.size / SAMPLE_RATE]
    if len(events) < 3 or not np.isfinite(bpm) or bpm <= 0:
        raise ValueError("未检测到足够节拍点；保留原节奏，可使用能量调整或换一段音乐。")
    return {"method": METHOD, "librosa_version": librosa.__version__, "estimated_bpm": bpm,
        "sample_rate": SAMPLE_RATE, "hop_length": HOP_LENGTH,
        "analysis_resolution_seconds": HOP_LENGTH / SAMPLE_RATE,
        "duration_seconds": samples.size / SAMPLE_RATE, "events": events,
        "accuracy": "estimated_events_not_verified_audible_beats", "audio_review": "audio_not_reviewed"}
