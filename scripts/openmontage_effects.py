"""Prepare and independently import effects using the existing Advanced author.

Preparation writes a native DRT and recoverable project backup, without edits.
Explicit execution imports one new timeline, publishes an independent pending
App job and restores the parent; neither operation grants picture approval.
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
from pathlib import Path
import re
import struct
from fractions import Fraction
import tempfile
import uuid
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scripts.candidate_geometry_plan import write_json
from scripts.material_inventory import build_material_inventory
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import checked_picture, inspect_live, load_job, open_working_copy


SEQUENCE_ENTRY = re.compile(r"(^|/)SeqContainer(\d*\.xml|/[^/]+\.xml)$")


def _integer(value, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def indexed_limits(plan: dict) -> dict[str, dict]:
    """Keep transition handles inside the original Windows segment, read-only."""
    inventory = build_material_inventory(Path(plan["database_path"]), expected_sha256=plan["database_sha256"])
    return {f'{clip["clip_id"]}:{clip["attempt_id"]}:{segment["segment_index"]}': {
        "start_seconds": segment["start_seconds"], "end_seconds": segment["end_seconds"],
        "source_sha256": clip["source_sha256"], "relative_path": clip["relative_path"]}
        for clip in inventory["clips"] for segment in clip["segments"]}


def compile_dissolves(receipt: dict, current: dict, candidates: list[dict], media: list[dict],
                      limits: dict[str, dict], requests: list[dict], *, native_speed: dict | None = None) -> list[dict]:
    """Bind centered cross-dissolves to exact, already verified native cuts."""
    if not isinstance(requests, list) or not requests:
        raise ValueError("choose at least one transition boundary")
    if receipt.get("retime_variant") and native_speed is None:
        raise ValueError("speed-aware transition handles require their own native binding")
    shots, items = receipt["shots"], receipt["timeline_items"]
    if len(candidates) != len(shots) or len(items) != len(shots):
        raise ValueError("transition basis has incomplete native shot bindings")
    rate = float(receipt["timeline_fps"])
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("transition timeline frame rate is invalid")
    by_id = {row["id"]: row for row in media}
    if len(by_id) != len(media):
        raise ValueError("ambiguous media pool identities")
    speed_rows, curves = {}, {}
    if native_speed is not None:
        from scripts.openmontage_retime import _rate
        if (not receipt.get('retime_variant') or native_speed['status'] != 'native_speed_structure_verified'
                or native_speed['timeline_id'] != current['id']
                or _rate(native_speed['timeline_fps']) != _rate(receipt['timeline_fps'])
                or native_speed['curves'] != receipt['retime_variant']['curves']
                or len(native_speed['clips']) != len(candidates)):
            raise ValueError('transition native speed binding changed')
        speed_rows = {row['cut']: row for row in native_speed['clips']}
        curves = {row['cut']: row for row in native_speed['curves']}
        if set(speed_rows) != set(range(1, len(candidates) + 1)) or len(curves) != len(native_speed['curves']):
            raise ValueError('transition native speed coverage changed')
    bound = []
    for index, (shot, item, candidate) in enumerate(zip(shots, items, candidates)):
        source = by_id[candidate["media_pool_item_id"]]
        source_rate = float(source["fps"])
        total = _integer(int(source["frames"]), "source frames", 1)
        segment = limits[shot["candidate_id"]]
        if (not math.isfinite(source_rate) or source_rate <= 0
                or source["file_path"] != shot["source_path"]
                or segment["source_sha256"] != shot["source_sha256"]
                or not Path(shot["source_path"]).as_posix().endswith("/" + segment["relative_path"])
                or candidate["timeline_item_id"] != item["id"]
                or candidate["record_start_frame"] != item["start"]
                or candidate["record_end_frame"] != item["end"]
                or item["end"] - item["start"] != item["duration"]
                or (index and items[index - 1]["end"] != item["start"])):
            raise ValueError("transition source or native cut binding changed")
        start = _integer(candidate["source_start_frame"], "source start")
        end = _integer(candidate["source_end_frame"], "source end", 1)
        low = max(0, math.ceil(segment["start_seconds"] * source_rate - 1e-6))
        high = min(total, math.ceil(segment["end_seconds"] * source_rate - 1e-6))
        if not low <= start < end <= high:
            raise ValueError("native shot is outside its indexed source range")
        if native_speed is not None:
            row = speed_rows[index + 1]
            if (row['item'] != item or row['media_pool_item_id'] != source['id']
                    or row['source_start_frame'] != start or row['source_end_frame'] != end
                    or row['source_frames'] != total or _rate(row['source_fps']) != _rate(source['fps'])
                    or row['retimed'] != (index + 1 in curves)):
                raise ValueError('transition native speed source binding changed')
        bound.append({"timeline_item_id": item["id"], "source_start_frame": start,
            "source_end_frame": end, "allowed_start_frame": low, "allowed_end_frame": high,
            "source_fps": source_rate, "source_path": source["file_path"]})
    if (not items or current["start_frame"] != items[0]["start"]
            or current["end_frame"] != items[-1]["end"]):
        raise ValueError("transition timeline ending changed")
    result = []
    seen = set()
    for request in requests:
        if not isinstance(request, dict) or set(request) != {"after_cut", "kind", "duration_frames"}:
            raise ValueError("transition request needs after_cut, kind and duration_frames only")
        cut = _integer(request["after_cut"], "after_cut", 1)
        duration = _integer(request["duration_frames"], "duration_frames", 2)
        if request["kind"] != "cross_dissolve":
            raise ValueError("this effect author supports cross_dissolve only")
        if cut >= len(items) or cut in seen:
            raise ValueError("transition boundary is missing or duplicated")
        seen.add(cut)
        at = items[cut]["start"]
        left_half, right_half = duration // 2, duration - duration // 2
        start, end = at - left_half, at + right_half
        left, right = dict(bound[cut - 1]), dict(bound[cut])
        if start < items[cut - 1]["start"] or end > items[cut]["end"]:
            raise ValueError("transition extends beyond its adjacent timeline clips")
        left_needed = math.ceil(right_half * left["source_fps"] / rate - 1e-6)
        right_needed = math.ceil(left_half * right["source_fps"] / rate - 1e-6)
        for side, clip_index, first, last in ((left, cut, at, end), (right, cut + 1, start, at)):
            if clip_index in curves:
                from scripts.openmontage_retime import native_handle_window
                row = speed_rows[clip_index]
                window = native_handle_window(curves[clip_index], row['native_in_frame'],
                    row['source_frames'], first, last)
                if (window['source_start_frame'] < side['allowed_start_frame']
                        or window['source_end_frame'] > side['allowed_end_frame']):
                    raise ValueError(f'cut {cut} has insufficient indexed source handles for this dissolve')
                side['native_handle_window'] = window
                if clip_index == cut:
                    left_needed = max(0, window['source_end_frame'] - left['source_end_frame'])
                else:
                    right_needed = max(0, right['source_start_frame'] - window['source_start_frame'])
        if (left["source_end_frame"] + left_needed > left["allowed_end_frame"]
                or right["source_start_frame"] - right_needed < right["allowed_start_frame"]):
            raise ValueError(f"cut {cut} has insufficient indexed source handles for this dissolve")
        result.append({"kind": "cross_dissolve", "after_cut": cut, "track": 1, "at_frame": at,
            "start_frame": start, "end_frame": end, "duration_frames": duration,
            "left": {**left, "required_handle_frames": left_needed},
            "right": {**right, "required_handle_frames": right_needed}})
    result.sort(key=lambda row: row["at_frame"])
    if any(left["end_frame"] > right["start_frame"] for left, right in zip(result, result[1:])):
        raise ValueError("requested transitions overlap")
    return result


def _archive(path: Path) -> dict[str, bytes]:
    with ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("ambiguous project archive entries")
        contents = {}
        for name in names:
            data = archive.read(name)
            if archive.getinfo(name).is_dir():
                if data:
                    raise ValueError("project directory entry contains unexpected data")
            else:
                contents[name] = data
        return contents


def _video_items(root) -> list:
    tracks = root.findall("./VideoTrackVec/Element/Sm2TiTrack")
    if len(tracks) != 1:
        raise ValueError("effect preparation requires one verified video track")
    return tracks[0].findall("./Items/Element")


def _parse_sequence(data: bytes):
    """Read Resolve's C++ type tags without rewriting exported project bytes.

    Resolve serializes tags such as ListMgt::LmVersionTable, which are not XML
    namespace names. Encode tag names for ElementTree, then restore the exact
    names in the inspection tree. No cleaned XML is sent to the DRP author.
    """
    def encode(match):
        return match[1] + b"T" + match[2].hex().encode()
    view = re.sub(rb"(</?)([A-Za-z_][A-Za-z0-9_.:-]*)(?=[\s/>])", encode, data)
    root = ET.fromstring(view)
    for element in root.iter():
        element.tag = bytes.fromhex(element.tag[1:]).decode()
    return root


def _clip_rows(root) -> list[dict]:
    rows = []
    for element in _video_items(root):
        if len(element) != 1 or element[0].tag != "Sm2TiVideoClip":
            raise ValueError("existing generators, transitions or unknown video items require a separate effect version")
        clip = element[0]
        rows.append({"id": clip.attrib["DbId"], "start": int(clip.findtext("Start")),
            "duration": int(clip.findtext("Duration")), "source_start_frame": int(clip.findtext("In") or 0),
            "source_path": clip.findtext("MediaFilePath")})
    return rows


def _native_origins(candidates, frames):
    if frames is None:
        return [row['source_start_frame'] for row in candidates]
    if len(frames) != len(candidates) or any(type(frame) is not int or frame < 0 for frame in frames):
        raise ValueError('imported speed sequence has incomplete native origin bindings')
    return frames


def select_exported_sequence(path: Path, receipt: dict, candidates: list[dict], *,
                             native_in_frames: list[int] | None = None) -> dict:
    """Map the live clip IDs to the exact exported SeqContainer, not the first."""
    expected_ids = [row["id"] for row in receipt["timeline_items"]]
    origins = _native_origins(candidates, native_in_frames)
    matches = []
    for name, data in _archive(path).items():
        if not SEQUENCE_ENTRY.search(name):
            continue
        root = _parse_sequence(data)
        ids = [clip.attrib.get("DbId") for clip in root.findall("./VideoTrackVec/Element/Sm2TiTrack/Items/Element/Sm2TiVideoClip")]
        if ids != expected_ids:
            continue
        rows = _clip_rows(root)
        expected = [{"id": item["id"], "start": item["start"], "duration": item["duration"],
            "source_start_frame": origin, "source_path": shot["source_path"]}
            for item, origin, shot in zip(receipt["timeline_items"], origins, receipt["shots"])]
        if len(expected) != len(expected_ids) or rows != expected or root.tag != "Sm2SequenceContainer":
            raise ValueError("exported sequence differs from the native source/range bindings")
        matches.append({"entry": name, "timeline_uuid": root.attrib["DbId"], "clips": rows})
    if len(matches) != 1:
        raise ValueError("cannot uniquely identify the exported working sequence")
    return matches[0]


def bind_exported_timeline(path: Path, receipt: dict, candidates: list[dict], *,
                           native_in_frames: list[int] | None = None) -> dict:
    """Bind cloned DRT IDs without changing the exported native archive.

    Unlike a project, a native timeline export must contain exactly one
    sequence. Only its object IDs may differ from the live shot bindings;
    paths, trims, ordered durations and record positions must still match.
    """
    entries = [(name, data) for name, data in _archive(path).items() if SEQUENCE_ENTRY.search(name)]
    if len(entries) != 1:
        raise ValueError("native timeline export must contain exactly one sequence")
    entry, data = entries[0]
    root = _parse_sequence(data)
    if root.tag != "Sm2SequenceContainer":
        raise ValueError("native timeline export has an unknown sequence type")
    rows = _clip_rows(root)
    items, shots = receipt["timeline_items"], receipt["shots"]
    origins = _native_origins(candidates, native_in_frames)
    if not rows or not len(rows) == len(items) == len(shots) == len(candidates):
        raise ValueError("native timeline export has incomplete source bindings")
    exported_ids, live_ids = [row["id"] for row in rows], [row["id"] for row in items]
    if (not all(exported_ids + live_ids) or len(set(exported_ids)) != len(rows)
            or len(set(live_ids)) != len(items)):
        raise ValueError("native timeline export has ambiguous clip identities")
    for row, item, candidate, shot, origin in zip(rows, items, candidates, shots, origins):
        if (candidate["timeline_item_id"] != item["id"]
                or candidate["record_start_frame"] != item["start"]
                or candidate["record_end_frame"] != item["end"]
                or item["end"] - item["start"] != item["duration"]
                or {key: value for key, value in row.items() if key != "id"} != {
                    "start": item["start"], "duration": item["duration"],
                    "source_start_frame": origin, "source_path": shot["source_path"]}):
            raise ValueError("native timeline export differs from the live source/range bindings")
    return {"entry": entry, "timeline_uuid": root.attrib["DbId"], "clips": rows,
        "live_to_exported_item_ids": dict(zip(live_ids, exported_ids))}


def _content(element):
    text = element.text if element.text and element.text.strip() else None
    tail = element.tail if element.tail and element.tail.strip() else None
    return element.tag, sorted(element.attrib.items()), text, tail, tuple(_content(child) for child in element)


def _native_fractional_in_matches(value: str, expected: Fraction) -> bool:
    """Resolve stores timeline-frame In as an integer plus a little-endian double.

    Timecode subtraction leaves sub-nanoframe double residuals in native exports.
    The local route separately proves the source clock with exact FCPXML times;
    its DRP check permits at most one billionth of a frame for those residuals.
    The legacy integer source-frame binder does not call this decoder.
    """
    if value == "":
        return expected == 0
    match = re.fullmatch(r"(0|[1-9][0-9]*)(?:\|([0-9a-fA-F]{16}))?", value or "")
    if match is None:
        return False
    fraction = struct.unpack("<d", bytes.fromhex(match[2]))[0] if match[2] else 0.0
    if not math.isfinite(fraction) or not 0 <= fraction < 1:
        return False
    actual, target = int(match[1]) + fraction, float(expected)
    return math.isfinite(target) and abs(actual - target) <= 1e-9


def verify_imported_sequence(path: Path, current: dict, probes: list[dict],
                             receipt: dict, candidates: list[dict], effects: list[dict], *,
                             native_in_frames: list[int] | None = None,
                             native_in_positions: list[Fraction] | None = None) -> dict:
    """Classify actual imported items by live-ID-bound Resolve XML, not names.

    Resolve exposes transitions through GetItemListInTrack, without a media pool
    object. Only exact requested Sm2TiTransition elements are non-media items;
    a missing source clip never becomes acceptable because its name resembles a
    transition. Source paths, trims, cut positions and ending remain unchanged.
    """
    identities = [row["item"]["id"] for row in probes]
    if not identities or len(set(identities)) != len(identities):
        raise ValueError("imported item identities are incomplete or duplicated")
    matches = []
    for entry, data in _archive(path).items():
        if not SEQUENCE_ENTRY.search(entry):
            continue
        root = _parse_sequence(data)
        elements = root.findall("./VideoTrackVec/Element/Sm2TiTrack/Items/Element")
        if [element[0].attrib.get("DbId") for element in elements if len(element) == 1] == identities:
            matches.append((entry, root))
    if len(matches) != 1:
        raise ValueError("cannot uniquely identify the imported live sequence")
    entry, root = matches[0]
    elements = _video_items(root)
    if len(elements) != len(probes) or len(candidates) != len(receipt["shots"]):
        raise ValueError("imported sequence has incomplete source bindings")
    origins = _native_origins(candidates, native_in_frames)
    if native_in_positions is not None and (native_in_frames is not None
            or len(native_in_positions) != len(candidates)
            or any(type(value) is not Fraction or value < 0 for value in native_in_positions)):
        raise ValueError("imported sequence has incomplete fractional native origin bindings")
    transitions = {effect["after_cut"]: effect for effect in effects}
    if len(transitions) != len(effects):
        raise ValueError("duplicated requested transition boundary")
    clips, observed = [], []
    for index, (element, probe) in enumerate(zip(elements, probes)):
        node, item = element[0], probe["item"]
        start, duration = int(node.findtext("Start")), int(node.findtext("Duration"))
        if (item["start"] != start or item["duration"] != duration
                or item["end"] != start + duration):
            raise ValueError("imported XML and live item ranges differ")
        if node.tag == "Sm2TiTransition":
            effect = transitions.get(len(clips))
            if (effect is None or len(clips) in observed
                    or node.findtext("PrettyType") != "Cross Dissolve"
                    or node.findtext("AlignmentType") != "2"
                    or start != effect["start_frame"] or duration != effect["duration_frames"]
                    or probe["media"].get("id") is not None):
                raise ValueError("imported transition differs from the requested effect")
            observed.append(len(clips))
        elif node.tag == "Sm2TiVideoClip":
            cut = len(clips)
            if cut >= len(candidates) or not probe["media"].get("id"):
                raise ValueError("imported source clip is extra or has no linked media")
            candidate, shot = candidates[cut], receipt["shots"][cut]
            origin_matches = (_native_fractional_in_matches(node.findtext("In"), native_in_positions[cut])
                if native_in_positions is not None
                else int((node.findtext("In") or '0').split('|')[0]) == origins[cut])
            if (start != candidate["record_start_frame"]
                    or start + duration != candidate["record_end_frame"]
                    or not origin_matches
                    or node.findtext("MediaFilePath") != shot["source_path"]
                    or probe["media"]["id"] != candidate["media_pool_item_id"]):
                raise ValueError("imported source path, media identity or trim changed")
            clips.append({"item_index": index, "item": item, "media_pool_item_id": probe["media"]["id"]})
        else:
            raise ValueError("imported unknown or generator item is not an approved transition")
    if (len(clips) != len(candidates) or set(observed) != set(transitions)
            or current["start_frame"] != candidates[0]["record_start_frame"]
            or current["end_frame"] != candidates[-1]["record_end_frame"]):
        raise ValueError("imported source coverage, transition count or ending changed")
    return {"status": "native_effect_structure_verified", "entry": entry, "clips": clips,
        "transition_count": len(observed), "source_clip_count": len(clips), "offline_source_clips": 0,
        "visual_effect_verified": False}


async def inspect_variant_layout(call, receipt: dict, current: dict, items: list[dict], structure: dict) -> tuple[list[dict], list[int]]:
    """Verify every raw entry before projecting source clips for ordinary QC."""
    variant = receipt["effects_variant"]
    if items != variant["raw_timeline_items"]:
        raise ValueError("effect working timeline layout changed")
    probes = []
    for index, item in enumerate(items):
        locator = {"track_type": "video", "track_index": 1, "item_index": index}
        if (await call("timeline_item", "get_unique_id", locator))["id"] != item["id"]:
            raise ValueError("effect raw item locator changed")
        probes.append({"item": item, "media": await call("timeline_item", "get_media_pool_item", locator)})
    with tempfile.TemporaryDirectory(prefix="openmontage-effect-readback-") as folder:
        path = Path(folder) / "Readback.drp"
        if not (await call("project_manager", "export_project", {"name": receipt["project"]["name"],
                "path": str(path), "with_stills_and_luts": True})).get("success"):
            raise ValueError("effect live structure export failed")
        verified = verify_imported_sequence(path, current, probes, receipt,
            variant["candidates"], variant["effects"], **({'native_in_frames': [
                row['source_start_frame'] for row in receipt['retime_variant']['exported_sequence']['clips']]}
                if receipt.get('retime_variant') else {}))
    rows = verified["clips"]
    clips = [row["item"] for row in rows]
    if clips != receipt["timeline_items"]:
        raise ValueError("effect logical clip bindings changed")
    tracks = structure["tracks"]["video"]["tracks"]
    if (len(tracks) != 1 or [row["timeline_item_id"] for row in tracks[0]["items"]]
            != [item["id"] for item in items]):
        raise ValueError("effect probe does not cover the exact raw sequence")
    # Projection is allowed only after every non-media entry was proven above.
    tracks[0]["items"] = [tracks[0]["items"][row["item_index"]] for row in rows]
    return clips, [row["item_index"] for row in rows]


def single_clip_window(cut, candidate, effects):
    transitions = {row['after_cut']: row for row in effects}
    first, last = candidate['record_start_frame'], candidate['record_end_frame']
    if cut - 1 in transitions:
        first = max(first, transitions[cut - 1]['end_frame'])
    if cut in transitions:
        last = min(last, transitions[cut]['start_frame'])
    if last - first < 3:
        raise ValueError('effect leaves insufficient independent single-clip samples')
    return first, last


def single_clip_frames(candidates: list[dict], effects: list[dict], media: dict, *, curves=None) -> None:
    """Place ordinary clip samples outside blends; composites are separate."""
    speed = {row['cut']: row for row in curves or []}
    for cut, candidate in enumerate(candidates, 1):
        start, end = candidate["record_start_frame"], candidate["record_end_frame"]
        first, last = single_clip_window(cut, candidate, effects)
        positions = (first, first + (last - first) // 2, last - 1)
        duration = end - start
        source_duration = candidate["source_end_frame"] - candidate["source_start_frame"]
        candidate["cut_index"] = cut
        candidate["frames"] = []
        for index, frame in enumerate(positions, 1):
            source = candidate["source_start_frame"] + (2 * (frame - start) * source_duration + duration) // (2 * duration)
            seconds = source / float(media[candidate['media_pool_item_id']]['fps'])
            if cut in speed:
                from scripts.openmontage_retime import mapped_source_position
                from fractions import Fraction
                position = mapped_source_position(speed[cut], frame)
                source, seconds = math.floor(position), float(position / Fraction(**speed[cut]['source_rate']))
            candidate["frames"].append({"index": index, "record_frame": frame,
                "expected_source_frame": source,
                "source_time_seconds": seconds})


def dissolve_review_positions(effect, curves=None):
    start, end = effect['start_frame'], effect['end_frame']
    positions = {start - 1, start, start + (end - start) // 2, end - 1, end}
    if curves:
        from scripts.openmontage_retime import speed_review_frames
        for curve in curves:
            if curve['cut'] in (effect['after_cut'], effect['after_cut'] + 1):
                positions.update(row['record_frame'] for row in speed_review_frames(curve)
                    if start <= row['record_frame'] < end)
    return sorted(positions)


def checked_effect_frames(job: Path, receipt: dict, checked: dict) -> None:
    review = checked.get("effects_review", {})
    expected = []
    clips = receipt["timeline_items"]
    for effect in receipt["effects_variant"]["effects"]:
        cut, start, end = effect["after_cut"], effect["start_frame"], effect["end_frame"]
        for frame in dissolve_review_positions(effect, receipt.get('retime_variant', {}).get('curves')):
            expected.append((cut, frame, clips[cut - 1]["id"], clips[cut]["id"]))
    frames, observations = review.get("frames", []), review.get("observations", [])
    method = review.get("status")
    ai_bound = (method == "explicitly_adopted_ai_observations"
                and checked.get("review_method") == method and bool(checked.get("ai_report_path"))
                and checked.get("human_frames_viewed") is False)
    if (not (method == "explicit_frame_observations" or ai_bound)
            or [(row["after_cut"], row["record_frame"], row["left_item_id"], row["right_item_id"]) for row in frames] != expected
            or [row["path"] for row in observations] != [row["path"] for row in frames]
            or any(not row.get("observation", "").strip() for row in observations)):
        raise ValueError("review every effect composite independently before picture approval")
    for frame in frames:
        path = Path(frame["path"])
        if path.is_symlink() or not path.resolve().is_relative_to(job) or not path.is_file():
            raise ValueError("reviewed effect composite is missing or outside the job")


async def capture_dissolve_frames(call, current: dict, live_items: list[dict],
                                  verified: dict, effects: list[dict], fps: float, output: Path, *, curves=None) -> list[dict]:
    """Capture timeline composites rather than pretend a dissolve is one clip.

    A verified transition can return either adjacent clip as the Color-page
    current item. Its timeline frame/timecode, both clip identities and unchanged
    full live layout are bound independently. No semantic or picture approval.
    """
    if verified["status"] != "native_effect_structure_verified":
        raise ValueError("verify imported effect structure before frame capture")
    if await call("timeline", "get_current") != current:
        raise ValueError("effect capture timeline changed")
    if (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"] != live_items:
        raise ValueError("effect capture layout changed")
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("effect capture frame rate is invalid")
    original_tc = (await call("timeline_markers", "get_current_timecode"))["timecode"]
    if ";" in original_tc:
        raise ValueError("drop-frame effect capture requires a separate timecode binding")
    page = (await call("resolve_control", "get_page"))["page"]
    output.mkdir()
    frames = []
    try:
        if page != "color":
            if not (await call("resolve_control", "open_page", {"page": "color"}))["success"]:
                raise ValueError("Resolve did not open the Color page")
        for effect in effects:
            cut = effect["after_cut"]
            left, right = verified["clips"][cut - 1]["item"], verified["clips"][cut]["item"]
            start, end = effect["start_frame"], effect["end_frame"]
            positions = dissolve_review_positions(effect, curves)
            for frame in positions:
                if not left["start"] <= frame < right["end"]:
                    raise ValueError("effect frame is outside adjacent clip coverage")
                seconds, ff = divmod(frame, round(fps))
                minutes, ss = divmod(seconds, 60)
                hh, mm = divmod(minutes, 60)
                tc = f"{hh:02}:{mm:02}:{ss:02}:{ff:02}"
                if not (await call("timeline_markers", "set_current_timecode", {"timecode": tc}))["success"]:
                    raise ValueError("effect capture playhead seek failed")
                actual_tc = (await call("timeline_markers", "get_current_timecode"))["timecode"]
                if actual_tc != tc or await call("timeline", "get_current") != current:
                    raise ValueError("effect capture timecode or timeline changed")
                identity = (await call("timeline_markers", "get_current_video_item"))["id"]
                allowed = ({left["id"]} if frame < start else {right["id"]} if frame >= end
                           else {left["id"], right["id"]})
                if identity not in allowed:
                    raise ValueError("effect frame resolved to an unrelated timeline item")
                path = output / f"dissolve-{cut}-frame-{frame}.png"
                if not (await call("project_settings", "export_frame_as_still", {"path": str(path)}))["success"]:
                    raise ValueError("Resolve effect frame export failed")
                if not path.is_file() or path.stat().st_size == 0:
                    raise ValueError("Resolve did not create the effect frame")
                frames.append({"path": str(path), "after_cut": cut, "record_frame": frame,
                    "timecode": actual_tc, "current_video_item_id": identity,
                    "left_item_id": left["id"], "right_item_id": right["id"],
                    "inside_transition": start <= frame < end,
                    "source": "resolve_timeline_composite", "visual_effect_verified": False})
        if (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"] != live_items:
            raise ValueError("effect layout changed during capture")
        return frames
    finally:
        if (await call("timeline", "get_current"))["id"] == current["id"]:
            await call("timeline_markers", "set_current_timecode", {"timecode": original_tc})
        if page != "color":
            await call("resolve_control", "open_page", {"page": page})


def verify_authored_project(before: Path, after: Path, sequence: dict, effects: list[dict], authored: list[dict]) -> dict:
    """Only the requested transition elements may differ in the offline DRP."""
    old, new = _archive(before), _archive(after)
    target = sequence["entry"]
    if set(old) != set(new) or any(old[name] != new[name] for name in old if name != target):
        raise ValueError("effect author changed other project entries")
    original, changed = _parse_sequence(old[target]), _parse_sequence(new[target])
    if len(authored) != len(effects):
        raise ValueError("effect author returned incomplete transition receipts")
    expected = {}
    for effect, result in zip(effects, authored):
        identity = result["transitionDbId"]
        if not identity or identity in expected:
            raise ValueError("effect author reused or omitted a transition identity")
        expected[identity] = effect
    observed = []
    items = changed.find("./VideoTrackVec/Element/Sm2TiTrack/Items")
    previous_clip_id = None
    for element in list(items):
        clip = element.find("Sm2TiVideoClip")
        if clip is not None:
            previous_clip_id = clip.attrib["DbId"]
        transition = element.find("Sm2TiTransition")
        if transition is None:
            continue
        identity = transition.attrib["DbId"]
        effect = expected.get(identity)
        if (effect is None or previous_clip_id != effect["left"]["timeline_item_id"]
                or transition.findtext("PrettyType") != "Cross Dissolve"
                or transition.findtext("AlignmentType") != "2"
                or int(transition.findtext("Start")) != effect["start_frame"]
                or int(transition.findtext("Duration")) != effect["duration_frames"]):
            raise ValueError("authored transition differs from the requested native boundary")
        observed.append(identity)
        items.remove(element)
    if set(observed) != set(expected) or len(observed) != len(expected) or _content(original) != _content(changed):
        raise ValueError("effect author changed existing clips, grades, audio or timeline structure")
    return {"status": "offline_structure_verified", "transition_count": len(observed),
        "other_project_entries_unchanged": True, "existing_timeline_content_unchanged": True,
        "native_import_verified": False, "visual_effect_verified": False}


async def prepare_dissolves(call, advanced, workspace: Path, job: Path, plan: dict,
                            receipt: dict, approved_sha: str, requests: list[dict]) -> dict:
    state = effects_state(job, approved_sha)
    if state.get("effects_preparation_status") == "preparing" or state.get("effects_execution_status") == "started":
        raise ValueError("effect attempt is still unresolved; inspect it before another preparation")
    if receipt.get("effects_variant") or receipt.get("style_variant", {}).get("layout_readback"):
        raise ValueError("nested effects or reference inset layers require a separately supported workflow")
    checked = checked_picture(job, receipt)
    if checked is None:
        raise ValueError("complete the parent picture checks before preparing effects")
    before = await inspect_live(call, receipt)
    media = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
    limits = await asyncio.to_thread(indexed_limits, plan)
    from scripts.openmontage_retime_effects import fresh_speed_basis, native_origin_options, verify_exported_speed_maps
    speed = await fresh_speed_basis(call, receipt, before[0], before[1], media)
    options = {'native_speed': speed} if speed is not None else {}
    effects = compile_dissolves(receipt, before[0], before[1], media, limits, requests, **options)
    single_clip_frames(copy.deepcopy(before[1]), effects, {row["id"]: row for row in media},
        **({'curves': speed['curves']} if speed is not None else {}))
    if before[2] != [{"transform": row["picture_repair"]["transform_after"],
                      "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]:
        raise ValueError("parent repaired geometry changed")
    output = job / ("effects-" + uuid.uuid4().hex)
    output.mkdir()
    path = output / "operation.json"
    result = {"format": "openmontage-effects-preparation-1", "job_id": job.name,
        "plan_sha256": approved_sha, "receipt_path": str(path), "status": "preparing",
        "effects": effects, "basis": {"current": before[0], "candidates": before[1], "geometry": before[2]},
        "picture_check_receipt_path": receipt.get("picture_check_receipt") or str(job / "picture-check-current.json"),
        "live_timeline_modified": False, "native_import_verified": False,
        "visual_effect_verified": False, "final_film": False}
    write_json(path, result)
    write_json(job / "effects-preparation-current.json", {"receipt_path": str(path)})
    try:
        if speed is not None:
            result['native_speed_basis'] = speed
        backup = output / "BeforeEffects.drp"
        if not (await call("project_manager", "export_project", {"name": receipt["project"]["name"],
                "path": str(backup), "with_stills_and_luts": True})).get("success"):
            raise ValueError("Resolve did not export the effect project backup")
        backup_sequence = select_exported_sequence(backup, receipt, before[1], **native_origin_options(speed))
        result.update(project_backup=str(backup), project_backup_sequence=backup_sequence)
        write_json(path, result)
        if await inspect_live(call, receipt) != before:
            raise ValueError("parent changed before native timeline export")
        original = output / "BeforeEffects.drt"
        if not (await call("timeline", "export_timeline_checked", {"path": str(original),
                "format": "drt", "require_temp_path": False})).get("success"):
            raise ValueError("Resolve did not export the native effect timeline")
        sequence = bind_exported_timeline(original, receipt, before[1], **native_origin_options(speed))
        if speed is not None:
            result['exported_speed_maps'] = await asyncio.to_thread(verify_exported_speed_maps,
                workspace, original, sequence, speed, receipt, media)
        exported_effects = copy.deepcopy(effects)
        for effect in exported_effects:
            for side in ("left", "right"):
                effect[side]["timeline_item_id"] = sequence["live_to_exported_item_ids"][effect[side]["timeline_item_id"]]
        result.update(native_timeline_export=str(original), exported_sequence=sequence,
            exported_effects=exported_effects, artifact_type="resolve_native_drt")
        write_json(path, result)
        authored = []
        source = original
        for index, effect in enumerate(exported_effects, 1):
            target = output / f"Effects-{index}.drt"
            if target.exists() or target.is_symlink():
                raise ValueError("effect output already exists; inspect the retained attempt")
            value = await advanced("place_transition", {"drpPath": str(source), "outputPath": str(target),
                "track": 1, "atFrame": effect["at_frame"], "durationFrames": effect["duration_frames"],
                "timelineUuid": sequence["timeline_uuid"]}, tool="drp")
            if (value.get("outputPath") != str(target) or value.get("timelineUuid") != sequence["timeline_uuid"]
                    or value.get("track") != 1 or value.get("atFrame") != effect["at_frame"]
                    or value.get("start") != effect["start_frame"] or value.get("durationFrames") != effect["duration_frames"]):
                raise ValueError("effect author returned a different target or transition")
            authored.append(value)
            result["authored"] = authored
            write_json(path, result)
            result["offline_verification"] = verify_authored_project(original, target, sequence, exported_effects[:index], authored)
            source = target
        if (await inspect_live(call, receipt) != before or await asyncio.to_thread(indexed_limits, plan) != limits
                or checked_picture(job, receipt) != checked):
            raise ValueError("parent picture or indexed range changed during effect preparation")
        result.update(status="effects_prepared_pending_native_import", prepared_timeline=str(source))
        write_json(path, result)
        return result
    except asyncio.CancelledError:
        result.update(status="cancelled", error="effect preparation cancelled; inspect retained files before a new attempt")
        write_json(path, result)
        raise
    except Exception as error:
        result.update(status="failed", error=str(error))
        write_json(path, result)
        raise


async def run_dissolve_preparation(workspace: Path, plan_path: str, approved_sha: str,
                                   requests: list[dict]) -> dict:
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    config_path = workspace / ".claude/montage-mcp.json"
    config = json.loads(config_path.read_text())["mcpServers"]["davinci-resolve-advanced"]
    server = StdioServerParameters(command=config["command"], args=config["args"],
        env={**os.environ, **config.get("env", {})})
    async with stdio_client(_server_from_config(config_path)) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            await call("resolve_control", "launch")
            async with stdio_client(server) as (offline_read, offline_write):
                async with ClientSession(offline_read, offline_write) as offline:
                    await offline.initialize()
                    async def advanced(action, args, *, tool):
                        return _tool_json(await offline.call_tool(tool, {"action": action, "args": args}))
                    return await prepare_dissolves(call, advanced, workspace, job, plan, receipt, approved_sha, requests)


async def inspect_dissolve_choices(call, job: Path, plan: dict, receipt: dict,
                                   duration_frames: int) -> dict:
    """Read eligible boundaries only; preparing rebinds the live basis again."""
    _integer(duration_frames, "duration_frames", 2)
    if receipt.get("effects_variant") or receipt.get("style_variant", {}).get("layout_readback"):
        raise ValueError("nested effects or reference inset layers require a separately supported workflow")
    checked = checked_picture(job, receipt)
    if checked is None:
        raise ValueError("complete the parent picture checks before inspecting effects")
    current, candidates, geometry = await inspect_live(call, receipt)
    if geometry != [{"transform": row["picture_repair"]["transform_after"],
                     "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]:
        raise ValueError("parent repaired geometry changed")
    media = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
    limits = await asyncio.to_thread(indexed_limits, plan)
    from scripts.openmontage_retime_effects import fresh_speed_basis
    speed = await fresh_speed_basis(call, receipt, current, candidates, media)
    choices = []
    for cut in range(1, len(candidates)):
        request = {"after_cut": cut, "kind": "cross_dissolve", "duration_frames": duration_frames}
        try:
            effects = compile_dissolves(receipt, current, candidates, media, limits, [request],
                **({'native_speed': speed} if speed is not None else {}))
            single_clip_frames(copy.deepcopy(candidates), effects, {row["id"]: row for row in media},
                **({'curves': speed['curves']} if speed is not None else {}))
        except ValueError as error:
            choices.append({"after_cut": cut, "eligible": False, "reason": str(error)})
        else:
            choices.append({"after_cut": cut, "eligible": True, "reason": ""})
    if await inspect_live(call, receipt) != (current, candidates, geometry):
        raise ValueError("parent changed during transition inspection")
    return {"job_id": job.name, "plan_sha256": plan["plan_sha256"],
        "duration_frames": duration_frames, "timeline_fps": float(receipt["timeline_fps"]),
        "choices": choices, "live_timeline_modified": False}


async def run_dissolve_inspection(workspace: Path, plan_path: str, approved_sha: str,
                                  duration_frames: int) -> dict:
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            await call("resolve_control", "launch")
            return await inspect_dissolve_choices(call, job, plan, receipt, duration_frames)


def effects_state(job: Path, sha: str) -> dict:
    """Latest preparation is navigation, never permission to replay an attempt."""
    pointer = job / "effects-preparation-current.json"
    if not pointer.is_file():
        return {}
    path = Path(json.loads(pointer.read_text())["receipt_path"])
    if (pointer.is_symlink() or path.is_symlink() or path.parent.is_symlink()
            or path.name != "operation.json" or path.parent.parent.resolve() != job.resolve()
            or not path.parent.name.startswith("effects-")):
        raise ValueError("effect preparation pointer must remain in this job")
    prepared = json.loads(path.read_text())
    if (prepared["job_id"] != job.name or prepared["plan_sha256"] != sha
            or prepared["receipt_path"] != str(path)):
        raise ValueError("effect preparation belongs to a different job or plan")
    state = {"effects_preparation_status": prepared["status"], "effects_receipt_path": str(path),
        "effects_prepared_count": len(prepared["effects"])}
    for name in ("import-attempt.json", "effect-job-attempt.json"):
        attempt = path.parent / name
        if attempt.exists():
            if attempt.is_symlink():
                raise ValueError("effect execution receipt must not be a link")
            value = json.loads(attempt.read_text())
            if (value["job_id"] != job.name or value["plan_sha256"] != sha
                    or value["receipt_path"] != str(attempt)):
                raise ValueError("effect execution belongs to a different job or plan")
            state.update(effects_execution_status=value["status"], effects_execution_receipt_path=str(attempt))
            if value.get("canonical_job_created"):
                state["effects_job_id"] = value["effects_job_id"]
    return state


async def read_audio_bindings(call, tracks: list[dict]) -> list[dict]:
    """Keep soundtrack media identities and raw source trims, not only names."""
    rows = []
    for track in tracks:
        for index, item in enumerate(track["items"]):
            locator = {"track_type": "audio", "track_index": track["index"], "item_index": index}
            if (await call("timeline_item", "get_unique_id", locator))["id"] != item["id"]:
                raise ValueError("effect audio locator changed")
            media = await call("timeline_item", "get_media_pool_item", locator)
            if not media.get("id"):
                raise ValueError("effect soundtrack has no linked media")
            rows.append({"track_index": track["index"], "item_index": index, "media_pool_item_id": media["id"],
                "source_start": (await call("timeline_item", "get_source_start_frame", locator))["frame"],
                "source_end": (await call("timeline_item", "get_source_end_frame", locator))["frame"]})
    return rows


async def restore_imported_inheritance(call, current, before, save_response, run_id):
    """Restore project inheritance only on a verified newly imported timeline.

    Resolve may omit this key from bulk settings after inheritance is enabled;
    read the named key. Bind any bridge archive to its actual version receipt.
    """
    if await call('timeline', 'get_current') != current:
        raise ValueError('new native timeline changed before inheritance restoration')
    if (await call('timeline', 'get_setting', {'name': 'useCustomSettings'}))['settings'] == '0':
        return []
    changed = await call('timeline', 'set_setting', {'name': 'useCustomSettings', 'value': '0',
        'analysis_run_id': run_id})
    save_response(changed)
    if not changed['success'] or (await call('timeline', 'get_setting', {'name': 'useCustomSettings'}))['settings'] != '0':
        raise ValueError('could not restore project inheritance on the new native timeline')
    after = (await call('timeline', 'list'))['timelines']
    old = {row['id']: row['name'] for row in before}
    archives = [row for row in after if row['id'] not in old]
    versioning = changed.get('_versioning', {})
    if versioning.get('archived') is True:
        versions = (await call('timeline_versioning', 'list_versions', {'timeline_name': current['name']}))['versions']
        recorded = [row for row in versions if row['version'] == versioning['archived_version']]
        if len(recorded) != 1 or len(archives) != 1 or archives[0]['name'] != recorded[0]['archived_timeline_name']:
            raise ValueError('native inheritance archive does not match its bridge version receipt')
    elif archives:
        raise ValueError('unexplained timeline appeared during native inheritance restoration')
    if {row['id']: row['name'] for row in after if row['id'] in old} != old:
        raise ValueError('existing timelines changed during native inheritance restoration')
    return archives


async def execute_prepared_dissolves(call, job: Path, plan: dict, receipt: dict,
                                    approved_sha: str, prepared_path: str) -> dict:
    """Import one native variant, retain uncertain writes and restore the parent.

    This is not a published App job or a picture approval. The result explicitly
    binds raw clip locators and composite frames for the later App integration.
    A preparation can be consumed once, even if the import response is lost.
    """
    from scripts.openmontage_audio import source_snapshot, audio_tracks
    from scripts.openmontage_style import read_grades, read_pipeline

    path = Path(prepared_path)
    if (path.name != "operation.json" or path.is_symlink() or path.parent.is_symlink()
            or path.parent.parent.resolve() != job.resolve() or not path.parent.name.startswith("effects-")):
        raise ValueError("effect preparation must remain in the parent job")
    prepared = json.loads(path.read_text())
    if (prepared["job_id"] != job.name or prepared["plan_sha256"] != approved_sha
            or prepared["receipt_path"] != str(path) or prepared["artifact_type"] != "resolve_native_drt"
            or prepared["status"] != "effects_prepared_pending_native_import"):
        raise ValueError("execution requires this job's completed native DRT preparation")
    artifacts = [Path(prepared[key]) for key in ("project_backup", "native_timeline_export", "prepared_timeline")]
    if any(value.is_symlink() or value.parent.resolve() != path.parent.resolve() for value in artifacts):
        raise ValueError("prepared effect artifacts must remain in the preparation")
    if checked_picture(job, receipt) is None:
        raise ValueError("complete parent picture checks before importing effects")
    before = await inspect_live(call, receipt)
    if before != (prepared["basis"]["current"], prepared["basis"]["candidates"], prepared["basis"]["geometry"]):
        raise ValueError("prepared parent picture or ranges changed")
    media = (await call("media_pool", "phase18a_inventory_snapshot"))["clips"]
    from scripts.openmontage_retime_effects import (
        fresh_speed_basis, native_origin_options, verify_exported_speed_maps,
        verify_speed_effect_archive, verify_speed_effect_parameters,
    )
    speed = await fresh_speed_basis(call, receipt, before[0], before[1], media)
    workspace = Path(receipt['retime_variant']['workspace_root']) if speed is not None else None
    origins = native_origin_options(speed)
    if select_exported_sequence(artifacts[0], receipt, before[1], **origins) != prepared["project_backup_sequence"]:
        raise ValueError("recoverable effect project backup changed")
    requests = [{key: effect[key] for key in ("after_cut", "kind", "duration_frames")} for effect in prepared["effects"]]
    if compile_dissolves(receipt, before[0], before[1], media, indexed_limits(plan), requests,
            **({'native_speed': speed} if speed is not None else {})) != prepared["effects"]:
        raise ValueError("prepared indexed transition handles changed")
    sequence = bind_exported_timeline(artifacts[1], receipt, before[1], **origins)
    if speed is not None:
        verify_exported_speed_maps(workspace, artifacts[1], sequence, speed, receipt, media)
    exported_effects = copy.deepcopy(prepared["effects"])
    for effect in exported_effects:
        for side in ("left", "right"):
            effect[side]["timeline_item_id"] = sequence["live_to_exported_item_ids"][effect[side]["timeline_item_id"]]
    if sequence != prepared["exported_sequence"] or exported_effects != prepared["exported_effects"]:
        raise ValueError("prepared native export bindings changed")
    verify_authored_project(artifacts[1], artifacts[2], sequence, exported_effects, prepared["authored"])
    source = await source_snapshot(call, receipt)
    audio = await audio_tracks(call)
    audio_bindings = await read_audio_bindings(call, audio)
    grades, pipeline = await read_grades(call, before[1]), await read_pipeline(call)
    settings = (await call("timeline", "get_setting"))["settings"]
    timelines = (await call("timeline", "list"))["timelines"]

    async def native_ranges(candidates):
        rows = []
        for candidate in candidates:
            locator = {"track_type": "video", "track_index": 1, "item_index": candidate["item_index"]}
            if (await call("timeline_item", "get_unique_id", locator))["id"] != candidate["timeline_item_id"]:
                raise ValueError("effect source range locator changed")
            rows.append({"start": (await call("timeline_item", "get_source_start_frame", locator))["frame"],
                "end": (await call("timeline_item", "get_source_end_frame", locator))["frame"],
                "right_offset": (await call("timeline_item", "get_right_offset", locator))["offset"]})
        return rows

    ranges = await native_ranges(before[1])
    if await inspect_live(call, receipt) != before or await audio_tracks(call) != audio:
        raise ValueError("parent changed before native effect import")
    attempt = path.parent / "import-attempt.json"
    result = {"format": "openmontage-effects-execution-1", "job_id": job.name, "plan_sha256": approved_sha,
        "prepared_receipt_path": str(path), "receipt_path": str(attempt), "status": "started",
        "canonical_job_created": False, "native_import_verified": False, "visual_effect_verified": False,
        "audio_review": "audio_not_reviewed", "final_film": False}
    with attempt.open("x") as stream:
        json.dump(result, stream)
    output = path.parent / "native-execution"
    try:
        output.mkdir()
        imported = await call("timeline", "import_timeline_checked", {"path": str(artifacts[2]),
            "timeline_name": "OpenMontage Effects " + path.parent.name[-12:],
            "import_source_clips": False, "require_temp_path": False})
        result["import_response"] = imported
        write_json(attempt, result)
        after = (await call("timeline", "list"))["timelines"]
        prior = {row["id"]: row["name"] for row in timelines}
        fresh = [row for row in after if row["id"] not in prior]
        if (imported.get("success") is not True or imported.get("created_new") is not True
                or len(fresh) != 1 or fresh[0]["id"] != imported.get("id")
                or {row["id"]: row["name"] for row in after if row["id"] in prior} != prior):
            raise ValueError("native effect import did not create exactly one independent timeline")
        result["working_timeline"] = fresh[0]
        write_json(attempt, result)
        await call("timeline", "set_current", {"index": fresh[0]["index"]})
        current = await call("timeline", "get_current")
        if current["id"] != fresh[0]["id"] or current["name"] != fresh[0]["name"]:
            raise ValueError("new effect timeline selection failed")
        items = (await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"]
        probes = []
        for index, item in enumerate(items):
            locator = {"track_type": "video", "track_index": 1, "item_index": index}
            if (await call("timeline_item", "get_unique_id", locator))["id"] != item["id"]:
                raise ValueError("imported raw item locator changed")
            probe = {'item': item, 'media': await call('timeline_item', 'get_media_pool_item', locator)}
            if speed is not None and probe['media'].get('id'):
                probe.update(source_start=(await call('timeline_item', 'get_source_start_frame', locator))['frame'],
                    source_end=(await call('timeline_item', 'get_source_end_frame', locator))['frame'])
            probes.append(probe)
        readback = output / "ImportedReadback.drp"
        if not (await call("project_manager", "export_project", {"name": receipt["project"]["name"],
                "path": str(readback), "with_stills_and_luts": True})).get("success"):
            raise ValueError("native effect readback export failed")
        verified = verify_imported_sequence(readback, current, probes, receipt, before[1], prepared["effects"], **origins)
        if speed is not None:
            speed_structure = verify_speed_effect_archive(workspace, readback, current, probes, receipt, media, prepared['effects'])
            await verify_speed_effect_parameters(workspace, artifacts[0], prepared['project_backup_sequence']['entry'],
                readback, speed_structure)
        candidates, geometry = [], []
        for row, parent in zip(verified["clips"], before[1]):
            candidate = {**copy.deepcopy(parent), "item_index": row["item_index"], "timeline_item_id": row["item"]["id"]}
            candidates.append(candidate)
            locator = {"track_type": "video", "track_index": 1, "item_index": row["item_index"]}
            geometry.append({"transform": await call("timeline_item", "get_transform", locator),
                "crop": await call("timeline_item", "get_crop", locator)})
        if await native_ranges(candidates) != ranges or geometry != before[2]:
            raise ValueError("native effect import changed source ranges or picture geometry")
        child_settings = (await call("timeline", "get_setting"))["settings"]
        if any(settings[key] != child_settings[key] for key in settings.keys() & child_settings.keys()
                if key.startswith(("color", "timeline", "hdr"))):
            raise ValueError("imported picture pipeline settings differ from the parent")
        archives = []
        if child_settings["useCustomSettings"] != "0":
            changed = await call("timeline", "set_setting", {"name": "useCustomSettings", "value": "0",
                "analysis_run_id": "openmontage-" + path.parent.name})
            result["settings_mutation_response"] = changed
            write_json(attempt, result)
            if not changed["success"]:
                raise ValueError("could not restore project inheritance on the new effect timeline")
            after_settings = (await call("timeline", "list"))["timelines"]
            archives = [row for row in after_settings if row["id"] not in {value["id"] for value in after}]
            versioning = changed.get("_versioning", {})
            if versioning.get("archived") is True:
                versions = (await call("timeline_versioning", "list_versions", {"timeline_name": current["name"]}))["versions"]
                recorded = [row for row in versions if row["version"] == versioning["archived_version"]]
                if (len(recorded) != 1 or len(archives) != 1
                        or archives[0]["name"] != recorded[0]["archived_timeline_name"]):
                    raise ValueError("native inheritance archive does not match the bridge version receipt")
            elif archives:
                raise ValueError("unexplained extra timeline appeared during inheritance restoration")
            if {row["id"]: row["name"] for row in after_settings if row["id"] in {value["id"] for value in after}} != {
                    row["id"]: row["name"] for row in after}:
                raise ValueError("existing timelines changed during inheritance restoration")
        result["recoverable_archives"] = archives
        if await read_pipeline(call) != pipeline:
            raise ValueError("imported effect pipeline differs from the parent")
        child_grades = await read_grades(call, candidates)
        def grade_content(values):
            return [{key: value for key, value in row["item"].items() if key != "id"} for row in values]
        def audio_content(values):
            return [{**track, "items": [{key: value for key, value in item.items() if key != "id"}
                for item in track["items"]]} for track in values]
        child_audio = await audio_tracks(call)
        if (grade_content(child_grades) != grade_content(grades) or audio_content(child_audio) != audio_content(audio)
                or await read_audio_bindings(call, child_audio) != audio_bindings):
            raise ValueError("imported effect changed existing grades or audio content")
        name = "OpenMontage Effects " + path.parent.name[-12:]
        if not (await call("timeline", "set_name", {"name": name}))["success"]:
            raise ValueError("could not name the new effect timeline")
        renamed = await call("timeline", "get_current")
        if renamed != {**current, "name": name}:
            raise ValueError("new effect timeline name did not read back")
        frames = await capture_dissolve_frames(call, renamed, items, verified, prepared["effects"],
            receipt["timeline_fps"], output / "composite-frames",
            **({'curves': speed['curves']} if speed is not None else {}))
        if (await native_ranges(candidates) != ranges or await read_grades(call, candidates) != child_grades
                or await audio_tracks(call) != child_audio or await read_audio_bindings(call, child_audio) != audio_bindings
                or await read_pipeline(call) != pipeline):
            raise ValueError("native effect content changed during frame capture")
        final_readback = output / "EffectsVerified.drp"
        if not (await call("project_manager", "export_project", {"name": receipt["project"]["name"],
                "path": str(final_readback), "with_stills_and_luts": True})).get("success"):
            raise ValueError("final native effect readback export failed")
        verified = verify_imported_sequence(final_readback, renamed, probes, receipt, before[1], prepared["effects"], **origins)
        if speed is not None:
            final_speed = verify_speed_effect_archive(workspace, final_readback, renamed, probes, receipt, media, prepared['effects'])
            await verify_speed_effect_parameters(workspace, artifacts[0], prepared['project_backup_sequence']['entry'],
                final_readback, final_speed)
            from scripts.openmontage_native_history import compare_recovered_parameters
            if not await asyncio.to_thread(compare_recovered_parameters, workspace,
                    _parse_sequence(_archive(readback)[speed_structure['entry']]),
                    _parse_sequence(_archive(final_readback)[final_speed['entry']])):
                raise ValueError('new speed/effect native parameters changed during frame capture')
            result['speed_structure'] = final_speed
        final_timelines = (await call("timeline", "list"))["timelines"]
        if {row["id"]: row["name"] for row in final_timelines} != {
                **prior, fresh[0]["id"]: name, **{row["id"]: row["name"] for row in archives}}:
            raise ValueError("native effect execution has an unexplained timeline change")
        result.update(status="native_effect_variant_pending_review", native_import_verified=True,
            working_timeline=renamed, structure=verified, raw_timeline_items=items,
            review_candidates=candidates, review_geometry=geometry, native_ranges=ranges,
            grade_readback=child_grades, pipeline=pipeline, audio=child_audio, audio_bindings=audio_bindings,
            initial_imported_readback_path=str(readback), imported_readback_path=str(final_readback), after_frames=frames)
    except BaseException as error:
        result.update(status="failed_requires_inspection", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        try:
            await open_working_copy(call, receipt)
            if (await inspect_live(call, receipt) != before or await source_snapshot(call, receipt) != source
                    or await audio_tracks(call) != audio or await read_grades(call, before[1]) != grades
                    or await read_audio_bindings(call, audio) != audio_bindings or await read_pipeline(call) != pipeline):
                raise ValueError("original or parent content changed during native effect import")
            result["original_and_parent_unchanged"] = True
        except BaseException as error:
            result.update(status="failed_requires_inspection", error=f"{type(error).__name__}: {error}")
            raise
        finally:
            write_json(attempt, result)
    return result


async def run_dissolve_execution(workspace: Path, plan_path: str, approved_sha: str, prepared_path: str) -> dict:
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    state = effects_state(job, approved_sha)
    if (state.get("effects_receipt_path") != prepared_path
            or state.get("effects_preparation_status") != "effects_prepared_pending_native_import"
            or state.get("effects_execution_status") is not None):
        raise ValueError("execute only the latest unattempted effect preparation; inspect retained attempts")
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return _tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}))
            await call("resolve_control", "launch")
            native = await execute_prepared_dissolves(call, job, plan, receipt, approved_sha, prepared_path)
            return await publish_effect_job(call, workspace, job, plan, receipt, approved_sha, native["receipt_path"])


async def publish_effect_job(call, workspace: Path, parent: Path, plan: dict, receipt: dict,
                             sha: str, native_receipt_path: str) -> dict:
    """Make one independently reviewable child from the completed native import.

    No additional import, audio append or inherited picture/playback approval.
    Failed publication is retained and cannot silently repeat native mutations.
    """
    from scripts.openmontage_preview import capture_job_frames
    from scripts.openmontage_audio import inherit_applied_music, source_snapshot
    from scripts.openmontage_rhythm import rhythm_artifacts, copy_rhythm_artifacts
    path = Path(native_receipt_path)
    if (path.name != "import-attempt.json" or path.is_symlink() or path.parent.is_symlink()
            or path.parent.parent.resolve() != parent.resolve() or not path.parent.name.startswith("effects-")):
        raise ValueError("effect publication requires the exact parent native import receipt")
    native = json.loads(path.read_text())
    if (native["job_id"] != parent.name or native["plan_sha256"] != sha
            or native["status"] != "native_effect_variant_pending_review"
            or native.get("native_import_verified") is not True
            or native.get("original_and_parent_unchanged") is not True):
        raise ValueError("finish native effect import and parent verification before publication")
    if receipt.get("effects_variant") or receipt.get("style_variant", {}).get("layout_readback"):
        raise ValueError("nested effects or reference inset layers require a separately supported workflow")
    prepared = json.loads(Path(native["prepared_receipt_path"]).read_text())
    rhythm = rhythm_artifacts(parent, sha)
    parent_before = await inspect_live(call, receipt)
    if parent_before != (prepared["basis"]["current"], prepared["basis"]["candidates"], prepared["basis"]["geometry"]):
        raise ValueError("parent picture changed before effect task publication")
    original = await source_snapshot(call, receipt)
    attempt = path.parent / "effect-job-attempt.json"
    result = {"format": "openmontage-effects-job-1", "job_id": parent.name, "plan_sha256": sha,
        "status": "started", "native_execution_receipt_path": str(path), "receipt_path": str(attempt),
        "canonical_job_created": False, "visual_effect_verified": False,
        "audio_review": "audio_not_reviewed", "final_film": False}
    with attempt.open("x") as stream:
        json.dump(result, stream)
    child = workspace / "work" / ("openmontage-app-" + uuid.uuid4().hex)
    joint_variant = None
    def save():
        write_json(attempt, result)
        write_json(parent / "effects-execution-current.json", result)
        if child.is_dir():
            write_json(child / "effects-job-operation.json", result)
            if joint_variant is not None:
                from scripts.openmontage_retime_effects import joint_speed_publication
                write_json(child / "retime-job-operation.json", joint_speed_publication(
                    parent, child, sha, joint_variant,
                    result['status'] == 'effects_variant_pending_review' and result['canonical_job_created'],
                    failure=result.get('error') if result['status'] == 'failed_requires_inspection' else None))
    try:
        child.mkdir()
        result.update(effects_job_id=child.name, effects_plan_path=str(child / "assembly-plan.json"))
        save()
        rows = (await call("timeline", "list"))["timelines"]
        matches = [row for row in rows if row["id"] == native["working_timeline"]["id"]
                   and row["name"] == native["working_timeline"]["name"]]
        if len(matches) != 1:
            raise ValueError("retained native effect timeline is unavailable or renamed")
        variant = copy.deepcopy(receipt)
        for key in ("picture_check_receipt", "picture_preview", "project_export"):
            variant.pop(key, None)
        variant.update(source_timeline=receipt["working_timeline"], working_timeline=matches[0],
            timeline_items=[row["item"] for row in native["structure"]["clips"]],
            effects_variant={"parent_job_id": parent.name, "operation_receipt_path": str(attempt),
                "native_execution_receipt_path": str(path), "effects": copy.deepcopy(prepared["effects"]),
                "raw_timeline_items": native["raw_timeline_items"], "candidates": native["review_candidates"],
                "grade_readback": [row["item"] for row in native["grade_readback"]], "pipeline": native["pipeline"]})
        # Preparation describes the parent. The published variant describes the
        # imported clips; keep the original identities in the retained receipt.
        for effect in variant["effects_variant"]["effects"]:
            cut = effect["after_cut"]
            effect["left"]["timeline_item_id"] = variant["timeline_items"][cut - 1]["id"]
            effect["right"]["timeline_item_id"] = variant["timeline_items"][cut]["id"]
        if receipt.get('retime_variant'):
            from scripts.openmontage_retime_effects import joint_review_candidates, rebound_effect_speed
            media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
            candidates = joint_review_candidates(native['speed_structure'],
                receipt['retime_variant']['basis_candidates'], receipt['retime_variant']['curves'],
                variant['effects_variant']['effects'], media)
            variant['effects_variant']['candidates'] = candidates
            joint_variant = rebound_effect_speed(receipt['retime_variant'], native, candidates, child)
            variant['retime_variant'] = joint_variant
            save()
        if variant.get("style_variant"):
            variant["style_variant"]["grade_readback"] = variant["effects_variant"]["grade_readback"]
        await open_working_copy(call, variant)
        current, candidates, geometry = await inspect_live(call, variant)
        if geometry != native["review_geometry"]:
            raise ValueError("retained effect picture changed before child publication")
        await inherit_applied_music(call, parent, child, variant, sha)
        captured = child / ("preview-" + uuid.uuid4().hex)
        captured.mkdir()
        frames = await capture_job_frames(call, variant, current, candidates, captured)
        if await inspect_live(call, variant) != (current, candidates, geometry):
            raise ValueError("effect picture changed during independent child capture")
        capture = {"job_id": child.name, "plan_sha256": sha, "operation": "frames", "status": "frames_ready_for_review",
            "picture_verification": "pending", "picture_preview": None, "frames": frames,
            "review_timeline": current, "review_candidates": candidates, "review_geometry": geometry,
            "frame_capture_receipt": str(captured / "operation.json"), "final_film": False,
            "audio_review": "audio_not_reviewed"}
        write_json(captured / "operation.json", capture)
        write_json(child / "preview-current.json", capture)
        await open_working_copy(call, receipt)
        if await inspect_live(call, receipt) != parent_before or await source_snapshot(call, receipt) != original:
            raise ValueError("parent or original changed during effect child publication")
        # Only publish canonical artifacts after all native and parent checks.
        copy_rhythm_artifacts(parent, child, sha, rhythm)
        write_json(child / "resolve-receipt.json", variant)
        write_json(child / "assembly-plan.json", plan)
        from scripts.openmontage_project import ARTIFACTS
        for name in ARTIFACTS:
            artifact_path = parent / (name + ".json")
            if artifact_path.is_file():
                write_json(child / (name + ".json"), json.loads(artifact_path.read_text()))
        result.update(status="effects_variant_pending_review", canonical_job_created=True,
            working_timeline=current, after_frames=frames)
        save()
        return result
    except BaseException as error:
        result.update(status="failed_requires_inspection", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        try:
            await open_working_copy(call, receipt)
        except BaseException as error:
            result.update(status="failed_requires_inspection", error=f"{type(error).__name__}: {error}")
            raise
        finally:
            save()
