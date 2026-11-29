"""Reviewed fixed Resolve API templates. Unsupported operations fail closed.

This initial registry deliberately does not claim parity with vendor safe color,
append or delivery macros. Model/tool strings are data, never Python source.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json


class OfficialActionError(ValueError):
    pass


@dataclass(frozen=True)
class Action:
    fields: frozenset[str]
    body: str
    writes: bool = False
    bound: bool = False


IDENTITY = '''
p = resolve.GetProjectManager().GetCurrentProject()
t = p.GetCurrentTimeline() if p else None
identity = {"project_id": p.GetUniqueId() if p else None,
            "project_name": p.GetName() if p else None,
            "timeline_id": t.GetUniqueId() if t else None,
            "timeline_name": t.GetName() if t else None}
'''
GUARD = '''
if identity["project_id"] != data["project_id"] or identity["timeline_id"] != data["timeline_id"]:
    raise ValueError("native project/timeline identity changed")
'''

HDR_PROBE_SETTINGS = {
    "colorScienceMode": "davinciYRGB",
    "separateColorSpaceAndGamma": "0",
    "colorSpaceTimeline": "Rec.2020 ST2084 1000 nits",
    "colorSpaceOutput": "Rec.2020 ST2084 1000 nits",
    "hdrMasteringOn": "1",
    "hdrDolbyControlsOn": "1",
    "hdrDolbyVersion": "4.0",
    "hdrDolbyMasterDisplay": "1000-nit, BT.2020, D65, ST.2084, Full",
}

MANAGED_HDR_PROBE_PREFIX = '_mcp_OfficialProbe_HDR_RCM_'
MANAGED_HDR_SLOG3_PROBE_PREFIX = MANAGED_HDR_PROBE_PREFIX + 'SLog3_'
MANAGED_HDR_SLOG3_SAMPLE_PREFIX = MANAGED_HDR_SLOG3_PROBE_PREFIX + 'Sample_'
MANAGED_HDR_WORK_PREFIX = MANAGED_HDR_PROBE_PREFIX + 'Work_'
MANAGED_HDR_CHART_NAMES = {
    'tagged_rec709': 'reference-rec709-chart.mov',
    'rec709_scene': 'reference-rec709-scene-chart.mov',
    'sony_sgamut3cine_slog3': 'reference-slog3-chart.mov',
}
MANAGED_HDR_INPUT_SPACES = {
    MANAGED_HDR_CHART_NAMES['tagged_rec709']: 'Rec.709 Gamma 2.4',
    MANAGED_HDR_CHART_NAMES['rec709_scene']: 'Rec.709 (Scene)',
    MANAGED_HDR_CHART_NAMES['sony_sgamut3cine_slog3']: 'S-Gamut3.Cine/S-Log3',
}
MANAGED_HDR_PROBE_SETTINGS = {
    'colorScienceMode': 'davinciYRGBColorManagedv2',
    'isAutoColorManage': '0',
    'rcmPresetMode': 'Custom',
    'separateColorSpaceAndGamma': '0',
    'colorSpaceInput': 'Rec.709 Gamma 2.4',
    'colorSpaceTimeline': 'DaVinci WG/Intermediate',
    'timelineWorkingLuminanceMode': 'HDR 1000',
    'colorSpaceOutput': HDR_PROBE_SETTINGS['colorSpaceOutput'],
}
MANAGED_HDR_SLOG3_PROBE_SETTINGS = {
    **MANAGED_HDR_PROBE_SETTINGS,
    'timelineWorkingLuminanceMode': 'HDR ER 1000/4000',
}
MANAGED_HDR_WORK_SETTINGS = {
    **MANAGED_HDR_SLOG3_PROBE_SETTINGS,
    **{key:value for key,value in HDR_PROBE_SETTINGS.items() if key.startswith('hdr')},
}
MANAGED_HDR_SETTINGS_SCRIPT = (
    f"managed_hdr_prefix = {MANAGED_HDR_PROBE_PREFIX!r}\n"
    f"hdr_probe_settings = ({MANAGED_HDR_SLOG3_PROBE_SETTINGS!r}"
    f" if p.GetName().startswith({MANAGED_HDR_SLOG3_PROBE_PREFIX!r})"
    f" else {MANAGED_HDR_PROBE_SETTINGS!r})\n"
)

HDR_PROBE_READ = '''
if p is None:
    raise ValueError("HDR diagnostic project is not open")
result = {"identity": identity, "timeline_count": p.GetTimelineCount(),
    "settings": {key: p.GetSetting(key) for key in hdr_probe_settings}}
'''

HDR_PROBE_CONFIGURE = '''
if not p.GetName().startswith(probe_prefix) or t is not None or p.GetTimelineCount() != 0:
    raise ValueError("HDR settings require the exact empty HDR diagnostic project")
rejected_setting = None
for key, value in hdr_probe_settings.items():
    if not p.SetSetting(key, value) or p.GetSetting(key) != value:
        rejected_setting = key
        break
''' + HDR_PROBE_READ + '\nresult["rejected_setting"] = rejected_setting\n'

REGISTRY = {
    ('connection', 'identity'): Action(frozenset(), 'result = identity'),
    ('connection', 'context'): Action(frozenset(), '''
database = resolve.GetProjectManager().GetCurrentDatabase()
if not isinstance(database, dict) or database.get("DbType") != "Disk":
    raise ValueError("official connection requires a local Disk project library")
result = {"identity": identity, "database_type": database["DbType"],
    "resolve_version": resolve.GetVersionString()}
'''),
    ('capability', 'render_capabilities'): Action(frozenset(), '''
if p is None:
    raise ValueError("no project for render capability query")
result = {"formats": p.GetRenderFormats(), "mov_codecs": p.GetRenderCodecs("mov")}
'''),
    ('capability', 'dolby_delivery'): Action(frozenset(), '''
presets = p.GetRenderPresetList()
if (not isinstance(presets, list) or len(presets) > 512
        or any(not isinstance(name, str) or not 0 < len(name) <= 256 or "\\x00" in name for name in presets)):
    raise ValueError("native render preset list is unavailable or exceeds its bound")
settings = {key: p.GetSetting(key) for key in ("colorSpaceTimeline", "colorSpaceOutput",
    "hdrMasteringOn", "hdrDolbyControlsOn", "hdrDolbyVersion", "hdrDolbyMasterDisplay")}
if any(value is not None and (not isinstance(value, str) or len(value) > 128 or "\\x00" in value)
        for value in settings.values()):
    raise ValueError("native Dolby project setting is unavailable or exceeds its bound")
versions = [label for label, symbol in (("2.9", "EXPORT_DOLBY_VISION_VER_2_9"),
    ("4.0", "EXPORT_DOLBY_VISION_VER_4_0"), ("5.1", "EXPORT_DOLBY_VISION_VER_5_1"))
    if getattr(resolve, symbol, None) is not None]
result = {"analysis_method_exposed": callable(getattr(t, "AnalyzeDolbyVision", None)),
    "metadata_export_versions": versions, "related_presets": sorted({name for name in presets
        if any(keyword in name.casefold() for keyword in ("dolby", "hdr", "imf"))}),
    "project_settings": settings}
''', bound=True),
    ('capability', 'hdr_probe_settings'): Action(frozenset(),
        "hdr_probe_settings = " + repr(HDR_PROBE_SETTINGS) + "\n" + HDR_PROBE_READ),
    ('capability', 'configure_hdr_probe'): Action(frozenset(),
        "probe_prefix = '_mcp_OfficialProbe_HDR_'\nhdr_probe_settings = " + repr(HDR_PROBE_SETTINGS)
        + "\n" + HDR_PROBE_CONFIGURE, writes=True, bound=True),
    ('capability', 'managed_hdr_probe_settings'): Action(frozenset(),
        MANAGED_HDR_SETTINGS_SCRIPT + HDR_PROBE_READ, bound=True),
    ('capability', 'configure_managed_hdr_probe'): Action(frozenset(),
        MANAGED_HDR_SETTINGS_SCRIPT + "probe_prefix = managed_hdr_prefix\n"
        + HDR_PROBE_CONFIGURE, writes=True, bound=True),
    ('capability', 'analyze_hdr_probe'): Action(frozenset({'item_id', 'metadata_path'}),
        "hdr_probe_settings = " + repr(HDR_PROBE_SETTINGS) + """
if (not p.GetName().startswith("_mcp_OfficialProbe_HDR_")
        or not t.GetName().startswith("_mcp_OfficialProbe_Duplicate_")
        or any(p.GetSetting(key) != expected for key, expected in hdr_probe_settings.items())):
    raise ValueError("Dolby analysis requires the independently configured diagnostic duplicate")
if p.IsRenderingInProgress() or t.GetTrackCount("video") != 1:
    raise ValueError("diagnostic Dolby timeline is not idle or has extra video tracks")
items = t.GetItemListInTrack("video", 1) or []
if (len(items) != 1 or items[0].GetUniqueId() != data["item_id"]
        or t.GetEndFrame() - t.GetStartFrame() != 12
        or items[0].GetStart() != t.GetStartFrame() or items[0].GetEnd() != t.GetEndFrame()):
    raise ValueError("diagnostic Dolby analysis requires the exact twelve-frame reference clip")
export_type = getattr(resolve, "EXPORT_DOLBY_VISION_VER_4_0", None)
if export_type is None or not callable(getattr(t, "AnalyzeDolbyVision", None)):
    raise ValueError("Dolby Vision 4.0 runtime endpoints unavailable")
if not t.AnalyzeDolbyVision():
    raise ValueError("native Dolby Vision analysis did not succeed")
if not t.Export(data["metadata_path"], export_type):
    raise ValueError("native Dolby Vision metadata export did not succeed")
result = {"timeline_id": identity["timeline_id"], "item_id": data["item_id"], "frame_count": 12,
    "metadata_path": data["metadata_path"], "analysis": "start_returned_success", "xml_export": "returned_success"}
""", writes=True, bound=True),
    ('capability', 'apply_hdr_calibration_cst'): Action(frozenset({'item_id','media_id','path'}),
        MANAGED_HDR_SETTINGS_SCRIPT
        + "managed_inputs = " + repr(MANAGED_HDR_INPUT_SPACES) + "\n"
        "sony_sample_prefix = " + repr(MANAGED_HDR_SLOG3_SAMPLE_PREFIX) + "\n"
        "if not p.GetName().startswith(managed_hdr_prefix):\n    hdr_probe_settings = " + repr(HDR_PROBE_SETTINGS) + """
if (not p.GetName().startswith("_mcp_OfficialProbe_HDR_")
        or not t.GetName().startswith("_mcp_OfficialProbe_Duplicate_")
        or p.IsRenderingInProgress()
        or t.GetEndFrame() - t.GetStartFrame() != 12
        or any(p.GetSetting(key) != value for key,value in hdr_probe_settings.items())):
    raise ValueError("HDR calibration requires its isolated twelve-frame PQ duplicate")
rows=t.GetItemListInTrack("video",1) or []
if (t.GetTrackCount("video")!=1 or len(rows)!=1 or rows[0].GetUniqueId()!=data["item_id"]
        or rows[0].GetMediaPoolItem().GetUniqueId()!=data["media_id"]):
    raise ValueError("HDR calibration clip identity changed")
if p.GetName().startswith(managed_hdr_prefix):
    media = rows[0].GetMediaPoolItem()
    source_name = media.GetClipProperty("File Path").rsplit("/",1)[-1]
    if p.GetName().startswith(sony_sample_prefix):
        source_name = "reference-slog3-chart.mov"
    expected = managed_inputs.get(source_name)
    if expected is None or media.GetClipProperty("Input Color Space") != expected:
        raise ValueError("Managed HDR grade requires the exact chart and verified colour input")
if not resolve.OpenPage("color"):
    raise ValueError("HDR calibration Color page unavailable")
graph=rows[0].GetNodeGraph()
if graph is None or not graph.ApplyGradeFromDRX(data["path"],0):
    raise ValueError("Calibration CST application failed")
result={"item_id":data["item_id"],"path":data["path"],"timeline_id":identity["timeline_id"]}
""", writes=True, bound=True),
    ('capability', 'media_snapshot'): Action(frozenset(), '''
if p is None:
    raise ValueError("no project for media query")
clips = p.GetMediaPool().GetRootFolder().GetClipList() or []
if len(clips) > 100:
    raise ValueError("diagnostic media bound exceeded")
result = {"identity": identity, "timeline_fps": p.GetSetting("timelineFrameRate"),
    "clips": [{"id": clip.GetUniqueId(), "path": clip.GetClipProperty("File Path"),
        "fps": clip.GetClipProperty("FPS"), "resolution": clip.GetClipProperty("Resolution")}
        for clip in clips]}
'''),
    ('capability', 'project_copy_start'): Action(frozenset({'name', 'backup_path'}), '''
manager = resolve.GetProjectManager()
if data["name"] in manager.GetProjectListInCurrentFolder():
    raise ValueError("diagnostic project already exists")
if p.GetName() not in manager.GetProjectListInCurrentFolder():
    raise ValueError("parent project is not a saved local project")
if not manager.ExportProject(p.GetName(), data["backup_path"], False):
    raise ValueError("parent project backup failed")
copy = manager.CreateProject(data["name"])
if not copy or copy.GetUniqueId() == identity["project_id"]:
    raise ValueError("independent project identity missing")
result = {"id": copy.GetUniqueId(), "name": copy.GetName(), "original_id": identity["project_id"]}
''', writes=True, bound=True),
    ('capability', 'restore_project'): Action(frozenset({'target_project_name', 'target_project_id', 'target_timeline_id'}), '''
manager = resolve.GetProjectManager()
if not p.GetName().startswith("_mcp_OfficialProbe_"):
    raise ValueError("restore only leaves diagnostic project")
restored = manager.LoadProject(data["target_project_name"])
if not restored or restored.GetUniqueId() != data["target_project_id"]:
    raise ValueError("parent restore identity mismatch")
if restored.GetTimelineCount() > 1000:
    raise ValueError("too many parent timelines")
rows = [row for i in range(1, restored.GetTimelineCount()+1)
    for row in [restored.GetTimelineByIndex(i)] if row.GetUniqueId() == data["target_timeline_id"]]
if len(rows) != 1 or not restored.SetCurrentTimeline(rows[0]):
    raise ValueError("parent timeline restore failed")
current = restored.GetCurrentTimeline()
result = {"project_id": restored.GetUniqueId(), "timeline_id": current.GetUniqueId()}
''', writes=True, bound=True),
    ('capability', 'source_fixture'): Action(frozenset({'source_path'}),
        "managed_hdr_prefix = " + repr(MANAGED_HDR_PROBE_PREFIX) + "\n"
        "managed_inputs = " + repr(MANAGED_HDR_INPUT_SPACES) + "\n"
        "sony_sample_prefix = " + repr(MANAGED_HDR_SLOG3_SAMPLE_PREFIX) + '''
if not p.GetName().startswith("_mcp_OfficialProbe_") or p.GetTimelineCount() != 0:
    raise ValueError("source fixture requires new empty diagnostic project")
real_sample = p.GetName().startswith(sony_sample_prefix)
if real_sample != ("source_start_frame" in data):
    raise ValueError("source window action requires its separate sample project")
pool = p.GetMediaPool()
if pool.GetRootFolder().GetClipList() or pool.GetRootFolder().GetSubFolderList():
    raise ValueError("diagnostic project media pool is not empty")
clips = pool.ImportMedia([data["source_path"]])
if not clips or len(clips) != 1 or clips[0].GetClipProperty("File Path") != data["source_path"]:
    raise ValueError("exact diagnostic media import failed")
input_override = None
if p.GetName().startswith(managed_hdr_prefix):
    source_name = "reference-slog3-chart.mov" if real_sample else data["source_path"].rsplit("/",1)[-1]
    expected = managed_inputs.get(source_name)
    if expected is None:
        raise ValueError("managed color override requires its synthetic media")
    before = clips[0].GetClipProperty("Input Color Space")
    accepted = bool(clips[0].SetClipProperty("Input Color Space", expected))
    after = clips[0].GetClipProperty("Input Color Space")
    input_override = {"before": before, "accepted": accepted, "after": after,
        "gamma": clips[0].GetClipProperty("Input Gamma")}
fps = clips[0].GetClipProperty("FPS")
if not p.SetSetting("timelineFrameRate", str(fps)):
    raise ValueError("diagnostic source frame rate rejected")
timeline = pool.CreateEmptyTimeline("_mcp_OfficialProbe_Source")
if not timeline or not p.SetCurrentTimeline(timeline):
    raise ValueError("diagnostic source timeline creation failed")
if abs(float(timeline.GetSetting("timelineFrameRate")) - float(fps)) > 0.00001:
    raise ValueError("diagnostic source and timeline FPS mismatch")
start = data.get("source_start_frame", 0)
items = pool.AppendToTimeline([{"mediaPoolItem": clips[0], "startFrame": start,
    "endFrame": start + 12, "mediaType": 1}])
if not items or len(items) != 1:
    raise ValueError("diagnostic append failed")
if not resolve.GetProjectManager().SaveProject():
    raise ValueError("diagnostic project save failed")
result = {"timeline_id": timeline.GetUniqueId(), "item_id": items[0].GetUniqueId(),
    "media_id": clips[0].GetUniqueId(), "source_path": clips[0].GetClipProperty("File Path")}
if input_override is not None:
    result["input_override"] = input_override
''', writes=True, bound=True),
    ('capability', 'snapshot'): Action(frozenset(), "sony_sample_prefix = " + repr(MANAGED_HDR_SLOG3_SAMPLE_PREFIX) + '''
if t is None:
    result = {"identity": identity, "items": []}
else:
    rows = []
    for kind in ["video", "audio"]:
        count = t.GetTrackCount(kind)
        if count > 32:
            raise ValueError("diagnostic track bound exceeded")
        for index in range(1, count+1):
            items = t.GetItemListInTrack(kind, index) or []
            if len(items) > 1000:
                raise ValueError("diagnostic item bound exceeded")
            for item in items:
                media = item.GetMediaPoolItem()
                rows.append({"kind": kind, "track": index, "id": item.GetUniqueId(),
                    "start": item.GetStart(), "end": item.GetEnd(),
                    "source_start": item.GetSourceStartFrame(), "source_end": item.GetSourceEndFrame(),
                    "media_id": media.GetUniqueId() if media else None,
                    "source_path": media.GetClipProperty("File Path") if media else None})
                if kind == "video" and p.GetName().startswith(sony_sample_prefix):
                    rows[-1]["source_left_offset"] = item.GetLeftOffset(True)
                    rows[-1]["source_start_time"] = item.GetSourceStartTime()
                    rows[-1]["source_end_time"] = item.GetSourceEndTime()
                    rows[-1]["source_fps"] = media.GetClipProperty("FPS")
    result = {"identity": identity, "start": t.GetStartFrame(), "end": t.GetEndFrame(),
        "items": rows}
'''),
    ('timeline', 'list'): Action(frozenset(), '''
result = {"timelines": [{"name": row.GetName(), "id": row.GetUniqueId(), "index": i}
    for i in range(1, min(p.GetTimelineCount(), 1000) + 1)
    for row in [p.GetTimelineByIndex(i)]]} if p else {"timelines": []}
if p and p.GetTimelineCount() > 1000:
    raise ValueError("timeline list exceeds supported bound")
'''),
    ('timeline', 'get_current'): Action(frozenset(), '''
if t is None:
    raise ValueError("no current timeline")
result = {"name": t.GetName(), "id": t.GetUniqueId()}
'''),
    ('project_manager', 'get_current'): Action(frozenset(), '''
if p is None:
    raise ValueError("no current project")
result = {"name": p.GetName(), "id": p.GetUniqueId()}
'''),
    ('timeline', 'get_track_count'): Action(frozenset({'track_type'}), '''
if t is None:
    raise ValueError("no current timeline")
result = {"count": t.GetTrackCount(data["track_type"])}
'''),
    ('capability', 'duplicate'): Action(frozenset({'name'}), '''
if not data["name"].startswith("_mcp_OfficialProbe_"):
    raise ValueError("diagnostic duplicate requires reserved name")
if p.GetTimelineCount() > 1000:
    raise ValueError("too many timelines")
for i in range(1, p.GetTimelineCount()+1):
    if p.GetTimelineByIndex(i).GetName() == data["name"]:
        raise ValueError("diagnostic timeline already exists; never repeat duplicate")
copy = t.DuplicateTimeline(data["name"])
if not copy or copy.GetUniqueId() == t.GetUniqueId():
    raise ValueError("duplicate identity not established")
if not resolve.GetProjectManager().SaveProject():
    raise ValueError("diagnostic duplicate save failed")
result = {"id": copy.GetUniqueId(), "name": copy.GetName(), "original_id": t.GetUniqueId(),
    "current_timeline_id": p.GetCurrentTimeline().GetUniqueId()}
''', writes=True, bound=True),
    ('capability', 'select'): Action(frozenset({'target_id'}), '''
if p.GetTimelineCount() > 1000:
    raise ValueError("too many timelines")
matches = [row for i in range(1, p.GetTimelineCount()+1)
    for row in [p.GetTimelineByIndex(i)] if row.GetUniqueId() == data["target_id"]]
if len(matches) != 1 or not p.SetCurrentTimeline(matches[0]):
    raise ValueError("exact timeline selection failed")
current = p.GetCurrentTimeline()
result = {"id": current.GetUniqueId(), "name": current.GetName()}
''', writes=True, bound=True),
    ('capability', 'render_start'): Action(frozenset({'output_directory', 'output_name'}), '''
if not t.GetName().startswith("_mcp_OfficialProbe_"):
    raise ValueError("render proof requires diagnostic copy")
if p.IsRenderingInProgress():
    raise ValueError("another render is already active")
if not p.SetCurrentRenderFormatAndCodec("mov", "H264"):
    raise ValueError("diagnostic codec unsupported")
start = t.GetStartFrame()
if t.GetEndFrame() - start < 12:
    raise ValueError("diagnostic source shorter than twelve frames")
settings = {"TargetDir": data["output_directory"], "CustomName": data["output_name"],
    "SelectAllFrames": False, "MarkIn": start, "MarkOut": start+11,
    "ExportVideo": True, "ExportAudio": False, "FormatWidth": 1920, "FormatHeight": 1080}
if not p.SetRenderSettings(settings):
    raise ValueError("diagnostic render settings rejected")
job = p.AddRenderJob()
if not job:
    raise ValueError("diagnostic render job missing")
if not resolve.GetProjectManager().SaveProject():
    raise ValueError("diagnostic render job save failed")
if not p.StartRendering(job):
    raise ValueError("diagnostic render start rejected")
result = {"job_id": job, "start_frame": start, "end_frame_exclusive": start+12}
''', writes=True, bound=True),
    ('capability', 'render_status'): Action(frozenset({'job_id'}), '''
status = p.GetRenderJobStatus(data["job_id"])
if not isinstance(status, dict) or not status:
    raise ValueError("render job status missing")
result = {"job_id": data["job_id"], "status": status, "rendering": p.IsRenderingInProgress()}
''', bound=True),
    ('capability', 'probe_renderer_idle'): Action(frozenset(), '''
result = {"rendering": bool(p.IsRenderingInProgress())}
''', bound=True),
    ('capability', 'hdr_probe_render_state'): Action(frozenset(), '''
if not p.GetName().startswith("_mcp_OfficialProbe_HDR_"):
    raise ValueError("HDR render state belongs to a diagnostic project")
result = {"selected": p.GetCurrentRenderFormatAndCodec(), "mode": p.GetCurrentRenderMode(),
    "job_count": len(p.GetRenderJobList() or []), "project_fps": p.GetSetting("timelineFrameRate")}
''', bound=True),
    ('capability', 'render_hdr_probe'): Action(frozenset({'output_directory', 'output_name', 'codec'}),
        MANAGED_HDR_SETTINGS_SCRIPT
        + "if not p.GetName().startswith(managed_hdr_prefix):\n    hdr_probe_settings = " + repr(HDR_PROBE_SETTINGS) + """
if (not p.GetName().startswith("_mcp_OfficialProbe_HDR_")
        or not t.GetName().startswith("_mcp_OfficialProbe_Duplicate_")
        or any(p.GetSetting(key) != value for key, value in hdr_probe_settings.items())):
    raise ValueError("HDR render requires the verified diagnostic duplicate and PQ settings")
if p.IsRenderingInProgress():
    raise ValueError("native renderer already active")
start = t.GetStartFrame()
if t.GetEndFrame() - start != 12:
    raise ValueError("HDR diagnostic render requires the exact twelve-frame timeline")
codec = data["codec"]
if codec not in {"ProRes422HQ", "ProRes4444XQ"}:
    raise ValueError("HDR diagnostic codec is outside the approved profiles")
if not p.SetCurrentRenderFormatAndCodec("mov", codec):
    raise ValueError("HDR diagnostic ProRes codec rejected")
selected = p.GetCurrentRenderFormatAndCodec()
if selected.get("format") != "mov" or selected.get("codec") != codec:
    raise ValueError("HDR diagnostic Codec and container did not roundtrip")
if p.GetCurrentRenderMode() != 1:
    p.SetCurrentRenderMode(1)
if p.GetCurrentRenderMode() != 1:
    raise ValueError("HDR diagnostic requires single clip mode")
settings = {"TargetDir": data["output_directory"], "CustomName": data["output_name"],
    "SelectAllFrames": False, "MarkIn": start, "MarkOut": start + 11,
    "ExportVideo": True, "ExportAudio": False, "FormatWidth": 3840, "FormatHeight": 2160,
    "FrameRate": float(t.GetSetting("timelineFrameRate"))}
if not p.SetRenderSettings(settings):
    result = {"rejected_stage": "settings"}
else:
    job = p.AddRenderJob()
    if not job:
        result = {"rejected_stage": "queue"}
    elif not p.StartRendering(job):
        result = {"rejected_stage": "start", "job_id": job}
    else:
        result = {"job_id": job, "start_frame": start, "end_frame_exclusive": start + 12}
""", writes=True, bound=True),
    ('capability', 'render_jobs'): Action(frozenset(), '''
jobs = p.GetRenderJobList()
if not isinstance(jobs, list) or len(jobs) > 1000:
    raise ValueError("render job list invalid or exceeds bound")
result = {"jobs": jobs}
''', bound=True),
}

REGISTRY[('capability', 'source_fixture_window')] = Action(
    frozenset({'source_path','source_start_frame'}), REGISTRY[('capability', 'source_fixture')].body,
    writes=True, bound=True)

MANAGED_HDR_WORK_STATE = '''
if t is None or not p.GetName().startswith(work_prefix):
    raise ValueError("managed HDR requires its exact independent project timeline")
if t.GetTrackCount("video") != 1:
    raise ValueError("managed HDR requires one verified video track")
clips = t.GetItemListInTrack("video", 1) or []
if not 1 <= len(clips) <= 45:
    raise ValueError("managed HDR cut count outside its bound")
rows = []
for clip in sorted(clips, key=lambda item: item.GetStart()):
    media = clip.GetMediaPoolItem()
    graph = clip.GetNodeGraph()
    rows.append({"id":clip.GetUniqueId(), "media_id":media.GetUniqueId(), "source_path":media.GetClipProperty("File Path"),
        "start":clip.GetStart(), "end":clip.GetEnd(), "source_start":clip.GetSourceStartFrame(),
        "source_end":clip.GetSourceEndFrame(), "input_color_space":media.GetClipProperty("Input Color Space"),
        "node_count":graph.GetNumNodes() if graph else None, "first_node":graph.GetNodeLabel(1) if graph and graph.GetNumNodes() else None,
        "geometry":{key:clip.GetProperty(key) for key in ("RotationAngle","FlipX","FlipY","ZoomX","ZoomY","Pan","Tilt",
            "CropLeft","CropRight","CropTop","CropBottom")}})
result = {"identity":identity, "start":t.GetStartFrame(), "end":t.GetEndFrame(), "rows":rows,
    "custom_settings":t.GetSetting("useCustomSettings"), "fps":t.GetSetting("timelineFrameRate"),
    "settings":{key:p.GetSetting(key) for key in work_settings}}
'''
_MANAGED_WORK_HEADER = f'work_prefix = {MANAGED_HDR_WORK_PREFIX!r}\nwork_settings = {MANAGED_HDR_WORK_SETTINGS!r}\n'
REGISTRY[('capability','managed_hdr_work_state')] = Action(frozenset(),_MANAGED_WORK_HEADER+MANAGED_HDR_WORK_STATE)
REGISTRY[('capability','managed_hdr_source_clock')] = Action(frozenset(),_MANAGED_WORK_HEADER+'''
if (not p.GetName().startswith((work_prefix,"_mcp_OpenMontage_"))
        or t.GetTrackCount("video")!=1 or p.IsRenderingInProgress()):
    raise ValueError("HDR source clock requires the idle owned assembly or managed work copy")
clips=sorted(t.GetItemListInTrack("video",1) or [],key=lambda item:item.GetStart())
if not 1<=len(clips)<=45:
    raise ValueError("HDR source clock cut count exceeds its bound")
rows=[]
for clip in clips:
    media=clip.GetMediaPoolItem()
    rows.append({"id":clip.GetUniqueId(),"source_path":media.GetClipProperty("File Path"),
        "start":clip.GetStart(),"end":clip.GetEnd(),"source_fps":media.GetClipProperty("FPS"),
        "source_start":clip.GetSourceStartFrame(),"source_end":clip.GetSourceEndFrame(),
        "left_offset":clip.GetLeftOffset(True),"right_offset":clip.GetRightOffset(True),
        "source_start_time":clip.GetSourceStartTime(),"source_end_time":clip.GetSourceEndTime()})
result={"identity":identity,"start":t.GetStartFrame(),"end":t.GetEndFrame(),"rows":rows}
''',bound=True)
REGISTRY[('capability','import_managed_hdr_work')] = Action(frozenset({'name','backup_path','timeline_name'}),
    _MANAGED_WORK_HEADER+'''
manager = resolve.GetProjectManager()
if (not data["name"].startswith(work_prefix)
        or data["name"] in manager.GetProjectListInCurrentFolder()
        or p.IsRenderingInProgress()):
    raise ValueError("managed HDR import requires a fresh local project name and idle original")
if not manager.ImportProject(data["backup_path"],data["name"]):
    raise ValueError("independent Resolve project import was rejected")
copy = manager.LoadProject(data["name"])
if not copy or copy.GetUniqueId() == identity["project_id"] or copy.GetTimelineCount() > 32:
    raise ValueError("managed HDR import did not establish an independent project")
timelines = [copy.GetTimelineByIndex(i) for i in range(1,copy.GetTimelineCount()+1)]
matches = [row for row in timelines if row.GetName() == data["timeline_name"]]
if len(matches)!=1 or not copy.SetCurrentTimeline(matches[0]):
    raise ValueError("managed HDR import cannot identify the exact assembly timeline")
result = {"project_id":copy.GetUniqueId(),"project_name":copy.GetName(),"timeline_id":matches[0].GetUniqueId(),
    "timeline_name":matches[0].GetName()}
''',writes=True,bound=True)
REGISTRY[('capability','configure_managed_hdr_work')] = Action(frozenset(),_MANAGED_WORK_HEADER+'''
if not p.GetName().startswith(work_prefix) or p.IsRenderingInProgress() or t.GetSetting("useCustomSettings") not in ("0",False):
    raise ValueError("managed HDR working timeline must inherit the independent project settings")
rejected = None
for key,value in work_settings.items():
    if not p.SetSetting(key,value) or p.GetSetting(key)!=value:
        rejected=key
        break
'''+MANAGED_HDR_WORK_STATE+'\nresult["rejected_setting"]=rejected\n',writes=True,bound=True)
REGISTRY[('capability','apply_managed_hdr_work_grade')] = Action(
    frozenset({'item_id','media_id','source_path','input_color_space','path','node_label'}),_MANAGED_WORK_HEADER+'''
if (not p.GetName().startswith(work_prefix) or p.IsRenderingInProgress()
        or any(p.GetSetting(key)!=value for key,value in work_settings.items())):
    raise ValueError("managed HDR grade requires verified independent project settings")
matches=[clip for clip in t.GetItemListInTrack("video",1) or [] if clip.GetUniqueId()==data["item_id"]]
if len(matches)!=1:
    raise ValueError("managed HDR grade target changed")
clip=matches[0]
media=clip.GetMediaPoolItem()
if media.GetUniqueId()!=data["media_id"] or media.GetClipProperty("File Path")!=data["source_path"]:
    raise ValueError("managed HDR media binding changed")
if (media.GetClipProperty("Input Color Space")!=data["input_color_space"]
        and (not media.SetClipProperty("Input Color Space",data["input_color_space"])
        or media.GetClipProperty("Input Color Space")!=data["input_color_space"])):
    raise ValueError("managed HDR input space failed to roundtrip")
if not resolve.OpenPage("color"):
    raise ValueError("managed HDR Color page unavailable")
graph=clip.GetNodeGraph()
if not graph or not graph.ApplyGradeFromDRX(data["path"],0):
    raise ValueError("managed HDR technical grade was rejected")
if not resolve.GetProjectManager().SaveProject():
    raise ValueError("managed HDR independent project save failed")
result={"item_id":data["item_id"],"input_color_space":data["input_color_space"],"node_label":data["node_label"]}
''',writes=True,bound=True)
_TECHNICAL_GRADE = REGISTRY[('capability','apply_managed_hdr_work_grade')]
REGISTRY[('capability','apply_managed_hdr_creative_grade')] = Action(
    _TECHNICAL_GRADE.fields,_TECHNICAL_GRADE.body,writes=True,bound=True)
REGISTRY[('capability','managed_hdr_creative_readback')] = Action(frozenset({'item_id'}),
    _MANAGED_WORK_HEADER+MANAGED_HDR_WORK_STATE+'''
matches=[clip for clip in clips if clip.GetUniqueId()==data["item_id"]]
if len(matches)!=1:
    raise ValueError("creative HDR readback lost its exact graded item")
graph=matches[0].GetNodeGraph()
if not graph or graph.GetNumNodes()!=3:
    raise ValueError("creative HDR readback did not find three native nodes")
result["creative_labels"]=[graph.GetNodeLabel(i) for i in (1,2,3)]
''',bound=True)
REGISTRY[('capability','export_managed_hdr_creative_proof')] = Action(frozenset({
    'item_id','record_frame','timecode','output_directory'}),_MANAGED_WORK_HEADER+'''
if (not p.GetName().startswith(work_prefix) or not t.GetName().startswith("_mcp_OfficialProbe_RCM_Style_")
        or t.GetTrackCount("video")!=1 or p.IsRenderingInProgress() or resolve.GetCurrentPage()!="color"):
    raise ValueError("creative proof export requires the idle isolated Color timeline")
matches=[row for row in (t.GetItemListInTrack("video",1) or []) if row.GetUniqueId()==data["item_id"]]
if len(matches)!=1 or not matches[0].GetStart()<=data["record_frame"]<matches[0].GetEnd():
    raise ValueError("creative proof lost the exact target cut")
gallery=p.GetGallery()
album=gallery.GetCurrentStillAlbum() if gallery else None
if not album:
    raise ValueError("creative proof needs the existing gallery album")
original=t.GetCurrentTimecode()
still=None
try:
    if not t.SetCurrentTimecode(data["timecode"]) or t.GetCurrentTimecode()!=data["timecode"]:
        raise ValueError("creative proof timecode did not roundtrip")
    item=t.GetCurrentVideoItem()
    if not item or item.GetUniqueId()!=data["item_id"]:
        raise ValueError("creative proof timecode selected another clip")
    still=t.GrabStill()
    if not still or not album.ExportStills([still],data["output_directory"],"creative-proof","png"):
        raise ValueError("creative proof failed to export native DRX")
finally:
    try:
        if still is not None and not album.DeleteStills([still]):
            raise ValueError("temporary creative proof still cleanup failed")
    finally:
        if not t.SetCurrentTimecode(original) or t.GetCurrentTimecode()!=original:
            raise ValueError("creative proof could not restore the playhead")
result={"item_id":data["item_id"],"output_directory":data["output_directory"],"temporary_still_deleted":True}
''',writes=True,bound=True)
REGISTRY[('capability','analyze_managed_hdr_creative')] = Action(
    frozenset({'cut_ranges','metadata_path'}), _MANAGED_WORK_HEADER+MANAGED_HDR_WORK_STATE+'''
if (not t.GetName().startswith("_mcp_OfficialProbe_RCM_Style_") or p.IsRenderingInProgress()
        or result["settings"] != work_settings or result["custom_settings"] not in ("0", "False", False)):
    raise ValueError("Dolby Vision requires the checked managed creative timeline and settings")
cuts = [[row["id"],row["start"],row["end"]] for row in rows]
if (cuts != json.loads(data["cut_ranges"]) or cuts[0][1] != result["start"] or cuts[-1][2] != result["end"]
        or any(start >= end for _,start,end in cuts)
        or any(left[2] != right[1] for left,right in zip(cuts,cuts[1:]))):
    raise ValueError("Dolby Vision requires the exact contiguous creative cuts")
for clip in clips:
    graph = clip.GetNodeGraph()
    if (not graph or graph.GetNumNodes() != 3
            or [graph.GetNodeLabel(i) for i in (2,3)] != ["HDR Creative Palette","HDR Creative Density"]):
        raise ValueError("Dolby Vision requires the verified creative node structure")
export_type = getattr(resolve, "EXPORT_DOLBY_VISION_VER_4_0", None)
if export_type is None or not callable(getattr(t, "AnalyzeDolbyVision", None)):
    raise ValueError("Dolby Vision 4.0 runtime endpoints unavailable")
if not t.AnalyzeDolbyVision():
    raise ValueError("native Dolby Vision analysis did not succeed")
if not t.Export(data["metadata_path"], export_type):
    raise ValueError("native Dolby Vision metadata export did not succeed")
result = {"working":result,"metadata_path":data["metadata_path"]}
''',writes=True,bound=True)
REGISTRY[('capability','load_managed_hdr_work')] = Action(frozenset({
    'target_project_id','target_project_name','target_timeline_id'}),_MANAGED_WORK_HEADER+'''
if not data["target_project_name"].startswith(work_prefix) or p.IsRenderingInProgress():
    raise ValueError("managed HDR load requires an idle source and the existing isolated work project")
copy = resolve.GetProjectManager().LoadProject(data["target_project_name"])
if not copy or copy.GetUniqueId()!=data["target_project_id"] or copy.GetTimelineCount()>32:
    raise ValueError("managed HDR work project identity changed")
matches = [row for index in range(1,copy.GetTimelineCount()+1)
           for row in [copy.GetTimelineByIndex(index)] if row.GetUniqueId()==data["target_timeline_id"]]
if len(matches)!=1 or not copy.SetCurrentTimeline(matches[0]):
    raise ValueError("managed HDR technical timeline identity changed")
result = {"project_id":copy.GetUniqueId(),"timeline_id":matches[0].GetUniqueId()}
''',writes=True,bound=True)
_RESTORE_PROJECT = REGISTRY[('capability','restore_project')]
REGISTRY[('capability','recover_managed_hdr_parent')] = Action(
    _RESTORE_PROJECT.fields,
    _RESTORE_PROJECT.body.replace(
        'if not p.GetName().startswith("_mcp_OfficialProbe_"):\n    raise ValueError("restore only leaves diagnostic project")',
        '''if (identity["timeline_id"] is not None or p.GetName()!="Untitled Project"
        or p.GetTimelineCount()!=0 or not data["target_project_name"].startswith("_mcp_OpenMontage_")):
    raise ValueError("crash recovery requires the empty new project and exact saved task")
root = p.GetMediaPool().GetRootFolder()
if root.GetClipList() or root.GetSubFolderList() or p.IsRenderingInProgress():
    raise ValueError("startup project is not empty")'''),
    writes=True,bound=True)
REGISTRY[('capability','queue_managed_hdr_review')] = Action(frozenset({
    'output_directory','output_name','range_start','range_end'}), _MANAGED_WORK_HEADER+'''
if (not p.GetName().startswith(work_prefix) or p.IsRenderingInProgress()
        or any(p.GetSetting(key)!=value for key,value in work_settings.items())
        or t.GetStartFrame()!=data["range_start"] or t.GetEndFrame()!=data["range_end"]):
    raise ValueError("PQ review requires the calibrated work project and exact full range")
if not p.SetCurrentRenderFormatAndCodec("mov","ProRes4444XQ"):
    raise ValueError("PQ review ProRes codec rejected")
selected=p.GetCurrentRenderFormatAndCodec()
if selected.get("format")!="mov" or selected.get("codec")!="ProRes4444XQ":
    raise ValueError("PQ review codec did not roundtrip")
if p.GetCurrentRenderMode()!=1:
    p.SetCurrentRenderMode(1)
if p.GetCurrentRenderMode()!=1:
    raise ValueError("PQ review requires single clip render mode")
settings={"TargetDir":data["output_directory"],"CustomName":data["output_name"],"ExportVideo":True,"ExportAudio":False,
          "SelectAllFrames":False,"MarkIn":data["range_start"],"MarkOut":data["range_end"]-1,
          "FormatWidth":1920,"FormatHeight":1080,"FrameRate":float(t.GetSetting("timelineFrameRate"))}
if not p.SetRenderSettings(settings):
    raise ValueError("PQ review render settings failed")
job=p.AddRenderJob()
if not job:
    raise ValueError("PQ review queue insertion failed")
result={"job_id":job,"start_frame":data["range_start"],"end_frame_exclusive":data["range_end"]}
''',writes=True,bound=True)
REGISTRY[('capability','start_managed_hdr_review')] = Action(frozenset({'job_id'}),_MANAGED_WORK_HEADER+'''
if not p.GetName().startswith(work_prefix) or p.IsRenderingInProgress():
    raise ValueError("PQ review start requires the idle work copy")
matches=[row for row in p.GetRenderJobList() or [] if row.get("JobId")==data["job_id"]]
if len(matches)!=1 or p.GetRenderJobStatus(data["job_id"]).get("JobStatus")!="Ready":
    raise ValueError("PQ review job is absent or has already started")
if not p.StartRendering(data["job_id"]):
    raise ValueError("PQ review native start rejected")
result={"job_id":data["job_id"]}
''',writes=True,bound=True)


def compile_action(tool, action, params=None):
    if not isinstance(tool, str) or not isinstance(action, str):
        raise OfficialActionError('official action name must be text')
    spec = REGISTRY.get((tool, action))
    if spec is None:
        raise OfficialActionError('unsupported official action; no legacy fallback')
    if params is None:
        params = {}
    fields = spec.fields | ({'project_id', 'timeline_id'} if spec.bound else set())
    if not isinstance(params, dict) or set(params) != fields:
        raise OfficialActionError('unexpected official action fields')
    for name, value in params.items():
        if name == 'timeline_id' and value is None and action in {
                'source_fixture', 'source_fixture_window', 'restore_project', 'configure_hdr_probe', 'configure_managed_hdr_probe',
                'managed_hdr_probe_settings','recover_managed_hdr_parent'}:
            continue
        if name in {'source_start_frame','range_start','range_end','record_frame'}:
            if type(value) is not int or not 0 <= value <= 10_000_000:
                raise OfficialActionError('invalid sample source frame')
            continue
        limit = 8192 if action == 'analyze_managed_hdr_creative' and name == 'cut_ranges' else 4096
        if not isinstance(value, str) or not value or len(value) > limit or '\x00' in value:
            raise OfficialActionError('invalid official text field')
    if 'track_type' in params and params['track_type'] not in {'video', 'audio', 'subtitle'}:
        raise OfficialActionError('invalid track type')
    if 'name' in params and (not params['name'].startswith('_mcp_OfficialProbe_') or len(params['name']) > 120):
        raise OfficialActionError('diagnostic name outside reserved namespace')
    encoded = json.dumps(params, ensure_ascii=True, allow_nan=False, sort_keys=True)
    script = 'import json\ndata = json.loads(' + repr(encoded) + ')\n' + IDENTITY
    if spec.bound:
        script += GUARD
    if spec.writes and action not in {'project_copy_start', 'restore_project','import_managed_hdr_work','load_managed_hdr_work',
                                     'recover_managed_hdr_parent'}:
        script += '\nif not p.GetName().startswith("_mcp_OfficialProbe_"):\n    raise ValueError("write requires independent diagnostic project")\n'
    script += spec.body
    return spec, script, hashlib.sha256(script.encode('utf-8')).hexdigest()


class OfficialActions:
    def __init__(self, client):
        self.client = client

    async def __call__(self, tool, action, params=None):
        spec, script, _ = compile_action(tool, action, params)
        if spec.writes:
            raise OfficialActionError('write requires execution authority and durable intent')
        return await self.client._fixed_script(script)
