"""Closed official API templates for production assembly.

These are native API operations, not a vendor host bootstrap. Filesystem,
source hashes, authorization and durable execution state stay in the caller.
Every script checks the exact native context and local Disk library again.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from scripts.resolve_grade_actions import NATIVE_GRADE_HELPERS
from scripts.resolve_official_actions import HDR_PROBE_SETTINGS


class ProductionActionError(ValueError):
    pass


HELPERS = '''
def integer(value):
    if type(value) not in (int, float) or value != int(value) or abs(value) > 10**12:
        raise ValueError("native frame/count is not an integer")
    return int(value)

def context():
    manager = resolve.GetProjectManager()
    database = manager.GetCurrentDatabase()
    if not isinstance(database, dict) or database.get("DbType") != "Disk":
        raise ValueError("production requires local Disk library")
    project = manager.GetCurrentProject()
    timeline = project.GetCurrentTimeline() if project else None
    return {"project_id": project.GetUniqueId() if project else None,
        "timeline_id": timeline.GetUniqueId() if timeline else None}

def timelines():
    count = integer(p.GetTimelineCount())
    if not 0 <= count <= 1000:
        raise ValueError("timeline count exceeds bound")
    return [{"name": row.GetName(), "id": row.GetUniqueId(), "index": i}
        for i in range(1, count+1) for row in [p.GetTimelineByIndex(i)]]

def inventory():
    pool = p.GetMediaPool()
    # Timelines also appear as MediaPoolItems with no file path. Exclude only
    # objects proven by Timeline.GetMediaPoolItem, never by display name.
    timeline_media = set()
    for row in timelines():
        native = p.GetTimelineByIndex(row["index"]).GetMediaPoolItem()
        if not native:
            raise ValueError("timeline media identity unavailable")
        timeline_media.add(native.GetUniqueId())
    clips = []
    folders = [pool.GetRootFolder()]
    visited = 0
    while folders:
        folder = folders.pop()
        visited += 1
        if visited > 64:
            raise ValueError("media folder bound exceeded")
        for clip in folder.GetClipList() or []:
            if clip.GetUniqueId() in timeline_media:
                continue
            props = clip.GetClipProperty() or {}
            clips.append({"id": clip.GetUniqueId(), "name": clip.GetName(),
                "file_path": props.get("File Path") or props.get("FilePath"),
                "fps": props.get("FPS"), "frames": props.get("Frames")})
            if len(clips) > 64:
                raise ValueError("production media bound exceeded")
        folders.extend(folder.GetSubFolderList() or [])
    return {"media_pool_id": pool.GetUniqueId(),
        "clips": sorted(clips, key=lambda row: (str(row["id"]), str(row["file_path"])))}

def media(identifier):
    matches = []
    folders = [p.GetMediaPool().GetRootFolder()]
    visited = 0
    while folders:
        folder = folders.pop()
        visited += 1
        if visited > 64:
            raise ValueError("media folder bound exceeded")
        matches.extend(clip for clip in folder.GetClipList() or [] if clip.GetUniqueId() == identifier)
        folders.extend(folder.GetSubFolderList() or [])
    if len(matches) != 1:
        raise ValueError("native media identity is missing or ambiguous")
    return matches[0]

def item_summary(item, kind, track, index):
    source = item.GetMediaPoolItem()
    start = integer(item.GetStart())
    end = integer(item.GetEnd())
    duration = integer(item.GetDuration())
    source_start = integer(item.GetSourceStartFrame())
    if duration != end-start:
        raise ValueError("timeline duration disagrees with range")
    return {"timeline_item_id": item.GetUniqueId(), "name": item.GetName(),
        "track_type": kind, "track_index": track, "item_index": index,
        "start": start, "end": end, "duration": duration,
        "source_start": source_start, "source_end": source_start+duration,
        "native_source_end": integer(item.GetSourceEndFrame()),
        "right_offset": integer(item.GetRightOffset()),
        "media_pool_item_id": source.GetUniqueId() if source else None,
        "media_pool_item_name": source.GetName() if source else None,
        "file_path": source.GetClipProperty("File Path") if source else None}

def structure(timeline):
    tracks = {}
    total = 0
    for kind in ["video", "audio", "subtitle"]:
        count = integer(timeline.GetTrackCount(kind))
        if not 0 <= count <= 16:
            raise ValueError("production track bound exceeded")
        rows = []
        for index in range(1, count+1):
            items = timeline.GetItemListInTrack(kind, index) or []
            total += len(items)
            if total > 256:
                raise ValueError("production item bound exceeded")
            rows.append({"track_index": index, "item_count": len(items),
                "items": [item_summary(item, kind, index, offset) for offset,item in enumerate(items)]})
        tracks[kind] = {"track_count": count, "tracks": rows}
    return {"name": timeline.GetName(), "id": timeline.GetUniqueId(),
        "start_frame": integer(timeline.GetStartFrame()), "end_frame": integer(timeline.GetEndFrame()),
        "start_timecode": timeline.GetStartTimecode(), "tracks": tracks,
        "item_count": total, "markers": timeline.GetMarkers() or {}}

def locator():
    items = t.GetItemListInTrack(data["track_type"], data["track_index"]) or []
    if data["item_index"] >= len(items):
        raise ValueError("native timeline item locator missing")
    return items[data["item_index"]]

def positioned(rows, timeline):
    built = []
    for row in rows:
        clip = media(row["media_pool_item_id"])
        frames = int(clip.GetClipProperty("Frames"))
        if not 0 <= row["start_frame"] < row["end_frame"] <= frames:
            raise ValueError("native source range outside media")
        built.append({"mediaPoolItem": clip, "startFrame": row["start_frame"],
            "endFrame": row["end_frame"], "recordFrame": integer(timeline.GetStartFrame())+row["record_frame"],
            "trackIndex": row["track_index"], "mediaType": row["media_type"]})
    return built

def rendering():
    value = p.IsRenderingInProgress() if p else False
    if type(value) is not bool:
        raise ValueError("native rendering state unavailable")
    return value

def gallery_snapshot():
    gallery = p.GetGallery()
    if gallery is None:
        value = {"available": False}
    else:
        rows = []
        albums = gallery.GetGalleryStillAlbums()
        if albums is not None:
            if not isinstance(albums, (list, tuple)) or len(albums) > 64:
                raise ValueError("gallery album inventory exceeds bound")
            for index, album in enumerate(albums):
                stills = album.GetStills()
                if stills is not None and (not isinstance(stills, (list, tuple)) or len(stills) > 256):
                    raise ValueError("gallery still inventory exceeds bound")
                rows.append({"index": index, "name": gallery.GetAlbumName(album),
                    "still_count": len(stills) if stills is not None else None,
                    "labels": [album.GetLabel(still) for still in stills] if stills is not None else None})
        current = gallery.GetCurrentStillAlbum()
        value = {"available": True, "albums": rows if albums is not None else None,
            "current_album_name": gallery.GetAlbumName(current) if current is not None else None}
    return value

def snapshot(full=True, inspection=False, view=False, source_color=False, grades=False, gallery=False):
    value = {"context": context(), "project": {"name": p.GetName(), "id": p.GetUniqueId()} if p else None,
        "rendering": rendering(),
        "timelines": timelines() if p else [],
        "inventory": inventory() if p and full else None,
        "structure": structure(t) if t and full else None,
        "settings": p.GetSetting() if p and full else None}
    if inspection:
        if not full or not t:
            raise ValueError("inspection snapshot requires a current full timeline")
        geometry = {}
        for track in value["structure"]["tracks"]["video"]["tracks"]:
            items = t.GetItemListInTrack("video", track["track_index"]) or []
            if len(items) != len(track["items"]):
                raise ValueError("timeline changed during inspection snapshot")
            for item, row in zip(items, track["items"]):
                if item.GetUniqueId() != row["timeline_item_id"]:
                    raise ValueError("timeline item identity changed during inspection snapshot")
                geometry[row["timeline_item_id"]] = {
                    "transform": {key: item.GetProperty(key) for key in ["Pan", "Tilt", "ZoomX", "ZoomY", "ZoomGang",
                        "RotationAngle", "AnchorPointX", "AnchorPointY", "Pitch", "Yaw", "FlipX", "FlipY"]},
                    "crop": {key: item.GetProperty(key) for key in ["CropLeft", "CropRight", "CropTop", "CropBottom", "CropSoftness", "CropRetain"]}}
        value["inspection"] = {"geometry": geometry, "timeline_frame_rate": t.GetSetting("timelineFrameRate")}
    if view:
        if not full or not t:
            raise ValueError("view snapshot requires a current full timeline")
        value["view"] = {"page": resolve.GetCurrentPage(), "timecode": t.GetCurrentTimecode()}
    if source_color:
        if not full or not inspection or not t:
            raise ValueError("source color snapshot requires full timeline inspection")
        properties = {}
        for row in value["inventory"]["clips"]:
            native = media(row["id"]).GetClipProperty() or {}
            properties[row["id"]] = {key: native[key] for key in ("File Path", "Input Color Space", "Input Gamma") if key in native}
        value["source_color"] = {"timeline_settings": {"useCustomSettings": t.GetSetting("useCustomSettings")},
            "media_properties": properties}
    if grades:
        if not full or not inspection or not t:
            raise ValueError("grade snapshot requires full timeline inspection")
        reports = {}
        for track in value["structure"]["tracks"]["video"]["tracks"]:
            items = t.GetItemListInTrack("video", track["track_index"]) or []
            if len(items) != len(track["items"]):
                raise ValueError("timeline changed during grade snapshot")
            for item, row in zip(items, track["items"]):
                if item.GetUniqueId() != row["timeline_item_id"]:
                    raise ValueError("grade snapshot item identity changed")
                reports[row["timeline_item_id"]] = grade_boundary(item)
        value["grades"] = reports
    if gallery:
        if not full:
            raise ValueError("gallery snapshot requires full project inspection")
        value["gallery"] = gallery_snapshot()
    return value

before_context = context()
if before_context != expected:
    raise ValueError("native project/timeline context changed")
manager = resolve.GetProjectManager()
p = manager.GetCurrentProject()
t = p.GetCurrentTimeline() if p else None
'''


@dataclass(frozen=True)
class NativeAction:
    required: frozenset[str]
    body: str
    writes: bool = False
    optional: frozenset[str] = frozenset()


NAVIGATION_OBSERVATION = '''
database = manager.GetCurrentDatabase()
folder = manager.GetCurrentFolder()
projects = manager.GetProjectListInCurrentFolder() or []
if (not isinstance(database, dict) or database.get("DbType") != "Disk"
        or not isinstance(database.get("DbName"), str) or not database["DbName"]
        or not isinstance(folder, str) or not folder
        or not isinstance(projects, (list, tuple)) or len(projects) > 1000
        or any(not isinstance(name, str) or not name for name in projects)):
    raise ValueError("local navigation library or project inventory is unavailable")
value = {"project": {"id": p.GetUniqueId(), "name": p.GetName()} if p else None,
    "projects": list(projects), "rendering": rendering(), "database": database["DbName"],
    "folder": folder, "timelines": timelines() if p else [],
    "timeline": {"id": t.GetUniqueId(), "name": t.GetName()} if t else None}
'''

# Resolve identifies the project-library root with an empty folder name.
# Keep the historical non-root write template byte-for-byte reproducible.
ROOT_NAVIGATION_OBSERVATION = NAVIGATION_OBSERVATION.replace(
    'or not isinstance(folder, str) or not folder',
    'or not isinstance(folder, str)')


ACTION = {
    ('production', 'navigation_observe'): NativeAction(frozenset(), ROOT_NAVIGATION_OBSERVATION),
    ('timeline', 'duplicate_color_child'): NativeAction(frozenset({'name','timeline_id'}), '''
if t.GetUniqueId() != data["timeline_id"] or any(row["name"] == data["name"] for row in timelines()):
    raise ValueError("color duplicate parent/name changed")
parent = t
original_timecode = parent.GetCurrentTimecode()
original_structure = structure(parent)
child = parent.DuplicateTimeline(data["name"])
if not child or child.GetUniqueId() == parent.GetUniqueId():
    raise ValueError("color duplicate is not distinct")
child_structure = structure(child)
if not p.SetCurrentTimeline(parent):
    raise ValueError("color duplicate did not restore its parent")
if parent.GetCurrentTimecode() != original_timecode and not parent.SetCurrentTimecode(original_timecode):
    raise ValueError("color duplicate did not restore parent playhead")
if p.GetCurrentTimeline().GetUniqueId() != data["timeline_id"] or parent.GetCurrentTimecode() != original_timecode:
    raise ValueError("color duplicate parent/playhead did not roundtrip")
value = {"success": True, "id": child.GetUniqueId(), "name": child.GetName(),
    "original_id": parent.GetUniqueId(), "source_before": original_structure,
    "source_after": structure(parent), "child_structure": child_structure}
''', True),
    ('timeline', 'observe_color_duplicate'): NativeAction(frozenset({'index','timeline_id','name'}), '''
child = p.GetTimelineByIndex(data["index"])
if (not child or child.GetUniqueId() != data["timeline_id"] or child.GetName() != data["name"]
        or child.GetUniqueId() == t.GetUniqueId()):
    raise ValueError("color duplicate observation target changed")
value = {"id": child.GetUniqueId(), "name": child.GetName(), "original_id": t.GetUniqueId(),
    "source_after": structure(t), "child_structure": structure(child)}
'''),
    ('timeline_item_color', 'add_bound_local_version'): NativeAction(frozenset({'track_type','track_index','item_index',
        'timeline_item_id','media_pool_item_id','name','expected_version'}), '''
item = locator()
if (data["track_type"] != "video" or item.GetUniqueId() != data["timeline_item_id"]
        or item.GetMediaPoolItem().GetUniqueId() != data["media_pool_item_id"]
        or item.GetCurrentVersion() != data["expected_version"]):
    raise ValueError("local grade version target/current version changed")
names = item.GetVersionNameList(0)
if not isinstance(names, (list, tuple)) or data["name"] in names:
    raise ValueError("new local grade version name is not unique")
if not item.AddVersion(data["name"], 0):
    raise ValueError("new local grade version failed")
current = item.GetCurrentVersion()
import time
for attempt in range(30):
    current = item.GetCurrentVersion()
    if current == {"versionName": data["name"], "versionType": 0} and data["name"] in (item.GetVersionNameList(0) or []):
        break
    time.sleep(0.05)
else:
    raise ValueError("new local grade version is not selected")
value = {"success": True, "timeline_item_id": item.GetUniqueId(), "version": current}
''', True),
    ('timeline_item_color', 'apply_bound_drx'): NativeAction(frozenset({'track_type','track_index','item_index',
        'timeline_item_id','media_pool_item_id','path','expected_version','expected_nodes'}), '''
item = locator()
if (data["track_type"] != "video" or item.GetUniqueId() != data["timeline_item_id"]
        or item.GetMediaPoolItem().GetUniqueId() != data["media_pool_item_id"]
        or item.GetCurrentVersion() != data["expected_version"]
        or data["expected_version"].get("versionType") != 0
        or str(p.GetSetting("nodeStackLayers")) != "1"):
    raise ValueError("DRX target/local version/node layer changed")
graph = item.GetNodeGraph()
if graph is None or not graph.ApplyGradeFromDRX(data["path"], 0):
    raise ValueError("bound item DRX application failed")
import time
for attempt in range(30):
    current_graph = item.GetNodeGraph()
    current_count = current_graph.GetNumNodes() if current_graph is not None else None
    if current_count is not None and integer(current_count) == data["expected_nodes"]:
        break
    time.sleep(0.05)
else:
    raise ValueError("DRX node count did not roundtrip")
if item.GetCurrentVersion() != data["expected_version"]:
    raise ValueError("DRX application changed current version")
value = {"success": True, "timeline_item_id": item.GetUniqueId(), "path": data["path"],
    "source": "item", "version": item.GetCurrentVersion()}
''', True),
    ('timeline', 'select_owned_timeline'): NativeAction(frozenset({'index','timeline_id'}), '''
selected = p.GetTimelineByIndex(data["index"])
if not selected or selected.GetUniqueId() != data["timeline_id"]:
    raise ValueError("owned timeline index/identity changed")
target_timecode = data["timecode"] if "timecode" in data else selected.GetCurrentTimecode()
if not p.SetCurrentTimeline(selected):
    raise ValueError("owned timeline selection failed")
if target_timecode is not None and selected.GetCurrentTimecode() != target_timecode and not selected.SetCurrentTimecode(target_timecode):
    raise ValueError("owned timeline playhead restoration failed")
current = p.GetCurrentTimeline()
if (not current or current.GetUniqueId() != data["timeline_id"]
        or not isinstance(current.GetCurrentTimecode(), str) or not current.GetCurrentTimecode()
        or target_timecode is not None and current.GetCurrentTimecode() != target_timecode):
    raise ValueError("owned timeline selection/playhead did not roundtrip")
value = {"success": True, "timeline_id": current.GetUniqueId(), "timecode": current.GetCurrentTimecode()}
''', True, frozenset({'timecode'})),
    ('timeline', 'select_owned_color_source'): NativeAction(frozenset({'index','timeline_id'}), '''
target = p.GetTimelineByIndex(data["index"])
if not target or target.GetUniqueId() != data["timeline_id"]:
    raise ValueError("owned source timeline index/identity changed")
if not p.SetCurrentTimeline(target):
    raise ValueError("owned source timeline selection failed")
current = p.GetCurrentTimeline()
timecode = current.GetCurrentTimecode() if current else None
if not current or current.GetUniqueId() != data["timeline_id"] or not isinstance(timecode, str) or not timecode:
    raise ValueError("owned source timeline selection did not roundtrip")
value = {"success": True, "timeline_id": current.GetUniqueId(), "timecode": timecode}
''', True),
    ('project_manager', 'export_recovery_project'): NativeAction(frozenset({'name','path','expected_project_id'}), '''
if p.GetName() != data["name"] or p.GetUniqueId() != data["expected_project_id"]:
    raise ValueError("recovery project export requires exact current project")
if not manager.ExportProject(data["name"], data["path"], True):
    raise ValueError("full recovery project export failed")
value = {"success": True, "project_id": p.GetUniqueId(), "with_stills_and_luts": True}
''', True),
    ('resolve_control', 'get_page'): NativeAction(frozenset(), 'value = {"page": resolve.GetCurrentPage()}'),
    ('timeline', 'get_track_count'): NativeAction(frozenset({'track_type'}), 'value = {"count": integer(t.GetTrackCount(data["track_type"]))}'),
    ('render', 'delivery_jobs'): NativeAction(frozenset(), '''
jobs = p.GetRenderJobList()
if not isinstance(jobs, list) or len(jobs) > 1000:
    raise ValueError("delivery job inventory is unavailable or unbounded")
ids = [row.get("JobId") for row in jobs if isinstance(row, dict)]
if len(ids) != len(jobs) or any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
    raise ValueError("delivery job identities are missing or ambiguous")
value = {"job_ids": ids, "rendering": rendering()}
'''),
    ('render', 'delivery_create_job'): NativeAction(frozenset({'output_directory','fps','with_audio'}), '''
if rendering():
    raise ValueError("cannot create a delivery job while rendering")
jobs = p.GetRenderJobList()
if not isinstance(jobs, list) or len(jobs) > 1000:
    raise ValueError("delivery job inventory is unavailable or unbounded")
before_ids = [row.get("JobId") for row in jobs if isinstance(row, dict)]
if len(before_ids) != len(jobs) or any(not isinstance(i, str) or not i for i in before_ids) or len(before_ids) != len(set(before_ids)):
    raise ValueError("delivery job identities are missing or ambiguous")
original_view = preflight.get("view")
if (type(original_view) is not dict or set(original_view) != {"page", "timecode"}
        or type(original_view["page"]) is not str
        or original_view["page"] not in {"media", "cut", "edit", "fusion", "color", "fairlight", "deliver"}
        or type(original_view["timecode"]) is not str or not 0 < len(original_view["timecode"]) <= 64
        or resolve.GetCurrentPage() != original_view["page"]
        or t.GetCurrentTimecode() != original_view["timecode"]):
    raise ValueError("delivery create requires the exact preflight view")
formats = p.GetRenderFormats()
codecs = p.GetRenderCodecs("mp4")
if (not isinstance(formats, dict) or not isinstance(codecs, dict) or len(formats) > 1000 or len(codecs) > 1000):
    raise ValueError("delivery format and codec capabilities are unavailable")
format_names = [name for name, extension in formats.items() if extension == "mp4" and isinstance(name, str) and name]
codec_names = [name for name, codec in codecs.items() if codec == "H264" and isinstance(name, str) and name]
if (len(format_names) != 1 or len(codec_names) != 1
        or any(len(name) > 128 or "\\x00" in name for name in format_names + codec_names)):
    raise ValueError("delivery format or codec label is ambiguous")
if not p.SetCurrentRenderFormatAndCodec("mp4", "H264"):
    raise ValueError("delivery format or codec is unavailable")
selected = p.GetCurrentRenderFormatAndCodec()
if not isinstance(selected, dict) or selected.get("format") != "mp4" or selected.get("codec") != "H264":
    raise ValueError("delivery format and codec did not roundtrip")
if not p.SetCurrentRenderMode(1) or p.GetCurrentRenderMode() != 1:
    raise ValueError("single-clip delivery mode did not roundtrip")
settings = {"TargetDir": data["output_directory"], "CustomName": "Film", "SelectAllFrames": True,
    "ExportVideo": True, "ExportAudio": data["with_audio"], "FormatWidth": 1920, "FormatHeight": 1080,
    "FrameRate": data["fps"]}
if data["with_audio"]:
    settings.update({"AudioCodec": "aac", "AudioSampleRate": 48000})
if not p.SetRenderSettings(settings):
    raise ValueError("fixed delivery render settings were rejected")
job_id = p.AddRenderJob()
if not isinstance(job_id, str) or not job_id or job_id in before_ids:
    raise ValueError("new delivery job identity is missing or already existed")
after = p.GetRenderJobList()
if not isinstance(after, list) or len(after) != len(jobs) + 1:
    raise ValueError("new delivery job inventory did not roundtrip")
after_ids = [row.get("JobId") for row in after if isinstance(row, dict)]
if len(after_ids) != len(after) or len(after_ids) != len(set(after_ids)) or set(after_ids) != set(before_ids) | {job_id}:
    raise ValueError("delivery job inventory changed beyond the new job")
row = next(row for row in after if row["JobId"] == job_id)
# The host durably retains this ACK, then independently checks every field in
# DeliveryJobState.accept_created before it can issue StartRendering.
# Keep the raw row available if a native version returns an unexpected field.
if resolve.GetCurrentPage() != original_view["page"] and not resolve.OpenPage(original_view["page"]):
    raise ValueError("delivery create could not restore its original page")
if t.GetCurrentTimecode() != original_view["timecode"] and not t.SetCurrentTimecode(original_view["timecode"]):
    raise ValueError("delivery create could not restore its original timecode")
if (p.GetCurrentTimeline().GetUniqueId() != t.GetUniqueId()
        or resolve.GetCurrentPage() != original_view["page"]
        or t.GetCurrentTimecode() != original_view["timecode"]):
    raise ValueError("delivery create original view did not roundtrip")
fields = ("JobId", "TargetDir", "OutputFilename", "TimelineName", "RenderMode", "MarkIn", "MarkOut",
          "IsExportVideo", "IsExportAudio", "FormatWidth", "FormatHeight", "FrameRate", "VideoCodec", "VideoFormat")
value = {"success": True, "job_id": job_id, "before_job_ids": before_ids,
         "format_binding": {"format": "mp4", "codec": "H264", "format_label": format_names[0], "codec_label": codec_names[0]},
         "after_job_ids": after_ids, "job": {key: row.get(key) for key in fields}}
''', True),
    ('render', 'delivery_start_job'): NativeAction(frozenset({'job_id', 'bound_job', 'directory_identity'}), '''
if rendering():
    raise ValueError("cannot start a delivery job while another render is active")
jobs = p.GetRenderJobList()
if not isinstance(jobs, list) or len(jobs) > 1000 or sum(1 for row in jobs if isinstance(row, dict) and row.get("JobId") == data["job_id"]) != 1:
    raise ValueError("bound delivery job is missing or ambiguous")
row = next(row for row in jobs if isinstance(row, dict) and row.get("JobId") == data["job_id"])
if any(type(row.get(key)) is not type(value) or row.get(key) != value for key, value in data["bound_job"].items()):
    raise ValueError("bound delivery job changed since creation")
# Filesystem identity and no-existing-output guards run in the host immediately before dispatch.
if not p.StartRendering(data["job_id"]):
    raise ValueError("bound delivery job start was rejected")
value = {"success": True, "job_id": data["job_id"]}
''', True, frozenset({'adopted_ready_job'})),
    ('render', 'delivery_job_status'): NativeAction(frozenset({'job_id', 'bound_job'}), '''
jobs = p.GetRenderJobList()
if not isinstance(jobs, list) or len(jobs) > 1000:
    raise ValueError("delivery job inventory is unavailable or unbounded")
rows = [row for row in jobs if isinstance(row, dict) and row.get("JobId") == data["job_id"]]
if len(rows) != 1 or any(type(rows[0].get(key)) is not type(value) or rows[0].get(key) != value for key, value in data["bound_job"].items()):
    raise ValueError("bound delivery job changed or is missing")
status = p.GetRenderJobStatus(data["job_id"])
if not isinstance(status, dict) or not status:
    raise ValueError("bound delivery job status is unavailable")
state = status.get("JobStatus")
percent = status.get("CompletionPercentage")
if (not isinstance(state, str) or not state or len(state) > 128
        or percent is not None and (type(percent) not in (int, float) or not 0 <= percent <= 100)):
    raise ValueError("bound delivery job status is invalid")
value = {"job_id": data["job_id"], "status": {"JobStatus": state, "CompletionPercentage": percent},
         "rendering": rendering()}
'''),
    ('render', 'hdr_review_create_job'): NativeAction(frozenset({'output_directory','fps','start','end'}),
        "hdr_settings = " + repr(HDR_PROBE_SETTINGS) + '''
if (rendering() or not t.GetName().startswith("Montage HDR Technical ")
        or any(p.GetSetting(key) != value for key, value in hdr_settings.items())
        or t.GetSetting("useCustomSettings") != "0"
        or (t.GetStartFrame(), t.GetEndFrame()) != (data["start"], data["end"])
        or float(t.GetSetting("timelineFrameRate")) != data["fps"]):
    raise ValueError("PQ review requires the exact inherited HDR technical timeline")
before = p.GetRenderJobList()
if not isinstance(before, list) or len(before) > 999:
    raise ValueError("PQ review render queue unavailable")
before_ids = [row["JobId"] for row in before]
if len(before_ids) != len(set(before_ids)):
    raise ValueError("PQ review render queue contains ambiguous identities")
original = preflight["view"]
if not p.SetCurrentRenderFormatAndCodec("mov", "ProRes4444XQ"):
    raise ValueError("PQ review codec unavailable")
selected=p.GetCurrentRenderFormatAndCodec()
if selected.get("format")!="mov" or selected.get("codec")!="ProRes4444XQ":
    raise ValueError("PQ review codec failed readback")
if p.GetCurrentRenderMode() != 1 and not p.SetCurrentRenderMode(1):
    raise ValueError("PQ review single clip mode unavailable")
if p.GetCurrentRenderMode() != 1 or not p.SetRenderSettings({
        "TargetDir":data["output_directory"],"CustomName":"PQ-Technical-Review",
        "SelectAllFrames":False,"MarkIn":data["start"],"MarkOut":data["end"]-1,
        "ExportVideo":True,"ExportAudio":False,"FormatWidth":1920,"FormatHeight":1080,"FrameRate":data["fps"]}):
    raise ValueError("PQ review render settings were rejected")
job_id=p.AddRenderJob()
after=p.GetRenderJobList()
if (not isinstance(job_id,str) or not job_id or job_id in before_ids or not isinstance(after,list)
        or len(after)!=len(before)+1 or {row["JobId"] for row in after}!=set(before_ids)|{job_id}):
    raise ValueError("PQ review render queue did not return one new identity")
row=next(row for row in after if row["JobId"]==job_id)
fields=("JobId","TargetDir","OutputFilename","TimelineName","RenderMode","MarkIn","MarkOut",
        "IsExportVideo","IsExportAudio","FormatWidth","FormatHeight","FrameRate","VideoCodec","VideoFormat")
if resolve.GetCurrentPage()!=original["page"] and not resolve.OpenPage(original["page"]):
    raise ValueError("PQ review could not restore the original page")
if t.GetCurrentTimecode()!=original["timecode"] and not t.SetCurrentTimecode(original["timecode"]):
    raise ValueError("PQ review could not restore the original playhead")
format_names=[name for name, extension in p.GetRenderFormats().items() if extension=="mov"]
codec_names=[name for name, codec in p.GetRenderCodecs("mov").items() if codec=="ProRes4444XQ"]
if len(format_names)!=1 or len(codec_names)!=1:
    raise ValueError("PQ review format or codec label is ambiguous")
value={"job_id":job_id,"job":{key:row.get(key) for key in fields},
       "format_label":format_names[0],"codec_label":codec_names[0]}
''', True),
    ('render', 'hdr_review_start_job'): NativeAction(frozenset({'job_id','bound_job'}), '''
if rendering():
    raise ValueError("native renderer already active")
rows=[row for row in p.GetRenderJobList() if row.get("JobId")==data["job_id"]]
if len(rows)!=1 or any(type(rows[0].get(key)) is not type(expected_value)
                       or rows[0][key]!=expected_value for key, expected_value in data["bound_job"].items()):
    raise ValueError("bound PQ review job changed")
status=p.GetRenderJobStatus(data["job_id"])
if not isinstance(status,dict) or status.get("JobStatus")!="Ready":
    raise ValueError("bound PQ review render must not have been started")
ack=p.StartRendering(data["job_id"])
value={"job_id":data["job_id"],"start_acknowledged":ack is True}
''', True),
    ('timeline', 'music_track_state'): NativeAction(frozenset({'index'}), '''
count = integer(t.GetTrackCount("audio"))
if not 1 <= data["index"] <= count:
    raise ValueError("music audio track is outside the current timeline")
subtype = t.GetTrackSubType("audio", data["index"])
enabled = t.GetIsTrackEnabled("audio", data["index"])
locked = t.GetIsTrackLocked("audio", data["index"])
if not isinstance(subtype, str) or type(enabled) is not bool or type(locked) is not bool:
    raise ValueError("music audio track state is unavailable")
value = {"index": data["index"], "sub_type": subtype, "enabled": enabled, "locked": locked}
'''),
    ('timeline', 'music_add_stereo_track'): NativeAction(frozenset({'expected_count'}), '''
count = integer(t.GetTrackCount("audio"))
if count != data["expected_count"] or any(t.GetItemListInTrack("audio", index) for index in range(1, count + 1)):
    raise ValueError("music audio tracks changed or contain existing items")
if not t.AddTrack("audio", "stereo"):
    raise ValueError("stereo music track creation failed")
index = count + 1
if (integer(t.GetTrackCount("audio")) != index or (t.GetItemListInTrack("audio", index) or [])
        or (t.GetTrackSubType("audio", index) or "").casefold() != "stereo"
        or t.GetIsTrackEnabled("audio", index) is not True or t.GetIsTrackLocked("audio", index) is not False):
    raise ValueError("new music track did not roundtrip as empty enabled unlocked stereo")
value = {"success": True, "track_index": index, "sub_type": "stereo"}
''', True),
    ('timeline', 'music_append_soundtrack'): NativeAction(frozenset({'clip_id','path','track_index','end_frame','expected_fps'}), '''
import math
index = data["track_index"]
if (integer(t.GetTrackCount("audio")) != index or any(t.GetItemListInTrack("audio", i) for i in range(1, index + 1))
        or (t.GetTrackSubType("audio", index) or "").casefold() != "stereo"
        or t.GetIsTrackEnabled("audio", index) is not True or t.GetIsTrackLocked("audio", index) is not False):
    raise ValueError("music track is not the exact empty enabled unlocked stereo target")
clip = media(data["clip_id"])
properties = clip.GetClipProperty() or {}
fps = float(properties.get("FPS") or 0)
if (properties.get("File Path") != data["path"] or not math.isfinite(fps)
        or abs(fps - data["expected_fps"]) > 0.001
        or integer(t.GetEndFrame()) - integer(t.GetStartFrame()) != data["end_frame"]):
    raise ValueError("music source identity, frame rate or timeline duration changed")
original_view = preflight.get("view")
if (type(original_view) is not dict or set(original_view) != {"page", "timecode"}
        or type(original_view["page"]) is not str
        or original_view["page"] not in {"media", "cut", "edit", "fusion", "color", "fairlight", "deliver"}
        or type(original_view["timecode"]) is not str or not 0 < len(original_view["timecode"]) <= 64
        or resolve.GetCurrentPage() != original_view["page"]
        or t.GetCurrentTimecode() != original_view["timecode"]):
    raise ValueError("music append requires the exact preflight view")
items = p.GetMediaPool().AppendToTimeline([{"mediaPoolItem": clip, "startFrame": 0,
    "endFrame": data["end_frame"], "recordFrame": integer(t.GetStartFrame()),
    "trackIndex": index, "mediaType": 2}])
if not items or len(items) != 1:
    raise ValueError("music append did not return exactly one item")
rows = t.GetItemListInTrack("audio", index) or []
item = items[0]
if (len(rows) != 1 or rows[0].GetUniqueId() != item.GetUniqueId()
        or not item.GetMediaPoolItem() or item.GetMediaPoolItem().GetUniqueId() != data["clip_id"]
        or integer(item.GetStart()) != integer(t.GetStartFrame())
        or integer(item.GetEnd()) != integer(t.GetEndFrame())):
    raise ValueError("music append identity or timeline range did not roundtrip")
# AppendToTimeline may move Resolve to Edit and park at the appended item's end.
# Restore only the bound preflight view; the caller still compares the full snapshot.
if resolve.GetCurrentPage() != original_view["page"] and not resolve.OpenPage(original_view["page"]):
    raise ValueError("music append could not restore its original page")
if t.GetCurrentTimecode() != original_view["timecode"] and not t.SetCurrentTimecode(original_view["timecode"]):
    raise ValueError("music append could not restore its original timecode")
if (p.GetCurrentTimeline().GetUniqueId() != t.GetUniqueId()
        or resolve.GetCurrentPage() != original_view["page"]
        or t.GetCurrentTimecode() != original_view["timecode"]):
    raise ValueError("music append original view did not roundtrip")
value = {"success": True, "track_index": index, "timeline_item_id": item.GetUniqueId(),
         "media_pool_item_id": data["clip_id"]}
''', True),
    ('timeline_markers', 'get_current_video_item'): NativeAction(frozenset(), '''
item = t.GetCurrentVideoItem()
value = {"id": item.GetUniqueId() if item else None}
'''),
    ('timeline_markers', 'seek_bound_frame'): NativeAction(frozenset({'track_type','track_index','item_index',
        'timeline_item_id','media_pool_item_id','record_frame','timecode'}), '''
item = locator()
if (data["track_type"] != "video" or item.GetUniqueId() != data["timeline_item_id"]
        or item.GetMediaPoolItem().GetUniqueId() != data["media_pool_item_id"]
        or not integer(item.GetStart()) <= data["record_frame"] < integer(item.GetEnd())):
    raise ValueError("grade seek target changed")
if not t.SetCurrentTimecode(data["timecode"]) or t.GetCurrentTimecode() != data["timecode"]:
    raise ValueError("grade seek timecode did not roundtrip")
current = t.GetCurrentVideoItem()
if context() != expected or not current or current.GetUniqueId() != data["timeline_item_id"]:
    raise ValueError("grade seek resolved to another native item")
value = {"success": True, "timecode": data["timecode"], "timeline_item_id": current.GetUniqueId()}
''', True),
    ('gallery', 'snapshot'): NativeAction(frozenset(), 'value = gallery_snapshot()'),
    ('gallery_stills', 'export_grade'): NativeAction(frozenset({'track_type','track_index','item_index',
        'timeline_item_id','media_pool_item_id','record_frame','timecode','folder_path','prefix','album_name'}), '''
item = locator()
if (data["track_type"] != "video" or item.GetUniqueId() != data["timeline_item_id"]
        or item.GetMediaPoolItem().GetUniqueId() != data["media_pool_item_id"]
        or not integer(item.GetStart()) <= data["record_frame"] < integer(item.GetEnd())
        or resolve.GetCurrentPage() != "color"):
    raise ValueError("grade export target or Color page changed")
gallery = p.GetGallery()
album = gallery.GetCurrentStillAlbum() if gallery else None
if album is None or gallery.GetAlbumName(album) != data["album_name"]:
    raise ValueError("grade export current album changed")
original_timecode = preflight["view"]["timecode"]
still = None
exported = False
deleted = False
try:
    if not t.SetCurrentTimecode(data["timecode"]) or t.GetCurrentTimecode() != data["timecode"]:
        raise ValueError("grade export seek did not roundtrip")
    if context() != expected or not t.GetCurrentVideoItem() or t.GetCurrentVideoItem().GetUniqueId() != data["timeline_item_id"]:
        raise ValueError("grade export seek resolved to another item")
    still = t.GrabStill()
    if still is None:
        raise ValueError("grade export did not grab a still")
    exported = bool(album.ExportStills([still], data["folder_path"], data["prefix"], "png"))
    if t.GetCurrentTimecode() != data["timecode"]:
        raise ValueError("playhead changed during grade export")
finally:
    try:
        if still is not None:
            deleted = bool(album.DeleteStills([still]))
    finally:
        if context() != expected:
            raise ValueError("native context changed; cannot restore grade export view")
        if not t.SetCurrentTimecode(original_timecode) or t.GetCurrentTimecode() != original_timecode:
            raise ValueError("grade export could not restore the original playhead")
value = {"success": True, "export_succeeded": exported, "temporary_still_deleted": deleted,
    "timeline_item_id": item.GetUniqueId(), "timecode": data["timecode"],
    "folder_path": data["folder_path"], "prefix": data["prefix"], "album_name": data["album_name"]}
''', True),
    ('production', 'snapshot'): NativeAction(frozenset({'full'}), 'value = snapshot(data["full"], data.get("inspection", False), data.get("view", False), data.get("source_color", False), data.get("grades", False), data.get("gallery", False))',
        optional=frozenset({'inspection','view','source_color','grades','gallery'})),
    ('timeline_item_color', 'grade_boundary_report'): NativeAction(frozenset({'track_type','track_index','item_index','max_nodes'}), 'value = grade_boundary(locator())'),
    ('resolve_control', 'open_page'): NativeAction(frozenset({'page'}), '''
if not resolve.OpenPage(data["page"]) or resolve.GetCurrentPage() != data["page"]:
    raise ValueError("native page selection did not roundtrip")
if "timecode" in data:
    if context() != expected or not t.SetCurrentTimecode(data["timecode"]) or t.GetCurrentTimecode() != data["timecode"]:
        raise ValueError("native page/playhead restoration did not roundtrip")
value = {"success": True, "page": data["page"]}
''', True, frozenset({'timecode'})),
    ('timeline', 'capture_frame'): NativeAction(frozenset({'track_type','track_index','item_index',
        'timeline_item_id','media_pool_item_id','record_frame','timecode','path','settle_path'}), '''
item = locator()
if (data["track_type"] != "video" or item.GetUniqueId() != data["timeline_item_id"]
        or item.GetMediaPoolItem().GetUniqueId() != data["media_pool_item_id"]
        or not integer(item.GetStart()) <= data["record_frame"] < integer(item.GetEnd())
        or resolve.GetCurrentPage() != "color"):
    raise ValueError("frame export target or Color page changed")
original_timecode = preflight["view"]["timecode"]
def seek_frame():
    if context() != expected:
        raise ValueError("native context changed during frame export")
    if not t.SetCurrentTimecode(data["timecode"]) or t.GetCurrentTimecode() != data["timecode"]:
        raise ValueError("frame export seek did not roundtrip")
    current = t.GetCurrentVideoItem()
    if not current or current.GetUniqueId() != data["timeline_item_id"]:
        raise ValueError("frame export seek resolved to another item")
try:
    seek_frame()
    if not p.ExportCurrentFrameAsStill(data["settle_path"]):
        raise ValueError("viewer settle export failed")
    seek_frame()
    if not p.ExportCurrentFrameAsStill(data["path"]):
        raise ValueError("native frame export failed")
    if t.GetCurrentTimecode() != data["timecode"]:
        raise ValueError("playhead changed during frame export")
finally:
    if context() != expected:
        raise ValueError("native context changed; cannot restore the original playhead")
    if not t.SetCurrentTimecode(original_timecode) or t.GetCurrentTimecode() != original_timecode:
        raise ValueError("original playhead restoration failed")
value = {"success": True, "timeline_item_id": item.GetUniqueId(), "timecode": data["timecode"],
    "path": data["path"], "settle_path": data["settle_path"]}
''', True),
    ('project_manager', 'probe_project_lifecycle'): NativeAction(frozenset(), '''
projects = manager.GetProjectListInCurrentFolder() or []
if len(projects) > 1000:
    raise ValueError("project list bound exceeded")
value = {"projects": projects, "current_project": {"name": p.GetName(), "id": p.GetUniqueId()} if p else None}
'''),
    ('project_manager', 'get_current'): NativeAction(frozenset(), '''
if not p:
    raise ValueError("no current project")
value = {"name": p.GetName(), "id": p.GetUniqueId()}
'''),
    ('project_manager', 'project_settings_snapshot'): NativeAction(frozenset(), 'value = {"settings": p.GetSetting(), "project": {"name": p.GetName(), "id": p.GetUniqueId()}}'),
    ('project_manager', 'safe_project_create'): NativeAction(frozenset({'name'}), '''
projects = manager.GetProjectListInCurrentFolder() or []
if data["name"] in projects:
    raise ValueError("target project already exists")
if p and p.GetName() not in projects:
    raise ValueError("save or close the current unsaved project before new production")
created = manager.CreateProject(data["name"])
if not created:
    raise ValueError("project creation failed")
value = {"success": True, "name": created.GetName(), "project": {"name": created.GetName(), "id": created.GetUniqueId()}}
''', True),
    ('project_manager', 'safe_set_project_settings'): NativeAction(frozenset({'settings', 'restore'}), '''
if data.get("expected_project_id", p.GetUniqueId()) != p.GetUniqueId():
    raise ValueError("project settings identity differs")
if data.get("require_empty_project"):
    folder = p.GetMediaPool().GetRootFolder()
    if p.GetTimelineCount() or folder.GetClipList() or folder.GetSubFolderList():
        raise ValueError("project is not empty")
original = {key: p.GetSetting(key) for key in data["settings"]}
if any(value is None for value in original.values()):
    raise ValueError("requested project setting is unsupported")
rows = {}
for key, requested in data["settings"].items():
    written = p.SetSetting(key, requested)
    actual = p.GetSetting(key)
    matches = (float(actual) == float(requested)) if key == "timelineFrameRate" and actual is not None else str(actual) == requested
    if not written or not matches:
        raise ValueError("project setting did not roundtrip")
    rows[key] = {"requested": requested, "original": original[key], "write": True, "readback": actual}
value = {"success": True, "results": rows}
''', True, frozenset({'expected_project_id', 'require_empty_project'})),
    ('project_manager', 'save'): NativeAction(frozenset(), '''
if not manager.SaveProject():
    raise ValueError("project save failed")
value = {"success": True}
''', True),
    ('project_manager', 'load_existing_bound'): NativeAction(frozenset({'name', 'expected_project_id', 'database_name', 'folder_name'}), '''
database = manager.GetCurrentDatabase()
if (not isinstance(database, dict) or database.get("DbType") != "Disk"
        or database.get("DbName") != data["database_name"]
        or manager.GetCurrentFolder() != data["folder_name"]):
    raise ValueError("local library or current folder changed before project load")
projects = manager.GetProjectListInCurrentFolder() or []
if len(projects) > 1000 or projects.count(data["name"]) != 1:
    raise ValueError("target project name is not unique in the current local folder")
if p and (rendering() or p.GetUniqueId() == data["expected_project_id"]
          or p.GetName() == data["name"]):
    raise ValueError("current project is rendering or conflicts with target identity")
loaded = manager.LoadProject(data["name"])
current = manager.GetCurrentProject()
database_after = manager.GetCurrentDatabase()
if (not loaded or not current or loaded.GetUniqueId() != data["expected_project_id"]
        or current.GetUniqueId() != data["expected_project_id"]
        or loaded.GetName() != data["name"] or current.GetName() != data["name"]
        or not isinstance(database_after, dict) or database_after.get("DbType") != "Disk"
        or database_after.get("DbName") != data["database_name"]
        or manager.GetCurrentFolder() != data["folder_name"]):
    raise ValueError("loaded project does not match the exact target identity")
value = {"success": True, "project": {"id": current.GetUniqueId(), "name": current.GetName()}}
''', True),
    ('project_manager', 'export_project'): NativeAction(frozenset({'name', 'path', 'with_stills_and_luts'}), '''
if p.GetName() != data["name"]:
    raise ValueError("export requires exact current project")
if not manager.ExportProject(data["name"], data["path"], False):
    raise ValueError("project export failed")
value = {"success": True}
''', True),
    ('media_pool', 'phase18a_inventory_snapshot'): NativeAction(frozenset(), 'value = inventory()'),
    ('media_pool', 'orientation_snapshot'): NativeAction(frozenset(), '''
rows = []
for row in inventory()["clips"]:
    clip = media(row["id"])
    properties = clip.GetClipProperty() or {}
    metadata = clip.GetMetadata() or {}
    def orientation_fields(values):
        return {key: value for key,value in values.items()
            if any(word in "".join(c for c in key.lower() if c.isalnum()) for word in ("rotation", "orientation", "mirror", "flip"))
            or key in ("Resolution", "PAR", "Pixel Aspect Ratio")}
    rows.append({"id": row["id"], "file_path": row["file_path"],
        "properties": orientation_fields(properties), "metadata": orientation_fields(metadata)})
value = {"clips": rows}
'''),
    ('media_pool', 'safe_import_media'): NativeAction(frozenset({'paths'}), '''
clips = p.GetMediaPool().ImportMedia(data["paths"])
if not clips or len(clips) != len(data["paths"]):
    raise ValueError("media import count differs")
value = {"success": True, "count": len(clips), "clips": [{"id": clip.GetUniqueId(),
    "name": clip.GetName(), "file_path": clip.GetClipProperty("File Path")} for clip in clips]}
''', True),
    ('media_pool', 'create_timeline_from_clips'): NativeAction(frozenset({'name', 'if_exists', 'clip_infos'}), '''
if any(row["name"] == data["name"] for row in timelines()):
    raise ValueError("target timeline already exists")
timeline = p.GetMediaPool().CreateEmptyTimeline(data["name"])
if not timeline or not p.SetCurrentTimeline(timeline):
    raise ValueError("timeline creation/selection failed")
items = p.GetMediaPool().AppendToTimeline(positioned(data["clip_infos"], timeline))
if not items or len(items) != len(data["clip_infos"]):
    raise ValueError("initial timeline append count differs")
value = {"success": True, "name": timeline.GetName(), "id": timeline.GetUniqueId(), "created_new": True}
''', True),
    ('media_pool', 'append_to_timeline'): NativeAction(frozenset({'clip_infos'}), '''
items = p.GetMediaPool().AppendToTimeline(positioned(data["clip_infos"], t))
if not items or len(items) != len(data["clip_infos"]):
    raise ValueError("positioned append count differs")
value = {"success": True, "count": len(items), "items": [{"timeline_item_id": item.GetUniqueId(),
    "name": item.GetName()} for item in items]}
''', True),
    ('timeline', 'list'): NativeAction(frozenset(), 'value = {"timelines": timelines()}'),
    ('timeline', 'get_current'): NativeAction(frozenset(), '''
value = {"name": t.GetName(), "id": t.GetUniqueId(), "start_frame": t.GetStartFrame(),
    "end_frame": t.GetEndFrame(), "start_timecode": t.GetStartTimecode()}
'''),
    ('timeline', 'set_current'): NativeAction(frozenset({'index'}), '''
selected = p.GetTimelineByIndex(data["index"])
if not selected or not p.SetCurrentTimeline(selected):
    raise ValueError("exact timeline selection failed")
value = {"success": True}
''', True),
    ('timeline', 'duplicate'): NativeAction(frozenset({'name'}), '''
if any(row["name"] == data["name"] for row in timelines()):
    raise ValueError("duplicate name already exists")
source_before = structure(t)
copy = t.DuplicateTimeline(data["name"])
if not copy or copy.GetUniqueId() == t.GetUniqueId():
    raise ValueError("distinct duplicate identity missing")
value = {"success": True, "name": copy.GetName(), "id": copy.GetUniqueId(),
    "original_id": t.GetUniqueId(), "source_before": source_before, "source_after": structure(t)}
''', True),
    ('timeline', 'get_setting'): NativeAction(frozenset({'name'}), 'value = {"settings": t.GetSetting(data["name"])}'),
    ('timeline_item', 'get_media_pool_item'): NativeAction(frozenset({'track_type','track_index','item_index'}), '''
clip = locator().GetMediaPoolItem()
if not clip:
    raise ValueError("timeline item has no source media identity")
value = {"id": clip.GetUniqueId(), "name": clip.GetName()}
'''),
    ('timeline_item', 'dci_basis_observation'): NativeAction(frozenset({'track_type','track_index','item_index',
        'timeline_item_id','media_pool_item_id','path'}), '''
if data["track_type"] != "video":
    raise ValueError("DCI basis requires an explicit video item")
item = locator()
clip = item.GetMediaPoolItem()
if not clip or item.GetUniqueId() != data["timeline_item_id"] or clip.GetUniqueId() != data["media_pool_item_id"]:
    raise ValueError("DCI basis item or media identity changed")
properties = clip.GetClipProperty() or {}
if not isinstance(properties, dict) or properties.get("File Path") != data["path"]:
    raise ValueError("DCI basis source path changed")
geometry_keys = ("Pan", "Tilt", "ZoomX", "ZoomY", "ZoomGang", "RotationAngle", "AnchorPointX", "AnchorPointY",
                 "Pitch", "Yaw", "FlipX", "FlipY", "CropLeft", "CropRight", "CropTop", "CropBottom", "CropSoftness", "CropRetain")
setting_keys = ("timelineResolutionWidth", "timelineResolutionHeight", "colorScienceMode", "colorSpaceTimeline",
                "colorSpaceOutput", "separateColorSpaceAndGamma", "isAutoColorManage", "hdrMasteringOn",
                "hdrDolbyControlsOn", "hdr10PlusControlsOn")
value = {"timeline_item_id": item.GetUniqueId(), "media_pool_item_id": clip.GetUniqueId(),
         "properties": {key: properties.get(key) for key in ("File Path", "Resolution", "PAR", "Pixel Aspect Ratio")},
         "timeline_settings": {"useCustomSettings": t.GetSetting("useCustomSettings")},
         "project_settings": {key: p.GetSetting(key) for key in setting_keys},
         "geometry": {key: item.GetProperty(key) for key in geometry_keys}}
'''),
    ('media_pool_item', 'get_clip_property'): NativeAction(frozenset({'clip_id'}), '''
native = media(data["clip_id"]).GetClipProperty() or {}
value = {"properties": {key: native[key] for key in ("File Path", "Input Color Space", "Input Gamma") if key in native}}
'''),
    ('media_pool_item', 'music_get_clip_property'): NativeAction(frozenset({'clip_id'}), '''
native = media(data["clip_id"]).GetClipProperty() or {}
value = {"properties": {key: native[key] for key in ("File Path", "FPS") if key in native}}
'''),
    ('timeline_item', 'music_get_source_times'): NativeAction(frozenset({'track_index','clip_id','timeline_item_id'}), '''
import math
rows = t.GetItemListInTrack("audio", data["track_index"]) or []
if len(rows) != 1 or rows[0].GetUniqueId() != data["timeline_item_id"]:
    raise ValueError("music item identity changed before source-time read")
item = rows[0]
source = item.GetMediaPoolItem()
if not source or source.GetUniqueId() != data["clip_id"]:
    raise ValueError("music media identity changed before source-time read")
start = item.GetSourceStartTime()
end = item.GetSourceEndTime()
if type(start) not in (int, float) or type(end) not in (int, float) or not math.isfinite(start) or not math.isfinite(end):
    raise ValueError("music source times are not finite")
value = {"timeline_item_id": data["timeline_item_id"], "media_pool_item_id": data["clip_id"],
         "source_start_seconds": start, "source_end_seconds": end}
'''),
    ('timeline', 'get_items'): NativeAction(frozenset({'track_type', 'index'}), '''
items = t.GetItemListInTrack(data["track_type"], data["index"]) or []
if len(items) > 256:
    raise ValueError("item count exceeds bound")
value = {"items": [{"name": item.GetName(), "id": item.GetUniqueId(), "start": item.GetStart(),
    "end": item.GetEnd(), "duration": item.GetDuration()} for item in items]}
'''),
    ('timeline', 'probe_timeline_structure'): NativeAction(frozenset(), 'value = structure(t)'),
    ('timeline', 'export'): NativeAction(frozenset({'path', 'format'}), '''
if not t.Export(data["path"], resolve.EXPORT_FCPXML_1_10, resolve.EXPORT_NONE):
    raise ValueError("native FCPXML export failed")
value = {"success": True, "export_type": "EXPORT_FCPXML_1_10", "export_subtype": "EXPORT_NONE"}
''', True),
    ('timeline_item', 'get_unique_id'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), 'value = {"id": locator().GetUniqueId()}'),
    ('timeline_item', 'get_transform'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), '''
item = locator()
value = {key: item.GetProperty(key) for key in ["Pan", "Tilt", "ZoomX", "ZoomY", "ZoomGang",
    "RotationAngle", "AnchorPointX", "AnchorPointY", "Pitch", "Yaw", "FlipX", "FlipY"]}
'''),
    ('timeline_item', 'get_crop'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), '''
item = locator()
value = {key: item.GetProperty(key) for key in ["CropLeft", "CropRight", "CropTop", "CropBottom", "CropSoftness", "CropRetain"]}
'''),
    ('timeline_item', 'get_source_start_frame'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), 'value = {"frame": locator().GetSourceStartFrame()}'),
    ('timeline_item', 'get_source_end_frame'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), 'value = {"frame": locator().GetSourceEndFrame()}'),
    ('timeline_item', 'get_right_offset'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), 'value = {"offset": locator().GetRightOffset()}'),
    ('timeline_item', 'get_source_start_time'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), 'value = {"time": locator().GetSourceStartTime()}'),
    ('timeline_item', 'get_source_end_time'): NativeAction(frozenset({'track_type', 'track_index', 'item_index'}), 'value = {"time": locator().GetSourceEndTime()}'),
}


# Only these three closed templates may carry the retained Ready-job guard.
ACTION['render','hdr_review_job_status'] = ACTION['render','delivery_job_status']
for _delivery_action in ('delivery_create_job','delivery_start_job','delivery_job_status'):
    _base=ACTION['render',_delivery_action]
    ACTION['render',_delivery_action]=NativeAction(_base.required,_base.body,_base.writes,
        _base.optional|frozenset({'retained_jobs', 'restore_timecode'} if _delivery_action == 'delivery_create_job'
                                 else {'retained_jobs'}))
del _delivery_action,_base

RETAINED_READY_HELPER = '''
def retained_ready_guard(new_id=None):
    keep = data["retained_jobs"][0]
    keep_id = keep["row"]["JobId"]
    if new_id is not None and (not isinstance(new_id, str) or not new_id or new_id == keep_id):
        raise ValueError("new delivery cannot reuse its retained old job")
    rows = p.GetRenderJobList()
    ids = [r.get("JobId") for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    wanted = {keep_id} if new_id is None else {keep_id, new_id}
    if (not isinstance(rows, list) or len(rows) != len(wanted) or len(ids) != len(rows)
            or len(set(ids)) != len(ids) or set(ids) != wanted):
        raise ValueError("delivery queue differs from its exact retained and new jobs")
    row = next(r for r in rows if r["JobId"] == keep_id)
    if json.dumps(row,sort_keys=True,allow_nan=False) != json.dumps(keep["row"],sort_keys=True,allow_nan=False):
        raise ValueError("retained old delivery queue row changed")
    status = p.GetRenderJobStatus(keep_id)
    if not isinstance(status, dict):
        raise ValueError("retained old delivery status is unavailable")
    fixed = {"JobStatus":status.get("JobStatus"),"CompletionPercentage":status.get("CompletionPercentage")}
    if json.dumps(fixed,sort_keys=True,allow_nan=False) != json.dumps(keep["status"],sort_keys=True,allow_nan=False):
        raise ValueError("retained old delivery is no longer Ready at zero percent")
'''


def validate_retained_jobs(jobs,expected):
    if (type(jobs) is not list or len(jobs)!=1 or type(jobs[0]) is not dict
            or set(jobs[0])!={'row','status'} or type(jobs[0]['row']) is not dict
            or not DELIVERY_JOB_FIELDS<=set(jobs[0]['row']) or len(jobs[0]['row'])>64
            or any(type(k) is not str or not k or len(k)>128 for k in jobs[0]['row'])
            or json.dumps(jobs[0]['status'],sort_keys=True,allow_nan=False) !=
               json.dumps({'JobStatus':'Ready','CompletionPercentage':0},sort_keys=True)):
        raise ProductionActionError('invalid exact retained Ready delivery job')
    row=jobs[0]['row']
    if len(json.dumps(jobs,sort_keys=True,allow_nan=False).encode())>65536:
        raise ProductionActionError('retained delivery row exceeds bound')
    # Reuse the complete fixed job type/path/rate validator, with no retained
    # parameter, so this host-only validation cannot recurse or call Resolve.
    compile_production_action('render','delivery_job_status',
        {'job_id':row.get('JobId'),'bound_job':{k:row[k] for k in DELIVERY_JOB_FIELDS}},expected)
    if (row['IsExportVideo'] is not True or row['IsExportAudio'] is not True
            or row['FormatWidth']!=1920 or row['FormatHeight']!=1080 or row['RenderMode']!='Single clip'
            or row['MarkOut']<row['MarkIn']):
        raise ProductionActionError('retained job differs from the fixed delivery format')


SETTINGS = {'colorScienceMode', 'colorSpaceTimeline', 'colorSpaceOutput', 'separateColorSpaceAndGamma',
            'isAutoColorManage', 'hdrMasteringOn', 'hdrDolbyControlsOn', 'hdr10PlusControlsOn',
            'timelineFrameRate', 'timelineResolutionWidth', 'timelineResolutionHeight'}

DELIVERY_JOB_FIELDS = frozenset({'JobId', 'TargetDir', 'OutputFilename', 'TimelineName', 'RenderMode',
    'MarkIn', 'MarkOut', 'IsExportVideo', 'IsExportAudio', 'FormatWidth', 'FormatHeight', 'FrameRate',
    'VideoCodec', 'VideoFormat'})


def _integer(value, minimum=0, maximum=10**9):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProductionActionError('invalid integer action field')


def delivery_restore_timecode(snapshot):
    """Resolve clamps an exclusive timeline endpoint to its last picture."""
    from scripts.resolve_capture_backend import frame_timecode
    try:
        structure = snapshot['structure']
        end = structure['end_frame']
        fps = snapshot['inspection']['timeline_frame_rate']
        drop = ';' in structure['start_timecode']
        if end > structure['start_frame'] and snapshot['view']['timecode'] == frame_timecode(end, fps, drop=drop):
            return frame_timecode(end - 1, fps, drop=drop)
    except (KeyError, TypeError, ValueError):
        pass
    return None


def compile_production_action(tool, action, params, expected, *, preflight=None):
    if not isinstance(tool, str) or not isinstance(action, str) or (tool, action) not in ACTION:
        raise ProductionActionError('unsupported official production action; no fallback')
    spec = ACTION[tool, action]
    if not isinstance(params, dict) or not spec.required <= set(params) <= spec.required | spec.optional:
        raise ProductionActionError('unexpected production action fields')
    if (not isinstance(expected, dict) or set(expected) != {'project_id', 'timeline_id'}
            or any(value is not None and (not isinstance(value, str) or not value) for value in expected.values())):
        raise ProductionActionError('invalid native context binding')
    if spec.writes and not isinstance(preflight, dict):
        raise ProductionActionError('write requires an actual preflight snapshot')
    if (tool, action) == ('production', 'snapshot') and type(params.get('full')) is not bool:
        raise ProductionActionError('snapshot detail choice must be boolean')
    for option in ('inspection','view','source_color','grades','gallery'):
        if option in params and (type(params[option]) is not bool or params[option] and not params['full']):
            raise ProductionActionError('detailed snapshot requires an explicit full boolean choice')
    if params.get('source_color') and not params.get('inspection'):
        raise ProductionActionError('source color snapshot requires full inspection')
    if params.get('grades') and not params.get('inspection'):
        raise ProductionActionError('grade snapshot requires full inspection')
    if 'max_nodes' in params and (type(params['max_nodes']) is not int or params['max_nodes']!=64):
        raise ProductionActionError('grade metadata requires the complete 64-node bound')
    if 'expected_nodes' in params:
        _integer(params['expected_nodes'],1,64)
    if 'expected_count' in params:
        _integer(params['expected_count'],0,255)
    if (tool, action) == ('timeline', 'music_append_soundtrack'):
        import math
        _integer(params['end_frame'], 1)
        if (type(params['expected_fps']) not in (int, float) or not math.isfinite(params['expected_fps'])
                or not 1 <= params['expected_fps'] <= 240):
            raise ProductionActionError('music source frame rate must be finite and bounded')
    if (tool, action) == ('timeline_item', 'dci_basis_observation'):
        from pathlib import Path
        source = params['path']
        if (params['track_type'] != 'video' or not isinstance(source, str) or not source
                or not Path(source).is_absolute() or '..' in Path(source).parts):
            raise ProductionActionError('DCI observation requires an explicit canonical video source path')
    if 'expected_version' in params:
        version=params['expected_version']
        if (not isinstance(version,dict) or set(version)!={'versionName','versionType'}
                or not isinstance(version['versionName'],str) or not version['versionName']
                or len(version['versionName'])>4096 or '\x00' in version['versionName']
                or type(version['versionType']) is not int or version['versionType'] not in (0,1)):
            raise ProductionActionError('invalid bound native grade version')
    for key, value in params.items():
        if key in {'name', 'path', 'folder_path', 'prefix', 'album_name', 'settle_path', 'clip_id', 'timeline_id', 'timeline_item_id', 'media_pool_item_id', 'expected_project_id', 'job_id', 'database_name', 'folder_name'}:
            root_folder = (tool, action) == ('project_manager', 'load_existing_bound') and key == 'folder_name' and value == ''
            if not isinstance(value, str) or (not value and not root_folder) or len(value) > 4096 or '\x00' in value:
                raise ProductionActionError('invalid production text field')
        elif key in {'index', 'track_index'}:
            _integer(value, 1, 1000)
        elif key == 'item_index':
            _integer(value, 0, 255)
        elif key == 'record_frame':
            _integer(value)
        elif key == 'track_type' and value not in {'video', 'audio', 'subtitle'}:
            raise ProductionActionError('unknown track type')
        elif key == 'page' and value not in {'media','cut','edit','fusion','color','fairlight','deliver'}:
            raise ProductionActionError('unsupported native page')
        elif key == 'timecode':
            import re
            if not isinstance(value,str) or not re.fullmatch(r'\d{2}:\d{2}:\d{2}[:;]\d{2,3}',value):
                raise ProductionActionError('invalid explicit capture timecode')
    if 'restore' in params and params['restore'] is not False:
        raise ProductionActionError('only persistent guarded settings are supported')
    if (tool, action) == ('render', 'delivery_create_job'):
        import math
        from pathlib import Path
        output = params['output_directory']; fps = params['fps']
        if (not isinstance(output, str) or not output or '\x00' in output or len(output) > 4096
                or not Path(output).is_absolute() or '..' in Path(output).parts
                or type(params['with_audio']) is not bool or type(fps) not in (int, float)
                or not math.isfinite(fps) or not 1 <= fps <= 240):
            raise ProductionActionError('invalid fixed delivery output or frame rate')
        if 'restore_timecode' in params:
            last_picture = delivery_restore_timecode(preflight)
            if last_picture is None or params['restore_timecode'] != last_picture:
                raise ProductionActionError('delivery restore requires the exact last picture at an exclusive endpoint')
            head, marker, tail = spec.body.partition('if t.GetCurrentTimecode() != original_view["timecode"] and not t.SetCurrentTimecode')
            if not marker:
                raise ProductionActionError('delivery restore template is missing its bound playhead')
            body = head + (marker + tail).replace('original_view["timecode"]', 'data["restore_timecode"]')
            spec = NativeAction(spec.required, body, spec.writes, spec.optional)
    if (tool, action) == ('render', 'hdr_review_create_job'):
        import math
        from pathlib import Path
        output = params['output_directory']
        if (not isinstance(output,str) or not Path(output).is_absolute() or '..' in Path(output).parts
                or type(params['fps']) not in (float,int) or not math.isfinite(params['fps'])
                or not 1 <= params['fps'] <= 120 or type(params['start']) is not int or type(params['end']) is not int
                or not 0 < params['end']-params['start'] <= 3600 or not expected['timeline_id']):
            raise ProductionActionError('invalid bounded PQ review range')
    if tool == 'render' and action in {'delivery_start_job','delivery_job_status','hdr_review_start_job','hdr_review_job_status'}:
        import math
        from pathlib import Path
        row = params['bound_job']
        if (not isinstance(row, dict) or set(row) != DELIVERY_JOB_FIELDS or row.get('JobId') != params['job_id']
                or any(not isinstance(row.get(key), str) or not row[key] or len(row[key]) > 4096 or '\x00' in row[key]
                       for key in ('JobId', 'TargetDir', 'OutputFilename', 'TimelineName', 'RenderMode', 'VideoCodec', 'VideoFormat'))
                or row['OutputFilename'] != ('PQ-Technical-Review.mov' if action.startswith('hdr_review_') else 'Film.mp4')
                or any(type(row.get(key)) is not int for key in ('MarkIn', 'MarkOut', 'FormatWidth', 'FormatHeight'))
                or type(row.get('IsExportVideo')) is not bool or type(row.get('IsExportAudio')) is not bool
                or type(row.get('FrameRate')) not in (str, int, float)):
            raise ProductionActionError('invalid bound delivery job readback')
        try:
            rate = float(row['FrameRate'])
        except (TypeError, ValueError):
            raise ProductionActionError('invalid bound delivery job frame rate')
        if (not math.isfinite(rate) or not 1 <= rate <= 240 or not Path(row['TargetDir']).is_absolute()
                or '..' in Path(row['TargetDir']).parts):
            raise ProductionActionError('invalid bound delivery job path or frame rate')
        if action == 'delivery_start_job':
            identity = params['directory_identity']
            if (not isinstance(identity, dict) or set(identity) != {'device', 'inode'}
                    or any(type(v) is not int or v < 0 for v in identity.values())):
                raise ProductionActionError('invalid delivery directory identity')
    if 'require_empty_project' in params and type(params['require_empty_project']) is not bool:
        raise ProductionActionError('empty project flag must be boolean')
    if 'with_stills_and_luts' in params and params['with_stills_and_luts'] is not False:
        raise ProductionActionError('only bounded project metadata export is supported')
    if 'if_exists' in params and params['if_exists'] != 'fail':
        raise ProductionActionError('timeline reuse/versioning is forbidden')
    if 'format' in params and params['format'] != 'fcpxml':
        raise ProductionActionError('only exact source-clock FCPXML export is supported')
    if 'paths' in params and (not isinstance(params['paths'], list) or not 1 <= len(params['paths']) <= 15
            or any(not isinstance(p, str) or not p or '\x00' in p for p in params['paths'])
            or len(set(params['paths'])) != len(params['paths'])):
        raise ProductionActionError('invalid explicit import path list')
    if 'settings' in params:
        settings = params['settings']
        dolby_settings = {'hdrDolbyVersion':'4.0',
                          'hdrDolbyMasterDisplay':'1000-nit, BT.2020, D65, ST.2084, Full'}
        if (not isinstance(settings, dict) or not settings or not set(settings) <= SETTINGS | dolby_settings.keys()
                or any(not isinstance(v, str) or not v or len(v) > 128 for v in settings.values())):
            raise ProductionActionError('unsupported project settings')
        if set(settings) & dolby_settings.keys():
            if (len(settings) != 1 or params.get('require_empty_project') is not True
                    or not expected['project_id'] or expected['timeline_id'] is not None
                    or params.get('expected_project_id') != expected['project_id']
                    or settings != {key:dolby_settings[key] for key in settings}):
                raise ProductionActionError('Dolby setting requires the exact empty project and supported value')
    if (tool, action) == ('timeline', 'get_setting') and params['name'] not in SETTINGS | {'useCustomSettings'}:
        raise ProductionActionError('unsupported timeline setting')
    if 'clip_infos' in params:
        rows = params['clip_infos']
        if not isinstance(rows, list) or not 1 <= len(rows) <= 15:
            raise ProductionActionError('invalid positioned append rows')
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'media_pool_item_id', 'start_frame', 'end_frame', 'record_frame', 'track_index', 'media_type'}:
                raise ProductionActionError('unexpected positioned append fields')
            if not isinstance(row['media_pool_item_id'], str) or not row['media_pool_item_id']:
                raise ProductionActionError('append requires real media ID')
            for key in ('start_frame', 'end_frame', 'record_frame'):
                _integer(row[key])
            if row['end_frame'] <= row['start_frame'] or type(row['track_index']) is not int or row['track_index'] != 1 or type(row['media_type']) is not int or row['media_type'] != 1:
                raise ProductionActionError('unsupported source range or track/media type')
    if 'retained_jobs' in params:
        validate_retained_jobs(params['retained_jobs'],expected)
        if action=='delivery_create_job':
            before='retained_ready_guard()\n';after='\nretained_ready_guard(value["job_id"])\n'
        else:
            if params['job_id']==params['retained_jobs'][0]['row']['JobId']:
                raise ProductionActionError('new delivery cannot target its retained old job')
            before='retained_ready_guard(data["job_id"])\n';after='\nretained_ready_guard(data["job_id"])\n'
        spec=NativeAction(spec.required,RETAINED_READY_HELPER+'\n'+before+spec.body+after,spec.writes,spec.optional)
    if 'adopted_ready_job' in params:
        if params['adopted_ready_job'] is not True or 'retained_jobs' in params:
            raise ProductionActionError('adopted delivery must start only its unique Ready job')
        marker = 'if not p.StartRendering(data["job_id"]):'
        guard = ('status = p.GetRenderJobStatus(data["job_id"])\n'
                 'if (len(jobs) != 1 or not isinstance(status, dict) or status.get("JobStatus") != "Ready"\n'
                 '        or type(status.get("CompletionPercentage")) not in (int, float)\n'
                 '        or status["CompletionPercentage"] != 0):\n'
                 '    raise ValueError("adopted delivery is no longer the unique unstarted job")\n')
        # Keep historical start templates byte-identical when there is no adoption.
        if spec.body.count(marker) != 1:
            raise ProductionActionError('adopted delivery start template has no unique dispatch')
        spec = NativeAction(spec.required, spec.body.replace(marker, guard + marker, 1), spec.writes, spec.optional)
    encoded = json.dumps(params, sort_keys=True, ensure_ascii=True, allow_nan=False)
    binding = json.dumps(expected, sort_keys=True, ensure_ascii=True, allow_nan=False)
    script = 'import json\ndata = json.loads(' + repr(encoded) + ')\nexpected = json.loads(' + repr(binding) + ')\n'
    needs_grades = params.get('grades') is True or (tool,action)==('timeline_item_color','grade_boundary_report') or isinstance(preflight,dict) and 'grades' in preflight
    helpers = HELPERS + ('\n' + NATIVE_GRADE_HELPERS if needs_grades else '')
    script += helpers + '\n' + spec.body + '\nresult = {"value": value, "context": context()}\n'
    if spec.writes:
        encoded_preflight = json.dumps(preflight, sort_keys=True, ensure_ascii=True, allow_nan=False)
        guard = ('\npreflight = json.loads(' + repr(encoded_preflight) + ')\n'
            'if json.loads(json.dumps(snapshot(preflight["inventory"] is not None, "inspection" in preflight, "view" in preflight, "source_color" in preflight, "grades" in preflight, "gallery" in preflight))) != preflight:\n'
            '    raise ValueError("native preflight state changed before mutation")\n')
        script = script.replace(helpers + '\n', helpers + guard, 1)
    return spec, script, hashlib.sha256(script.encode()).hexdigest()


def compile_navigation_action(tool, action, params, expected, *, preflight, navigation_preflight):
    """Build only a fixed navigation write with an additional exact live guard."""
    if (tool, action) not in {('project_manager','save'), ('project_manager','load_existing_bound'),
                              ('timeline','select_owned_timeline')}:
        raise ProductionActionError('unsupported official navigation write')
    required = {'project','projects','rendering','database','folder','timelines','timeline'}
    if type(expected) is not dict or type(navigation_preflight) is not dict or set(navigation_preflight) != required:
        raise ProductionActionError('navigation requires its complete fresh observation')
    project = navigation_preflight['project']; timeline = navigation_preflight['timeline']
    if ((project.get('id') if isinstance(project,dict) else None) != expected.get('project_id')
            or (timeline.get('id') if isinstance(timeline,dict) else None) != expected.get('timeline_id')
            or navigation_preflight['rendering'] is not False):
        raise ProductionActionError('navigation preflight does not match the native context')
    if (type(preflight) is not dict or preflight.get('context') != expected
            or preflight.get('project') != project or preflight.get('timelines') != navigation_preflight['timelines']
            or preflight.get('rendering') is not False
            or project is not None and (type(preflight.get('inventory')) is not dict
                                        or type(preflight.get('settings')) is not dict)
            or timeline is not None and (type(preflight.get('structure')) is not dict
                                         or preflight['structure'].get('id') != timeline.get('id')
                                         or preflight['structure'].get('name') != timeline.get('name'))):
        raise ProductionActionError('navigation requires a full context-bound native snapshot')
    spec, script, _ = compile_production_action(tool,action,params,expected,preflight=preflight)
    expected_json = json.dumps(navigation_preflight,sort_keys=True,ensure_ascii=True,allow_nan=False)
    body = '\n' + spec.body + '\nresult = {"value": value, "context": context()}\n'
    guard = ('\nnavigation_expected = json.loads(' + repr(expected_json) + ')\n'
             + (ROOT_NAVIGATION_OBSERVATION if navigation_preflight['folder'] == '' else NAVIGATION_OBSERVATION)
             + '\nif value != navigation_expected:\n'
             + '    raise ValueError("navigation state changed before mutation")\n')
    if script.count(body) != 1:
        raise ProductionActionError('navigation template guard insertion is ambiguous')
    script = script.replace(body,guard + body,1)
    return spec, script, hashlib.sha256(script.encode()).hexdigest()
