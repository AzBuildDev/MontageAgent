"""Create a portable HEVC file from the verified native delivery, without reopening Resolve."""
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from scripts.resolve_task_backend import _task_lock
from scripts.source_color_receipts import publish_json, read_object_with_sha

RECEIPT = "portable-hevc.json"
OUTPUT = "Film-HEVC.mp4"
FOLDER = "portable-hevc"
REC709_REEXPORT_FOLDER = "portable-hevc-rec709"


def _sdr_rec709(video):
    return all(video.get(key) == "bt709" for key in ("color_primaries", "color_transfer", "color_space"))


def _hash(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _probe(path):
    command = ["ffprobe", "-v", "error", "-show_entries",
               "stream=codec_type,codec_name,width,height,nb_frames,avg_frame_rate,pix_fmt,color_primaries,color_transfer,color_space,channels,duration:format=duration",
               "-of", "json", str(path)]
    details = json.loads(subprocess.run(command, capture_output=True, check=True, timeout=60).stdout)
    videos = [row for row in details["streams"] if row["codec_type"] == "video"]
    audio = [row for row in details["streams"] if row["codec_type"] == "audio"]
    if len(videos) != 1 or len(audio) > 1:
        raise ValueError("压缩交付需要一条已核验的视频轨和至多一条混合音轨。")
    return videos[0], audio[0] if audio else None, float(details["format"]["duration"])


def _aac_packet_clock(path):
    command = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets",
               "-show_entries", "packet=pts_time,duration_time,data_hash", "-show_data_hash", "sha256",
               "-of", "compact=p=0:nk=1", str(path)]
    raw = subprocess.run(command, capture_output=True, check=True, timeout=60).stdout
    first, _, _ = raw.partition(b"\n")
    if not first or len(raw) > 8 * 1024 * 1024 or b"SHA256:" not in first:
        raise ValueError("无法核对 AAC 数据包及其时间戳。")
    return hashlib.sha256(raw).hexdigest(), max(Fraction(0), -Fraction(first.split(b"|", 1)[0].decode()))


def _check_export(reference, encoded, *, hdr, verified_aac_padding=0):
    source, source_audio, source_duration = reference
    target, target_audio, target_duration = encoded
    rate = Fraction(source["avg_frame_rate"])
    audio_matches = target_audio is None if source_audio is None else (
        target_audio is not None and target_audio["codec_name"] == "aac"
        and target_audio["channels"] == source_audio["channels"]
    )
    duration_delta = source_duration - target_duration
    duration_ok = (abs(duration_delta) <= max(float(1 / rate), .025)
                   or (verified_aac_padding > 0 and source.get("duration") == target.get("duration")
                       and source.get("duration") is not None
                       and abs(duration_delta - float(verified_aac_padding)) <= .001))
    if (target["codec_name"] != "hevc" or not audio_matches
            or any(target[key] != source[key] for key in ("width", "height", "nb_frames"))
            or Fraction(target["avg_frame_rate"]) != rate
            or not duration_ok):
        raise ValueError("压缩输出的帧率、帧数、画幅、声道或时长与已核验成片不一致。")
    if hdr and (target.get("pix_fmt") != "yuv420p10le" or target.get("color_primaries") != "bt2020"
                or target.get("color_transfer") != "smpte2084" or target.get("color_space") != "bt2020nc"):
        raise ValueError("HEVC 输出没有保留 10 位 Rec.2020 PQ。")
    if not hdr and (target.get("pix_fmt") != "yuv420p" or not _sdr_rec709(target)):
        raise ValueError("SDR HEVC 输出缺少 Rec.709 色彩标记。")
    return str(rate)



def _check_export_pixels(reference, encoded, *, hdr, rate, frame_count):
    """Check every aligned frame against the native reference in video code values."""
    rate = Fraction(rate)
    if rate <= 0 or frame_count <= 0:
        raise ValueError("压缩输出缺少可对齐的画面时间轴。")
    pixel_format = "yuv444p10le" if hdr else "yuv444p"
    clock = f"settb=expr=1/{rate.numerator},setpts=N*{rate.denominator}"
    format_frame = f"scale=192:108:flags=area:out_range=full,format={pixel_format},{clock}"
    filters = (f"[0:v:0]{format_frame}[reference];[1:v:0]{format_frame}[portable];"
               "[reference][portable]psnr=stats_file=-:shortest=1[checked]")
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(reference), "-i", str(encoded),
               "-filter_complex_threads", "2", "-filter_complex", filters,
               "-map", "[checked]", "-fps_mode", "passthrough", "-f", "null", os.devnull]
    raw = subprocess.run(command, capture_output=True, check=True, timeout=600).stdout
    if len(raw) > frame_count * 256:
        raise ValueError("压缩输出的像素验收记录过大。")
    lines = raw.splitlines()
    if len(lines) != frame_count:
        raise ValueError("压缩输出的像素验收帧数与母版不一致。")
    # Normalize 10-bit squared error to equivalent 8-bit code values. The
    # 38 dB floor allows HEVC quantization while rejecting a systematic shift.
    scale = (1023 / 255) ** 2 if hdr else 1
    maximum_mse = 255 ** 2 / 10 ** (38 / 10)
    worst = {"mse_y": 0.0, "mse_u": 0.0, "mse_v": 0.0}
    for frame, line in enumerate(lines, 1):
        try:
            fields = dict(pair.split(b":", 1) for pair in line.split())
            if int(fields[b"n"]) != frame:
                raise ValueError("nonsequential frame")
            errors = {plane: float(fields[plane.encode("ascii")]) / scale for plane in worst}
        except (KeyError, ValueError) as error:
            raise ValueError("压缩输出的像素验收记录无效。") from error
        if any(not 0 <= value <= maximum_mse for value in errors.values()):
            raise ValueError(f"压缩输出第 {frame} 帧的亮度或色度与已核验母版不一致。")
        for plane, value in errors.items():
            worst[plane] = max(worst[plane], value)
    return {"compared_frames": frame_count, "minimum_plane_psnr_db": 38,
            "maximum_plane_mse_8bit": {plane: round(value, 4) for plane, value in worst.items()}}

def compact_export_state(job, digest):
    corrected = job / REC709_REEXPORT_FOLDER
    folder = corrected if (corrected / RECEIPT).exists() else job / FOLDER
    proof_path = folder / RECEIPT
    if not proof_path.exists():
        return {}
    proof, _ = read_object_with_sha(proof_path)
    output = folder / OUTPUT
    if (proof["plan_sha256"] != digest or proof["output_path"] != str(output)
            or output.resolve(strict=True) != output
            or (output.stat().st_size, output.stat().st_mtime_ns) != (proof["bytes"], proof["mtime_ns"])):
        raise ValueError("已发布的 H.265 交付副本或其任务绑定已变化。")
    return {"compact_delivery_path": str(output), "compact_delivery_receipt_path": str(proof_path)}


def export_compact_delivery(workspace, plan_path, digest):
    from scripts.openmontage_preview import final_state, load_job
    from scripts.resolve_hdr_managed_creative import hdr_creative_stage, hdr_dolby_stage

    job, plan, receipt = load_job(workspace, plan_path, digest)
    intent = plan.get("finishing_intent", {})
    if intent.get("export_format") not in (None, "hevc"):
        raise ValueError("本任务选择了其他编码。")
    hdr = intent.get("delivery") == "dolby_vision"
    with _task_lock(job):
        state = compact_export_state(job, digest)
        target = job / FOLDER
        if state:
            result, _ = read_object_with_sha(Path(state["compact_delivery_receipt_path"]))
            prior_output = Path(result["output_path"])
            if _hash(prior_output) != result["sha256"]:
                raise ValueError("已导出的 H.265 文件内容已变化。")
            if hdr or _sdr_rec709(_probe(prior_output)[0]):
                return result
            target = job / REC709_REEXPORT_FOLDER
        if hdr:
            state = hdr_dolby_stage(job, hdr_creative_stage(job, plan, receipt, digest), digest)
            if state.get("hdr_master_status") not in ("hdr_master_pending_playback", "hdr_master_playback_confirmed"):
                raise ValueError("先完成原生 PQ 母版和配套 Dolby Vision XML。")
            master, _ = read_object_with_sha(Path(state["hdr_master_receipt_path"]))
            source = Path(master["movie_path"])
            source_hash = master["movie_sha256"]
            metadata = {"hdr_output": "rec2020_pq", "archive_dolby_vision_xml": master["xml_path"]}
        else:
            state = final_state(job, digest)
            if state.get("final_status") not in ("rendered_pending_review", "completed") or not state.get("final_output"):
                raise ValueError("先完成并核验原生导出。")
            source = Path(state["final_output"])
            source_hash = _hash(source)
            metadata = {"hdr_output": None}
        if source.resolve(strict=True) != source or _hash(source) != source_hash:
            raise ValueError("已核验的源成片发生变化。")
        baseline = _probe(source)
        output = target / OUTPUT
        if os.path.lexists(target):
            raise ValueError("已有交付目录，等待核对。")
        with TemporaryDirectory(prefix="encode-hevc-", dir=job) as folder:
            encoded = Path(folder) / OUTPUT
            args = ["ffmpeg", "-nostdin", "-v", "error", "-n", "-i", str(source),
                    "-map", "0:v:0", "-fps_mode", "passthrough",
                    "-c:v", "libx265", "-preset", "fast", "-crf", "19", "-tag:v", "hvc1",
                    "-movflags", "+faststart" if hdr else "+faststart+write_colr"]
            copy_aac = baseline[1] is not None and baseline[1]["codec_name"] == "aac"
            if baseline[1] is not None:
                args += ["-map", "0:a:0", "-c:a", "copy"] if copy_aac else ["-map", "0:a:0", "-c:a", "aac", "-b:a", "192k"]
            if hdr:
                args += ["-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020",
                         "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
                         "-x265-params", "hdr10=1:repeat-headers=1:log-level=error"]
            else:
                # Frame-level metadata also supplies the MP4 color box when the native input has no transfer tag.
                args += ["-vf", "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709",
                         "-pix_fmt", "yuv420p", "-color_primaries", "bt709",
                         "-color_trc", "bt709", "-colorspace", "bt709", "-x265-params", "log-level=error"]
            subprocess.run(args + [str(encoded)], capture_output=True, check=True, timeout=1800)
            padding = 0
            if copy_aac:
                source_packets, padding = _aac_packet_clock(source)
                if _aac_packet_clock(encoded) != (source_packets, padding):
                    raise ValueError("压缩输出中既有 AAC 的数据包或时间戳发生变化。")
                metadata["audio_packet_sha256"] = source_packets
            rate = _check_export(baseline, _probe(encoded), hdr=hdr, verified_aac_padding=padding)
            pixels = _check_export_pixels(source, encoded, hdr=hdr, rate=rate,
                                          frame_count=int(baseline[0]["nb_frames"]))
            if _hash(source) != source_hash or (hdr and encoded.stat().st_size >= source.stat().st_size):
                raise ValueError("源成片身份已变化或 HDR 副本未实现压缩。")
            stamp = encoded.stat()
            proof = {"status": "hevc_delivery_ready", "output_path": str(output), "plan_sha256": digest,
                     "reference_sha256": source_hash, "frame_rate": rate, "sha256": _hash(encoded),
                     "bytes": stamp.st_size, "mtime_ns": stamp.st_mtime_ns, "pixel_check": pixels, **metadata}
            publish_json(Path(folder) / RECEIPT, proof)
            os.rename(folder, target)
        return proof
