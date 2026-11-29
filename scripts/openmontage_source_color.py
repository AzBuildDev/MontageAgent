"""Pure, conservative classification of independently collected source evidence.

The collector reads local files only; it never authors CSTs or approves grades.
Apple native labels are retained verbatim. The HDR target classifies inputs
for preflight and does not supply any transform or mastering approval.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import struct
import subprocess
import time
import xml.etree.ElementTree as ET

SDR_TARGET = "rec709_gamma24_sdr"
DOLBY_TARGET = "rec2100_pq_dolby_vision"
# Exact localized readback observed in the saved native source inspection.
# The vendor API passes these labels through; it does not publish an English
# inheritance enum. Do not infer aliases such as Project or Same as Project.
_OBSERVED_PROJECT_INHERITED_PAIRS = frozenset({("项目", "Gamma 2.4")})
_DJI_COLOR_MODES = {
    'mavic_4_pro': {'d_log':'dji_mavic_4_pro_dlog', 'dlog_m':'dji_mavic_4_pro_dlog_m'},
    'air_3s': {'dlog_m':'dji_air_3s_dlog_m'},
}


def _dji_capture_metadata(source, encoder):
    if encoder == 'DJI Air3s':
        model = 'air_3s'
    elif isinstance(encoder,str) and re.fullmatch(r'DJI Mavic4 Pro L[1-3][A-Z]', encoder):
        model = 'mavic_4_pro'
    else:
        return None
    metadata = {'model':model, 'mode':None, 'sidecar_sha256':None}
    paths = {}
    for suffix in ('.SRT','.srt'):
        path = source.with_suffix(suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            paths.setdefault((info.st_dev,info.st_ino),path)
    if len(paths)!=1:
        return metadata
    (identity, sidecar), = paths.items()
    with os.fdopen(os.open(sidecar,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW),'rb') as handle:
        before = os.fstat(handle.fileno())
        if (not stat.S_ISREG(before.st_mode) or (before.st_dev,before.st_ino)!=identity
                or not 0 < before.st_size <= 4*1024*1024):
            return metadata
        raw = handle.read(4*1024*1024+1)
        after = os.fstat(handle.fileno())
    stamp = lambda row: (row.st_dev,row.st_ino,row.st_size,row.st_mtime_ns,row.st_ctime_ns)
    if len(raw)!=before.st_size or stamp(before)!=stamp(after) or stamp(sidecar.lstat())!=stamp(after):
        raise ValueError('DJI recording sidecar changed during color detection')
    modes = set(re.findall(rb'\[color_md\s*:\s*([a-z0-9_]+)\s*\]',raw))
    if len(modes)==1:
        metadata.update(mode=modes.pop().decode('ascii'),sidecar_sha256=hashlib.sha256(raw).hexdigest())
    return metadata


def _fingerprint(path: Path) -> tuple[dict, tuple]:
    resolved = path.resolve(strict=True)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("source must be a regular file")
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
        after = os.fstat(source.fileno())
    identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    if (identity(before) != identity(after) or path.resolve(strict=True) != resolved
            or identity(path.stat()) != identity(after)):
        raise ValueError("source changed during fingerprint")
    return {"sha256": digest.hexdigest(), "size_bytes": after.st_size}, (str(resolved), *identity(after))


def _embedded_capture(path: Path) -> dict:
    """Bounded ISO-BMFF FullBox meta/xml reader; never searches mdat bytes."""
    limit, count, consumed = 1024 * 1024, 0, 0
    found, seen_ftyp, seen_meta = {}, False, False
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("source must be a regular file")
        total = info.st_size
        def read_at(offset, length):
            nonlocal consumed
            consumed += length
            if consumed > limit or offset < 0 or offset + length > total:
                raise ValueError("metadata read bound exceeded")
            source.seek(offset)
            data = source.read(length)
            if len(data) != length:
                raise ValueError("truncated ISO-BMFF metadata")
            return data
        def boxes(start, end, reader):
            nonlocal count
            offset = start
            while offset < end:
                count += 1
                if count > 1024 or end-offset < 8:
                    raise ValueError("invalid or excessive ISO-BMFF boxes")
                size, kind = struct.unpack(">I4s", reader(offset, 8))
                header = 8
                if size == 1:
                    if end-offset < 16:
                        raise ValueError("truncated extended box")
                    size = struct.unpack(">Q", reader(offset+8, 8))[0]
                    header = 16
                elif size == 0:
                    size = end-offset
                if size < header or size > end-offset:
                    raise ValueError("ISO-BMFF box exceeds parent bounds")
                yield kind, offset+header, size-header
                offset += size
        for kind, offset, size in boxes(0, total, read_at):
            if kind == b"ftyp":
                if seen_ftyp or size < 8 or size > 1024:
                    raise ValueError("invalid ISO-BMFF format box")
                brand = read_at(offset, size)[:4]
                if brand not in {b"XAVC", b"isom", b"iso2", b"mp41", b"mp42", b"qt  ", b"avc1", b"M4V ", b"MSNV"}:
                    raise ValueError("unsupported ISO-BMFF format brand")
                seen_ftyp = True
            elif kind == b"meta":
                if seen_meta or size < 4 or size > limit:
                    raise ValueError("duplicate or oversized metadata box")
                seen_meta = True
                data = read_at(offset, size)
                if data[:4] != b"\0"*4:
                    raise ValueError("unsupported metadata FullBox version")
                seen_xml = False
                for child, child_offset, child_size in boxes(4, len(data), lambda o,n: data[o:o+n]):
                    if child != b"xml ":
                        continue
                    if seen_xml or child_size < 4:
                        raise ValueError("duplicate or truncated metadata XML")
                    seen_xml = True
                    payload = data[child_offset:child_offset+child_size]
                    if payload[:4] != b"\0"*4:
                        raise ValueError("unsupported XML FullBox version")
                    raw = payload[4:].rstrip(b"\0")
                    # Accept UTF-8 only: byte-level DTD/entity rejection must
                    # not be bypassed using a UTF-16 declaration or BOM.
                    if b"\0" in raw or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                        raise ValueError("DTD/entities or unsupported XML encoding")
                    try:
                        root = ET.fromstring(raw.decode("utf-8"))
                    except (UnicodeError, ET.ParseError) as exc:
                        raise ValueError("malformed capture metadata XML") from exc
                    ns = "{urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.20}"
                    if root.tag != ns+"NonRealTimeMeta":
                        raise ValueError("unsupported capture metadata XML schema")
                    groups = root.findall(ns+"AcquisitionRecord/"+ns+"Group")
                    for group in groups:
                        if group.get("name") != "CameraUnitMetadataSet":
                            continue
                        for item in group.findall(ns+"Item"):
                            name = item.get("name")
                            if name not in ("CaptureGammaEquation", "CaptureColorPrimaries"):
                                continue
                            if name in found or not item.get("value"):
                                raise ValueError("duplicate or empty capture color field")
                            found[name] = item.get("value")
        if not seen_ftyp:
            raise ValueError("unsupported source container")
    return found


def _run_json(argv: list[str], *, timeout: float, max_output: int) -> object:
    """Drain both pipes with a combined byte limit; kill on timeout/overflow."""
    if not 0 < timeout <= 60 or not 0 < max_output <= 1024 * 1024:
        raise ValueError("invalid bounded probe limits")
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          shell=False) as process:
        output = bytearray()
        total = 0
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, True)
                selector.register(process.stderr, selectors.EVENT_READ, False)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("source color probe timed out")
                    for key, _ in selector.select(min(remaining, .1)):
                        block = os.read(key.fileobj.fileno(), 8192)
                        if not block:
                            selector.unregister(key.fileobj)
                            continue
                        total += len(block)
                        if total > max_output:
                            raise ValueError("source color probe output exceeds limit")
                        if key.data:
                            output.extend(block)
            process.wait(timeout=max(.001, deadline - time.monotonic()))
            if process.returncode or not output:
                raise ValueError("source color probe failed or returned no output")
            return json.loads(output)
        except BaseException:
            process.kill()
            process.wait()
            raise


def collect_source_color(source_path: str | Path, *, native: dict | None = None,
                         ffprobe: str = "ffprobe", exiftool: str | None = None,
                         timeout: float = 30, max_output: int = 65536) -> dict:
    """Collect exact-file evidence with two full SHA reads and identity checks.

Default extraction reads bounded ISO-BMFF meta/xml capture tags locally.
Explicit ExifTool reads selected raw tags as an optional alternative. Missing tools,
malformed results and ambiguous streams fail; native declarations come solely
from the caller. No remote URLs or color guesses are accepted.
"""
    path = Path(source_path).absolute()
    if native is not None and not isinstance(native, dict):
        raise ValueError("native source declaration must be an object")
    before, identity = _fingerprint(path)
    result = _run_json([ffprobe, "-v", "error", "-select_streams", "v",
        "-show_entries", "stream=index,color_space,color_transfer,color_primaries:stream_disposition=attached_pic:format_tags=encoder",
        "-of", "json", str(path)], timeout=timeout, max_output=max_output)
    if not isinstance(result, dict) or not isinstance(result.get("streams"), list):
        raise ValueError("invalid source video stream metadata")
    moving, indices = [], set()
    for stream in result["streams"]:
        if (not isinstance(stream, dict) or type(stream.get("index")) is not int
                or stream["index"] < 0 or stream["index"] in indices
                or not isinstance(stream.get("disposition"), dict)
                or type(stream["disposition"].get("attached_pic")) is not int
                or stream["disposition"]["attached_pic"] not in (0, 1)):
            raise ValueError("video stream identity and attached-picture disposition are required")
        indices.add(stream["index"])
        # DJI files may contain an MJPEG cover. Only this explicit disposition
        # permits exclusion; stream order, default and resolution cannot choose.
        if stream["disposition"]["attached_pic"] == 0:
            moving.append(stream)
    if len(moving) != 1:
        raise ValueError("exactly one unambiguous video stream required")
    probe = {k: moving[0][k] for k in
             ("color_space", "color_transfer", "color_primaries") if k in moving[0]}
    embedded = _embedded_capture(path) if exiftool is None else {}
    if exiftool is not None:
        tags = _run_json([exiftool, "-j", "-n", "-CaptureGammaEquation",
                         "-CaptureColorPrimaries", str(path)], timeout=timeout, max_output=max_output)
        if (not isinstance(tags, list) or len(tags) != 1 or not isinstance(tags[0], dict)
                or tags[0].get("Error")):
            raise ValueError("invalid embedded capture metadata")
        if "SourceFile" in tags[0] and tags[0]["SourceFile"] != str(path):
            raise ValueError("embedded metadata identifies a different source")
        embedded = {k: tags[0][k] for k in ("CaptureGammaEquation", "CaptureColorPrimaries") if k in tags[0]}
    after, fresh_identity = _fingerprint(path)
    if before != after or identity != fresh_identity:
        raise ValueError("source changed or symlink retargeted during color probe")
    evidence = {"source_path": str(path), "fingerprint": before,
                "probe": probe, "embedded": embedded, "native": dict(native or {}),
                "video_stream_index": moving[0]["index"],
                "ignored_attached_picture_count": len(indices) - 1}
    dji = _dji_capture_metadata(path,result.get('format',{}).get('tags',{}).get('encoder'))
    if dji is not None:
        evidence['dji_capture'] = dji
    for section in (probe, embedded, evidence["native"]):
        if any(value is not None and not isinstance(value, str) for value in section.values()):
            raise ValueError("source color labels must be strings or null")
    return evidence


def classify_source_color(evidence: dict, *, target_pipeline: str,
                          current_fingerprint: dict | None = None) -> dict:
    """Return a policy or raise ValueError; never infer color from camera/name.

Optional fingerprint binding uses exact SHA-256 and byte size. If either side
is supplied both must be present and equal. Native settings are declarations,
not proof that a nonneutral grade or color-managed pipeline is convertible.
Only an observed project-inherited native pair may coexist with the exact Sony
capture pair; the embedded tags establish source identity, not native defaults.
"""
    if target_pipeline not in (SDR_TARGET, DOLBY_TARGET):
        raise ValueError("unsupported target pipeline; SDR mappings cannot target PQ")
    if not isinstance(evidence, dict):
        raise ValueError("source color evidence must be an object")
    fingerprint = evidence.get("fingerprint")
    if fingerprint is not None or current_fingerprint is not None:
        for value in (fingerprint, current_fingerprint):
            if (not isinstance(value, dict) or set(value) != {"sha256", "size_bytes"}
                    or not isinstance(value["sha256"], str)
                    or len(value["sha256"]) != 64
                    or any(c not in "0123456789abcdef" for c in value["sha256"])
                    or type(value["size_bytes"]) is not int or value["size_bytes"] < 0):
                raise ValueError("complete SHA-256/size fingerprint binding required")
        if fingerprint != current_fingerprint:
            raise ValueError("stale source color fingerprint")
    sections = []
    for key in ("embedded", "probe", "native"):
        value = evidence.get(key, {})
        if not isinstance(value, dict):
            raise ValueError("invalid source color evidence section")
        sections.append(value)
    embedded, probe, native = sections
    capture = {k: embedded.get(k) for k in ("CaptureColorPrimaries", "CaptureGammaEquation")}
    tags = {k: probe.get(k) for k in ("color_space", "color_transfer", "color_primaries")}
    declared = {k: native.get(k) for k in ("Input Color Space", "Input Gamma")}
    for fields in (capture, tags, declared):
        if any(value is not None and not isinstance(value, str) for value in fields.values()):
            raise ValueError("source color labels must be strings or null")
    has_capture = any(v is not None for v in capture.values())
    has_tags = any(v is not None for v in tags.values())
    has_native = any(v is not None for v in declared.values())
    fingerprint_fields = {
        "target_pipeline": target_pipeline,
        "fingerprint": dict(fingerprint) if fingerprint is not None else None,
        "cst_mapping_verified": False,
    }
    sony = {"CaptureColorPrimaries": "s-gamut3-cine", "CaptureGammaEquation": "s-log3-cine"}
    rec709 = dict.fromkeys(tags, "bt709")
    dji = evidence.get("dji_capture")
    mode_evidence = {}
    if dji is not None:
        if (not isinstance(dji, dict) or set(dji) != {"model", "mode", "sidecar_sha256"}
                or not isinstance(dji["model"], str) or dji["model"] not in _DJI_COLOR_MODES
                or not isinstance(dji["mode"], str)
                or not isinstance(dji["sidecar_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", dji["sidecar_sha256"])):
            raise ValueError("DJI 录制色彩模式待核对，容器标签不足以确认。")
        mode_evidence = {"capture_mode": dict(dji)}
        if dji["mode"] == "hlg" and dji["model"] == "air_3s":
            if tags["color_transfer"] != "arib-std-b67":
                raise ValueError("DJI 录制色彩模式与支持的素材证据不一致。")
        else:
            profile = _DJI_COLOR_MODES[dji["model"]].get(dji["mode"])
            if has_capture or tags != rec709 or (profile is None and dji["mode"] != "default"):
                raise ValueError("DJI 录制色彩模式与支持的素材证据不一致。")
            if profile is not None:
                result = {**fingerprint_fields, "profile": profile,
                          "policy": "dji_recording_profile_requires_verified_transform",
                          "evidence_used": {**mode_evidence, "probe": tags, "native": declared}}
                if target_pipeline == DOLBY_TARGET:
                    result["normalization"] = "verify_log_to_hdr_mapping"
                return result
    transfer = tags["color_transfer"]
    if transfer in ("smpte2084", "arib-std-b67") and (target_pipeline == DOLBY_TARGET or mode_evidence):
        if (has_capture or tags["color_primaries"] != "bt2020"
                or tags["color_space"] not in ("bt2020nc", "bt2020c")):
            raise ValueError("unknown or conflicting Rec.2100 source color evidence")
        native_pair = declared["Input Color Space"], declared["Input Gamma"]
        if has_native and native_pair not in _OBSERVED_PROJECT_INHERITED_PAIRS:
            raise ValueError("Rec.2100 native input declaration requires verification")
        pq = transfer == "smpte2084"
        result = {**fingerprint_fields,
                  "profile": "tagged_rec2100_pq" if pq else "tagged_rec2100_hlg",
                  "policy": "explicit_source_metadata_hdr_preflight",
                  "evidence_used": {**mode_evidence, "probe": tags, "native": declared}}
        if target_pipeline == DOLBY_TARGET:
            result["normalization"] = "verify_pq_input_mapping" if pq else "verify_hlg_to_pq_mapping"
        else:
            result["policy"] = "dji_recording_profile_requires_verified_transform"
        return result
    apple_pairs = {
        ("Apple Log 2", "Apple Log"): "apple_native_log2_space_log_gamma",
    }
    if has_capture:
        inherited_native = (declared["Input Color Space"], declared["Input Gamma"]) in _OBSERVED_PROJECT_INHERITED_PAIRS
        if capture != sony or has_tags or (has_native and not inherited_native):
            raise ValueError("unknown or conflicting capture color evidence")
        profile, used = "sony_sgamut3cine_slog3", {"embedded": capture}
        if inherited_native:
            # Preserve the actual labels as evidence. This is not a CST enum,
            # a clip-level source override, or verified mapping/grade approval.
            used.update(native=declared, native_declaration_role="project_inherited_default")
    elif (declared["Input Color Space"], declared["Input Gamma"]) in apple_pairs:
        # bt2020nc alone is observed in this fixture; it is a matrix tag, not
        # sufficient evidence for an Apple transfer function or gamut mapping.
        if has_tags and tags != {"color_space": "bt2020nc", "color_transfer": None, "color_primaries": None}:
            raise ValueError("conflicting Apple source color evidence")
        profile = apple_pairs[(declared["Input Color Space"], declared["Input Gamma"])]
        used = {"native": declared, "probe": tags}
    elif tags == rec709:
        if has_native and declared not in (
                {"Input Color Space": "Rec.709 (Scene)", "Input Gamma": None},
                {"Input Color Space": "Rec.709 (Scene)", "Input Gamma": "Rec.709"}):
            raise ValueError("conflicting Rec.709 native declaration")
        profile, used = "tagged_rec709", {**mode_evidence, "probe": tags, "native": declared}
    else:
        raise ValueError("unknown or insufficient source color evidence")
    if target_pipeline == DOLBY_TARGET:
        return {"profile": profile, "target_pipeline": target_pipeline,
                "policy": "explicit_source_metadata_hdr_preflight", "evidence_used": used,
                "normalization": "verify_sdr_reference_white" if profile == "tagged_rec709"
                else "verify_log_to_hdr_mapping",
                "fingerprint": dict(fingerprint) if fingerprint is not None else None,
                "cst_mapping_verified": False}
    return {"profile": profile, "target_pipeline": target_pipeline,
            "policy": "explicit_source_metadata_sdr_only", "evidence_used": used,
            "fingerprint": dict(fingerprint) if fingerprint is not None else None,
            "cst_mapping_verified": False}
