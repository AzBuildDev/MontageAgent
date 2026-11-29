"""Exact live FCPXML source clocks for the separate local assembly route.

Resolve's integer source getters can truncate embedded timecodes. Keep their
raw projections for the MCP capture binding; validate the actual cut clock with
rational FCPXML times, source identity and the freshly imported native rates.
The existing Windows/native integer-frame acceptance path is unchanged.
"""
from __future__ import annotations

import hashlib
import math
import os
import stat
import uuid
import wave
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from urllib.parse import unquote, urlparse

SOURCE_CLOCK_POLICY = {"format": "openmontage-local-source-clock-1",
    "quantization": "source_ceiling_timeline_floor",
    "rate_basis": "freshly_imported_resolve_media",
    "range_proof": "exact_live_fcpxml"}


def native_rate(value) -> Fraction:
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid native source clock rate")
    for label, rate in ((23.976, Fraction(24000, 1001)), (29.97, Fraction(30000, 1001)),
                        (47.952, Fraction(48000, 1001)), (59.94, Fraction(60000, 1001)),
                        (119.88, Fraction(120000, 1001))):
        if value == label:
            return rate
    return Fraction(str(value))


def _time(value: str) -> Fraction:
    if not isinstance(value, str) or not value.endswith("s"):
        raise ValueError("native FCPXML time is missing")
    return Fraction(value[:-1])


def pcm_sample_clock(path: Path) -> dict:
    """Read the actual local PCM payload, never a rounded container duration."""
    if (not path.is_absolute() or path.resolve() != path or path.is_symlink()
            or path.suffix.lower() != ".wav"):
        raise ValueError("audio sample clock requires an original regular local WAV")
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 2 * 1024**3:
        raise ValueError("audio sample clock WAV is not a bounded regular file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
            raise ValueError("audio sample clock source changed while opening")
        with wave.open(stream, "rb") as audio:
            rate, channels, width, frames = (audio.getframerate(), audio.getnchannels(),
                                           audio.getsampwidth(), audio.getnframes())
            if (rate != 48000 or channels != 2 or width not in (2, 3, 4)
                    or audio.getcomptype() != "NONE" or frames <= 0):
                raise ValueError("audio sample clock requires measured 48 kHz stereo PCM")
            size = 0
            for block in iter(lambda: audio.readframes(65536), b""):
                size += len(block)
            if size != frames * channels * width:
                raise ValueError("audio sample clock PCM payload is truncated")
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
    latest = path.stat()
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
    if identity(before) != identity(after) or identity(before) != identity(latest):
        raise ValueError("audio sample clock source changed while reading")
    return {"sample_rate": rate, "sample_frames": frames, "channels": channels,
            "sample_width": width, "duration": str(Fraction(frames, rate)),
            "file_sha256": digest, "size_bytes": before.st_size}


def _verify_audio_end_quantization(evidence: dict | None, *, path: str, media_id: str,
                                   item_id: str, asset_duration: Fraction,
                                   source_start: Fraction, source_end: Fraction) -> None:
    if (not evidence or evidence.get("file_path") != path or evidence.get("media_pool_item_id") != media_id
            or evidence.get("timeline_item_id") != item_id or evidence.get("sample_rate") != 48000
            or evidence.get("channels") != 2 or evidence.get("sample_width") not in (2, 3, 4)
            or type(evidence.get("sample_frames")) is not int or evidence["sample_frames"] <= 0
            or not isinstance(evidence.get("file_sha256"), str) or len(evidence["file_sha256"]) != 64):
        raise ValueError("native source clock audio attachment range is unverified")
    rate, frames = evidence["sample_rate"], evidence["sample_frames"]
    duration = Fraction(frames, rate)
    if Fraction(evidence["duration"]) != duration:
        raise ValueError("audio sample clock duration disagrees with PCM samples")
    half_sample = Fraction(1, 2 * rate)
    native_start = Fraction(str(evidence["native_source_start_seconds"]))
    native_end = Fraction(str(evidence["native_source_end_seconds"]))
    # All three representations must resolve to the same actual final sample.
    # Half-sample ties and even one complete extra/missing sample are rejected.
    if (source_start * rate != int(source_start * rate) or source_start < 0
            or source_start >= duration or abs(native_start - source_start) >= half_sample
            or any(abs(value - duration) >= half_sample for value in (asset_duration, source_end, native_end))):
        raise ValueError("native source clock audio endpoints do not share the measured PCM sample")


def verify_source_clock(xml: Path, shots: list, media: dict, structure: dict,
                        timeline_fps: float, native_ranges: list, *, audio_clock_evidence: dict | None = None,
                        retain_asset_origins: bool = False) -> list:
    """Verify exact cut ranges, optionally retaining their FCPXML origins.

    Retained origins describe this XML's exact seconds and relative frames.
    They do not infer a source timecode label, drop-frame convention, native
    Gallery metadata or export provenance. Existing callers keep the original
    output shape unless they explicitly request the additional evidence.
    """
    if type(retain_asset_origins) is not bool:
        raise ValueError("source clock origin retention requires an explicit boolean")
    from scripts.direct_v2_resolve import source_frames
    if xml.is_symlink() or not xml.is_file() or xml.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("native FCPXML proof must be a bounded regular file")
    root = ET.parse(xml).getroot()
    resources = root.find("resources")
    if root.tag != "fcpxml" or resources is None:
        raise ValueError("native source clock proof is not FCPXML")
    ids = [r.get("id") for r in resources]
    if None in ids or len(ids) != len(set(ids)):
        raise ValueError("native source clock resource IDs are ambiguous")
    resources = {r.get("id"): r for r in resources}
    sequences = root.findall(".//sequence")
    if len(sequences) != 1:
        raise ValueError("native source clock requires one sequence")
    sequence = sequences[0]
    spines = sequence.findall("spine")
    if len(spines) != 1 or len(root.findall(".//spine")) != 1 or root.findall(".//timeMap"):
        raise ValueError("native source clock requires one normal-speed primary spine")
    clips = list(spines[0])
    tracks = structure["tracks"]["video"]["tracks"]
    if len(tracks) != 1:
        raise ValueError("local assembly has unexpected video tracks")
    items = sorted(tracks[0]["items"], key=lambda x: x["start"])
    if len(clips) != len(shots) or len(items) != len(shots) or len(native_ranges) != len(shots):
        raise ValueError("native source clock shot coverage changed")
    timeline_rate = native_rate(timeline_fps)
    if _time(resources[sequence.get("format")].get("frameDuration")) != 1 / timeline_rate:
        raise ValueError("native source clock timeline rate changed")
    base = _time(sequence.get("tcStart"))
    if base != Fraction(structure["start_frame"], 1) / timeline_rate:
        raise ValueError("native source clock timeline origin changed")
    cursor = structure["start_frame"]
    qc = []
    audio_items = [item for track in structure.get("tracks", {}).get("audio", {}).get("tracks", [])
                   for item in track.get("items", [])]
    attached_audio_ids = set()
    for i, (shot, clip, item, native) in enumerate(zip(shots, clips, items, native_ranges)):
        if clip.tag not in ("clip", "asset-clip") or clip.get("enabled", "1") != "1" or clip.get("lane", "0") != "0":
            raise ValueError("native source clock contains an unsupported layer or disabled clip")
        for attached in clip.findall("clip") + clip.findall("asset-clip"):
            audio_asset = resources.get(attached.get("ref"))
            if (attached.tag != "asset-clip" or list(attached) or attached.get("enabled", "1") != "1"
                    or not str(attached.get("lane", "")).lstrip("-").isdigit()
                    or int(attached.get("lane", "0")) == 0
                    or audio_asset is None or audio_asset.tag != "asset"
                    or audio_asset.get("hasAudio") != "1" or audio_asset.get("hasVideo", "0") != "0"):
                raise ValueError("native source clock contains nested picture clips or unsupported attachments")
            reps = audio_asset.findall("media-rep")
            if len(reps) != 1 or reps[0].get("kind") != "original-media":
                raise ValueError("native source clock audio attachment lacks original media")
            uri = urlparse(reps[0].get("src", ""))
            if uri.scheme != "file" or uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
                raise ValueError("native source clock audio attachment is not local")
            path = unquote(uri.path)
            audio_media = media.get(path)
            record = _time(clip.get("offset")) + _time(attached.get("offset")) - _time(clip.get("start"))
            duration = _time(attached.get("duration"))
            source_start = _time(attached.get("start")) - _time(audio_asset.get("start"))
            if audio_media is None or duration <= 0 or source_start < 0:
                raise ValueError("native source clock audio attachment range is unverified")
            rate = native_rate(audio_media["fps"])
            matches = [row for row in audio_items if row.get("file_path") == path
                       and row.get("media_pool_item_id") == audio_media["id"]
                       and row.get("file_exists") is True
                       and Fraction(row["start"], 1) == record * timeline_rate
                       and Fraction(row["duration"], 1) == duration * timeline_rate
                       and row["end"] == row["start"] + row["duration"]
                       and Fraction(row["source_start"], 1) == source_start * rate
                       and Fraction(row["source_end"], 1) == (source_start + duration) * rate]
            if len(matches) != 1 or not matches[0].get("timeline_item_id") or matches[0]["timeline_item_id"] in attached_audio_ids:
                raise ValueError("native source clock audio attachment differs from native audio readback")
            if source_start + duration > _time(audio_asset.get("duration")):
                identity = matches[0]["timeline_item_id"]
                _verify_audio_end_quantization((audio_clock_evidence or {}).get(identity), path=path,
                    media_id=audio_media["id"], item_id=identity,
                    asset_duration=_time(audio_asset.get("duration")),
                    source_start=source_start, source_end=source_start + duration)
            attached_audio_ids.add(matches[0]["timeline_item_id"])
        videos = clip.findall("video")
        ref = clip.get("ref") if clip.tag == "asset-clip" else (videos[0].get("ref") if len(videos) == 1 else None)
        asset = resources.get(ref)
        if asset is None or asset.tag != "asset" or asset.get("hasVideo") != "1":
            raise ValueError("native source clock has no unambiguous video asset")
        reps = asset.findall("media-rep")
        if len(reps) != 1 or reps[0].get("kind") != "original-media":
            raise ValueError("native source clock requires the original local source")
        uri = urlparse(reps[0].get("src", ""))
        if uri.scheme != "file" or uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
            raise ValueError("native source clock media URI is not local")
        source = Path(unquote(uri.path))
        if str(source) != shot["source_path"]:
            raise ValueError("native source clock source identity changed")
        row = media[shot["source_path"]]
        rate = native_rate(row["fps"])
        if _time(resources[asset.get("format")].get("frameDuration")) != 1 / rate:
            raise ValueError("native source clock media rate changed")
        start, end = source_frames(shot, float(row["fps"]))
        length = math.floor(Fraction(end - start, 1) * timeline_rate / rate)
        if length <= 0 or end > int(row["frames"]):
            raise ValueError("native source clock cut exceeds the available source")
        relative_start = (_time(clip.get("start")) - _time(asset.get("start"))) * rate
        duration = _time(clip.get("duration"))
        if relative_start != start or duration != Fraction(length, 1) / timeline_rate:
            raise ValueError("native source clock range or duration differs from the declared quantization")
        if (_time(clip.get("offset")) != Fraction(cursor, 1) / timeline_rate
                or item["start"] != cursor or item["end"] != cursor + length or item["duration"] != length
                or item["media_pool_item_id"] != row["id"] or native["timeline_item_id"] != item["timeline_item_id"]):
            raise ValueError("native source clock layout or item identity changed")
        actual_end = relative_start + duration * rate
        if actual_end > end:
            raise ValueError("native source clock extends beyond the requested source interval")
        qc.append({"timeline_item_id": item["timeline_item_id"], "source_start": start,
            "source_end": math.floor(actual_end), "actual_duration_frames": length,
            "source_clock": {"format": SOURCE_CLOCK_POLICY["format"], "source_rate": str(rate),
                "timeline_rate": str(timeline_rate), "source_start": str(relative_start),
                "source_end": str(actual_end), "requested_source_end": end,
                "native_getter_projection": native}})
        if retain_asset_origins:
            qc[-1]["source_clock"]["asset_origin"] = {
                "format": "openmontage-fcpxml-asset-origin-1",
                "asset_id": ref, "asset_format_id": asset.get("format"),
                "source_path": str(source), "media_pool_item_id": row["id"],
                "timeline_item_id": item["timeline_item_id"],
                "asset_start_seconds": str(_time(asset.get("start"))),
                "clip_start_seconds": str(_time(clip.get("start"))),
                "asset_origin_frames": str(_time(asset.get("start")) * rate),
                "absolute_clip_start_frames": str(_time(clip.get("start")) * rate),
                "source_timecode_inferred": False,
                "native_gallery_metadata_verified": False,
            }
        cursor += length
    if attached_audio_ids != {row.get("timeline_item_id") for row in audio_items}:
        raise ValueError("native source clock audio attachment coverage changed")
    if (cursor != structure["end_frame"] or _time(sequence.get("duration")) != Fraction(cursor - structure["start_frame"], 1) / timeline_rate):
        raise ValueError("native source clock ending changed")
    return qc


async def capture_source_clock(call, output: Path, shots: list, media: dict, structure: dict,
                               timeline_fps: float, native_ranges: list) -> tuple[list, dict]:
    output.mkdir(parents=True, exist_ok=True)
    destination = output / ("native-source-clock-" + uuid.uuid4().hex + ".fcpxml")
    result = await call("timeline", "export", {"path": str(destination), "format": "fcpxml"})
    if result.get("success") is not True or destination.is_symlink():
        raise ValueError("Resolve did not export the native source clock")
    # Resolve 21.1 exports a package containing Info.fcpxml for this format.
    xml = destination / "Info.fcpxml" if destination.is_dir() else destination
    audio_clocks = {}
    # Do not impose prepared-WAV constraints on audio whose XML range is
    # already exact. This additional evidence only resolves an actual overrun.
    if xml.is_symlink() or not xml.is_file() or xml.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("native FCPXML proof must be a bounded regular file")
    tree = ET.parse(xml).getroot()
    assets = {asset.get("id"): asset for asset in tree.findall("resources/asset")}
    overrun_paths = set()
    for attached in tree.findall(".//spine/*/asset-clip"):
        asset = assets.get(attached.get("ref"))
        if asset is None or asset.get("hasAudio") != "1" or asset.get("hasVideo", "0") != "0":
            continue
        if _time(attached.get("start")) - _time(asset.get("start")) + _time(attached.get("duration")) > _time(asset.get("duration")):
            reps = asset.findall("media-rep")
            if len(reps) == 1:
                overrun_paths.add(unquote(urlparse(reps[0].get("src", "")).path))
    for track in structure.get("tracks", {}).get("audio", {}).get("tracks", []):
        for index, item in enumerate(track.get("items", [])):
            # Exact PCM evidence is only needed for the local prepared-WAV
            # representation. Other audio retains the existing exact XML rule.
            path = Path(item.get("file_path", ""))
            if str(path) not in overrun_paths or path.suffix.lower() != ".wav":
                continue
            locator = {"track_type": "audio", "track_index": track["track_index"], "item_index": index}
            identity = (await call("timeline_item", "get_unique_id", locator))["id"]
            if identity != item["timeline_item_id"]:
                raise ValueError("audio sample clock timeline item changed")
            audio_clocks[identity] = {**pcm_sample_clock(path), "file_path": str(path),
                "media_pool_item_id": item["media_pool_item_id"], "timeline_item_id": identity,
                "native_source_start_seconds": (await call("timeline_item", "get_source_start_time", locator))["time"],
                "native_source_end_seconds": (await call("timeline_item", "get_source_end_time", locator))["time"]}
    qc = verify_source_clock(xml, shots, media, structure, timeline_fps, native_ranges,
                             audio_clock_evidence=audio_clocks)
    return qc, {"policy": SOURCE_CLOCK_POLICY, "xml_path": str(xml),
        "xml_sha256": hashlib.sha256(xml.read_bytes()).hexdigest(), "shot_count": len(qc),
        "audio_sample_clocks": audio_clocks}
