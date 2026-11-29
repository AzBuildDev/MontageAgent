"""Compile bounded speed curves for independent native reference variants.

This is preparation math, not an execution path. Native time-map origin,
import, grades, audio and actual pixels require separate acceptance.
"""
from fractions import Fraction
import math

SOURCE_ENDPOINT_ENCODING = 'frame_aligned_double_v1'
SOURCE_ORIGIN_ENDPOINT_ENCODING = 'frame_aligned_origin_endpoint_v2'


def _integer(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _rate(value):
    label = float(value)
    if not math.isfinite(label) or label <= 0:
        raise ValueError("retime frame rate must be finite and positive")
    return {23.976: Fraction(24000, 1001), 29.97: Fraction(30000, 1001),
            59.94: Fraction(60000, 1001)}.get(label, Fraction(str(value)))


def _rational(value):
    return {"numerator": value.numerator, "denominator": value.denominator}


def compile_retimes(receipt, current, candidates, media, limits, requests):
    """Keep native record cuts fixed; consume only bound indexed source frames.

    Requests name a 1-based cut and either a positive speed or ordered points
    with local record_frame and local source_offset_frame, including (0, 0).
    Source offsets are relative to the already verified native source start.
    The result supplies the existing Advanced codec's keyframes, but does not
    assert how native In and time-map origin combine before a real round trip.
    """
    if not isinstance(requests, list) or not requests:
        raise ValueError("choose at least one speed curve")
    if receipt.get("effects_variant") or receipt.get("retime_variant"):
        raise ValueError("existing effects or speed curves need a separately bound native variant")
    items, shots = receipt["timeline_items"], receipt["shots"]
    if not items or not len(items) == len(shots) == len(candidates):
        raise ValueError("speed basis has incomplete native shot bindings")
    rate = _rate(receipt["timeline_fps"])
    by_id = {row["id"]: row for row in media}
    if len(by_id) != len(media):
        raise ValueError("ambiguous media pool identities")
    bindings = []
    for index, (item, shot, candidate) in enumerate(zip(items, shots, candidates)):
        source = by_id[candidate["media_pool_item_id"]]
        source_rate = _rate(source["fps"])
        total = _integer(int(source["frames"]), "source frames", 1)
        segment = limits[shot["candidate_id"]]
        duration = _integer(item["duration"], "native duration", 1)
        start = _integer(candidate["source_start_frame"], "source start")
        end = _integer(candidate["source_end_frame"], "source end", 1)
        low = max(0, math.ceil(Fraction(str(segment["start_seconds"])) * source_rate))
        high = min(total, math.ceil(Fraction(str(segment["end_seconds"])) * source_rate))
        if (source["file_path"] != shot["source_path"]
                or segment["source_sha256"] != shot["source_sha256"]
                or not source["file_path"].replace("\\", "/").endswith("/" + segment["relative_path"])
                or candidate["timeline_item_id"] != item["id"]
                or candidate["record_start_frame"] != item["start"]
                or candidate["record_end_frame"] != item["end"]
                or item["end"] - item["start"] != duration
                or (index and items[index - 1]["end"] != item["start"])
                or not low <= start < end <= high):
            raise ValueError("speed source, indexed range or native cut binding changed")
        bindings.append({"item": item, "candidate": candidate, "shot": shot,
                         "source_rate": source_rate, "low": low, "high": high})
    if current["start_frame"] != items[0]["start"] or current["end_frame"] != items[-1]["end"]:
        raise ValueError("speed timeline ending changed")
    result, seen = [], set()
    for request in requests:
        if not isinstance(request, dict) or set(request) not in ({"cut", "speed"}, {"cut", "points"}):
            raise ValueError("speed request needs cut and either speed or points")
        cut = _integer(request["cut"], "cut", 1)
        if cut > len(items) or cut in seen:
            raise ValueError("speed cut is missing or duplicated")
        seen.add(cut)
        binding = bindings[cut - 1]
        item, candidate, shot = binding["item"], binding["candidate"], binding["shot"]
        source_rate = binding["source_rate"]
        if "speed" in request:
            speed = request["speed"]
            if type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0:
                raise ValueError("speed must be finite and positive")
            points = [(0, Fraction(0)), (item["duration"],
                      item["duration"] * Fraction(str(speed)) * source_rate / rate)]
        else:
            raw = request["points"]
            if not isinstance(raw, list) or len(raw) < 2:
                raise ValueError("speed points need a start and end")
            points = []
            for point in raw:
                if not isinstance(point, dict) or set(point) != {"record_frame", "source_offset_frame"}:
                    raise ValueError("speed point needs record_frame and source_offset_frame")
                points.append((_integer(point["record_frame"], "record frame"),
                               Fraction(_integer(point["source_offset_frame"], "source offset"))))
        if points[0] != (0, 0) or points[-1][0] != item["duration"]:
            raise ValueError("speed points must span the unchanged record duration from (0, 0)")
        slopes = []
        for left, right in zip(points, points[1:]):
            if right[0] <= left[0] or right[1] <= left[1]:
                raise ValueError("speed points must advance record and source; freezes/reverse are unsupported")
            slopes.append((right[1] - left[1]) * rate / ((right[0] - left[0]) * source_rate))
        endpoint = candidate["source_start_frame"] + points[-1][1]
        if endpoint > binding["high"]:
            raise ValueError(f"cut {cut} speed curve exceeds its indexed source range")
        if all(speed == 1 for speed in slopes):
            raise ValueError("speed curve does not change the original playback speed")
        result.append({"cut": cut, "timeline_item_id": item["id"],
            "media_pool_item_id": candidate["media_pool_item_id"],
            "candidate_id": shot["candidate_id"], "source_path": shot["source_path"],
            "source_sha256": shot["source_sha256"],
            "record_start_frame": item["start"], "record_end_frame": item["end"],
            "source_start_frame": candidate["source_start_frame"],
            "source_end_frame": math.ceil(endpoint), "source_endpoint_frame": _rational(endpoint),
            "allowed_start_frame": binding["low"], "allowed_end_frame": binding["high"],
            "timeline_rate": _rational(rate), "source_rate": _rational(source_rate),
            "native_source_endpoint_encoding": SOURCE_ORIGIN_ENDPOINT_ENCODING,
            "points": [{"record_frame": r, "source_offset_frame": _rational(s)} for r, s in points],
            "keyframes": [{"recordSec": float(Fraction(r) / rate), "sourceSec": float(s / source_rate)}
                          for r, s in points[1:]],
            "segment_speeds": [float(speed) for speed in slopes],
            "native_import_verified": False, "native_source_origin_verified": False,
            "visual_speed_verified": False})
    return sorted(result, key=lambda row: row["cut"])


def mapped_source_frame(curve, record_frame):
    """Predict a frame within a compiled forward curve, not rendered evidence."""
    return math.floor(mapped_source_position(curve, record_frame))


def mapped_source_position(curve, record_frame):
    """Exact source-frame position; fractional positions may be interpolated."""
    _integer(record_frame, "record frame")
    offset = record_frame - curve["record_start_frame"]
    if not 0 <= offset < curve["record_end_frame"] - curve["record_start_frame"]:
        raise ValueError("record frame is outside the speed clip")
    for left, right in zip(curve["points"], curve["points"][1:]):
        if left["record_frame"] <= offset < right["record_frame"]:
            a, b = (Fraction(p["source_offset_frame"]["numerator"],
                             p["source_offset_frame"]["denominator"]) for p in (left, right))
            position = a + (b - a) * Fraction(offset - left["record_frame"], right["record_frame"] - left["record_frame"])
            return curve["source_start_frame"] + position
    raise ValueError("compiled speed curve has no segment for this record frame")


def native_source_position(curve, native_in_frame, source_frames, record_frame):
    """Predict an integer record sample on the bound whole-media map.

    A transition can sample outside the trimmed clip. The authored map has a
    linear origin prefix and a 1x tail, not extensions of the first/last speed
    segment. Call only after the actual map has matched native_timemap_spec;
    this rational prediction is not a claim about rendered pixels.
    """
    _integer(native_in_frame, "native In")
    _integer(source_frames, "source frames", 1)
    _integer(record_frame, "record frame")
    offset = record_frame - curve['record_start_frame']
    duration = curve['record_end_frame'] - curve['record_start_frame']
    source_rate = Fraction(**curve['source_rate'])
    timeline_rate = Fraction(**curve['timeline_rate'])
    if offset < 0:
        if not native_in_frame or native_in_frame + offset < 0:
            raise ValueError('transition sample precedes the native speed map origin')
        position = Fraction(curve['source_start_frame']) * Fraction(native_in_frame + offset, native_in_frame)
    elif offset < duration:
        position = mapped_source_position(curve, record_frame)
    else:
        position = Fraction(**curve['source_endpoint_frame']) + (offset - duration) * source_rate / timeline_rate
    if not 0 <= position <= source_frames - 1:
        raise ValueError('transition sample exceeds the native speed map source extent')
    return position


def native_handle_window(curve, native_in_frame, source_frames, start_frame, end_frame):
    """Return the half-open source support for every record sample in a blend.

    Supported maps are strictly forward. Endpoint samples therefore bound the
    entire interval. A fractional position also requires its upper source
    neighbour; neither physical EOF nor an indexed boundary is clamped away.
    """
    _integer(start_frame, 'transition start')
    _integer(end_frame, 'transition end', start_frame + 1)
    first = native_source_position(curve, native_in_frame, source_frames, start_frame)
    last = native_source_position(curve, native_in_frame, source_frames, end_frame - 1)
    return {'record_start_frame': start_frame, 'record_end_frame': end_frame,
        'source_start_frame': math.floor(first), 'source_end_frame': math.ceil(last) + 1,
        'first_source_position': _rational(first), 'last_source_position': _rational(last),
        'boundary_interpolation_possible': first.denominator != 1 or last.denominator != 1,
        'visual_speed_verified': False}


def speed_review_frames(curve, *, single_clip_window=None):
    """Sample each speed segment and both sides of its internal boundaries."""
    duration = curve['record_end_frame'] - curve['record_start_frame']
    first, last = (0, duration) if single_clip_window is None else (
        single_clip_window[0] - curve['record_start_frame'], single_clip_window[1] - curve['record_start_frame'])
    if not 0 <= first < last <= duration or last - first < 3:
        raise ValueError('speed review needs three independent single-clip samples')
    offsets = {first, first + (last - first) // 2, last - 1}
    for left, right in zip(curve['points'], curve['points'][1:]):
        start, end = left['record_frame'], right['record_frame']
        offsets.update((start, start + (end - start) // 2, end - 1))
        if end < duration:
            offsets.add(end + 1)
    frames = []
    for offset in sorted(offsets):
        if not first <= offset < last:
            continue
        record = curve['record_start_frame'] + offset
        position = mapped_source_position(curve, record)
        frames.append({'record_frame': record, 'predicted_source_frame': math.floor(position),
            'predicted_source_position': _rational(position),
            'source_time_seconds': float(position / Fraction(**curve['source_rate'])),
            'source_interpolation_possible': position.denominator != 1})
    return frames


def _native_source_seconds(frame, rate):
    """Keep a frame-bound source coordinate above double truncation.

    Resolve21 truncates its native source-frame readback after converting the
    encoded seconds back to frames. For example69 at60000/1001 becomes
    68.99999999999999 with the nearest double. The adjacent higher double
    preserves69; this changes representation, not the rational curve/range.
    """
    seconds = float(frame / rate)
    return math.nextafter(seconds, math.inf) if seconds * float(rate) < float(frame) else seconds


def native_timemap_spec(curve, native_in_frame, source_frames):
    """Lift the trimmed curve into Resolve's whole-media map coordinates.

    Native In is in timeline frames, not media frames. Preserve that exact
    exported coordinate and anchor it to the verified source start. The map
    outside the requested trimmed curve is a prefix plus a 1x tail, not a
    request to use those unindexed frames in the edit. This prepares codec
    input; native import and frame equality are separate evidence.
    """
    _integer(native_in_frame, "native In")
    _integer(source_frames, "source frames", 1)
    timeline_rate = Fraction(**curve["timeline_rate"])
    source_rate = Fraction(**curve["source_rate"])
    encoding = curve.get('native_source_endpoint_encoding')
    if encoding not in (None, SOURCE_ENDPOINT_ENCODING, SOURCE_ORIGIN_ENDPOINT_ENCODING):
        raise ValueError('unknown native source-endpoint encoding')
    origin_record = Fraction(native_in_frame) / timeline_rate
    origin_source = Fraction(curve["source_start_frame"]) / source_rate
    if not origin_record and origin_source:
        raise ValueError("nonzero source start needs a nonzero native map origin")
    if curve["source_end_frame"] > source_frames:
        raise ValueError("native speed map exceeds physical source frames")
    points = []
    if origin_record:
        points.append({"recordSec": float(origin_record), "sourceSec":
            _native_source_seconds(Fraction(curve['source_start_frame']), source_rate)
            if encoding == SOURCE_ORIGIN_ENDPOINT_ENCODING else float(origin_source)})
    for index, point in enumerate(curve["points"][1:], 1):
        source_offset = Fraction(**point["source_offset_frame"])
        record = origin_record + Fraction(point["record_frame"]) / timeline_rate
        source = origin_source + source_offset / source_rate
        # Archived v1 curves keep their original origin. New v2 preparations
        # align both trim endpoints; intermediate points and record times stay
        # unchanged, and unversioned curves retain every authored double.
        endpoint = index == len(curve['points']) - 1 and encoding in (
            SOURCE_ENDPOINT_ENCODING, SOURCE_ORIGIN_ENDPOINT_ENCODING)
        points.append({"recordSec": float(record), "sourceSec":
            _native_source_seconds(curve['source_start_frame'] + source_offset, source_rate)
            if endpoint else float(source)})
    last_source = Fraction(source_frames - 1) / source_rate
    if source < last_source:
        record += last_source - source
        points.append({"recordSec": float(record), "sourceSec": float(last_source)})
    return {"keyframes": points, "sourceDurationSec": float(last_source),
        "recordDurationSec": float(record), "nativeIn": native_in_frame,
        "sourceStartFrame": curve["source_start_frame"],
        "clipRecordDurationFrames": curve["record_end_frame"] - curve["record_start_frame"],
        "native_import_verified": False, "native_source_origin_verified": False}
