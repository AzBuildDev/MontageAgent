"""Prepare reference color trims through the existing offline Resolve matcher.

Preparation captures the current repaired picture and authors DRX candidates;
it does not apply a grade, change color management, or approve a final film.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scripts.candidate_geometry_plan import write_json
from scripts.direct_v2_resolve import _server_from_config, _tool_json
from scripts.openmontage_preview import capture_frames, capture_job_frames, checked_picture, inspect_live, load_job
from scripts.reference_canvas_layout import detect_frame_canvas_layout


PIPELINE_KEYS = ("colorScienceMode", "colorSpaceTimeline", "colorSpaceOutput",
                 "colorSpaceTimelineGamma", "colorSpaceOutputGamma", "separateColorSpaceAndGamma",
                 "isAutoColorManage", "hdrMasteringOn", "hdrDolbyControlsOn", "hdr10PlusControlsOn")
MATCHING_POLICY = "scene_palette_v2_no_rgb_skin_gate"
UNIFORM_FRAMING = "uniform_16_9"
REFERENCE_FRAMING = "follow_reference"
ANIMATED_REFERENCE_FRAMING = "follow_reference_animation"
POSITION_REFERENCE_FRAMING = "follow_reference_position"
NO_TEXTURE = "none"
SUBTLE_GRAIN = "subtle_grain"
GRAIN_PLUGIN = "com.blackmagicdesign.resolvefx.filmgrain"


def validate_texture_policy(value: str) -> str:
    if value not in (NO_TEXTURE, SUBTLE_GRAIN):
        raise ValueError("reference texture must be none or subtle_grain")
    return value


def texture_node(policy: str) -> dict | None:
    """Reuse the Advanced OFX encoder; never convert the project color pipeline."""
    validate_texture_policy(policy)
    if policy == NO_TEXTURE:
        return None
    # Match the native Film Grain fixture. Writing guessed default/checkbox
    # values produced a valid node with no pixel effect in Resolve 21.
    return {"label": "OpenMontage Subtle Grain", "params": {"space": "drx", "ofx": {
        "pluginId": GRAIN_PLUGIN, "options": {"version": "3.3"},
        "params": {"filmGrainPresets": "GRAIN_PRE_CUSTOM", "GrainStrength": 0.12}}}}


def verify_texture_node(node: dict, policy: str) -> None:
    expected = texture_node(policy)
    tools = node.get("ofxTools", [])
    if (expected is None or len(tools) != 1 or tools[0].get("pluginId") != GRAIN_PLUGIN
            or tools[0].get("enabled") is not True
            or tools[0].get("instanceId") != "OfxImageEffectContextFilter"):
        raise ValueError("texture author did not produce the enabled native Film Grain tool")
    params = tools[0]["params"]
    if any(params.get(key) != value for key, value in expected["params"]["ofx"]["params"].items()):
        raise ValueError("texture author changed the requested Film Grain parameters")
    if params.get("resolvefxVersion") != expected["params"]["ofx"]["options"]["version"]:
        raise ValueError("texture author changed the requested Film Grain version")


def validate_framing_policy(value: str) -> str:
    if value not in (UNIFORM_FRAMING, REFERENCE_FRAMING, ANIMATED_REFERENCE_FRAMING, POSITION_REFERENCE_FRAMING):
        raise ValueError("reference framing must be uniform_16_9, follow_reference, follow_reference_animation or follow_reference_position")
    return value


def verify_uniform_picture(frames: list[dict]) -> None:
    """Keep a full 16:9 picture; never silently erase existing clip effects."""
    from PIL import Image
    for frame in frames:
        path = Path(frame["path"])
        with Image.open(path) as picture:
            width, height = picture.size
        if width * 9 != height * 16 or detect_frame_canvas_layout(path) != "full_frame":
            raise ValueError("统一16:9需要满幅16:9原工作画面；请回到未添加窗口版式的原任务，不覆盖既有裁切或合成")


def supported_pipeline(settings: dict, timeline_settings: dict) -> dict:
    """No cross-IDT/HDR matching or implicit change to a project pipeline."""
    projection = {key: settings.get(key) for key in PIPELINE_KEYS}
    projection["timeline_settings"] = timeline_settings
    if (projection["colorScienceMode"] != "davinciYRGB"
            or projection["colorSpaceTimeline"] not in {"Rec.709 (Scene)", "Rec.709 Gamma 2.4"}
            or projection["colorSpaceOutput"] not in {"Rec.709 (Scene)", "Rec.709 Gamma 2.4"}
            or any(str(projection[key]).lower() not in {"0", "false"}
                   for key in ("hdrMasteringOn", "hdrDolbyControlsOn", "hdr10PlusControlsOn", "separateColorSpaceAndGamma"))
            or str(projection["isAutoColorManage"]).lower() not in {"0", "false"}
            or str(timeline_settings.get("useCustomSettings")).lower() not in {"0", "false"}):
        raise ValueError("参考颜色匹配目前需要继承项目设置的 SDR DaVinci YRGB/Rec.709 时间线；不改变 HDR、ACES 或色彩管理")
    return projection


def reference_inputs(workspace: Path, plan: dict) -> tuple[dict, dict]:
    from scripts.macos_app_bridge import _openmontage_reference_context, _safe_json_file
    binding = plan.get("reference_style_binding")
    if not binding:
        raise ValueError("此任务没有已绑定的参考片；不能把普通剪辑标记为参考风格复刻")
    if _openmontage_reference_context(binding, workspace)["reference_binding"] != binding:
        raise ValueError("reference style binding changed")
    mechanical = _safe_json_file(binding["mechanical_analysis_path"], workspace, "reference mechanical")[1]
    review = _safe_json_file(binding["reference_frame_review_path"], workspace, "reference review")[1]
    if len(mechanical["detected_shots"]) != len(plan["shots"]):
        raise ValueError("reference style must pair every replacement with its ordered reference shot")
    return mechanical, review


def reference_color(mechanical: dict) -> dict:
    """Extracted HDR frames are not assumed to have been display-tone-mapped."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=color_space,color_transfer,color_primaries", "-of", "json", mechanical["reference_file"]["absolute_path"]],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
    streams = json.loads(probe.stdout)["streams"]
    if len(streams) != 1 or any(streams[0].get(key) != "bt709" for key in ("color_space", "color_transfer", "color_primaries")):
        raise ValueError("参考颜色匹配需要明确标记为 SDR BT.709 的参考；未验证的 HDR/HLG 帧不能直接作为颜色目标")
    return streams[0]


def style_pairs(workspace: Path, mechanical: dict, review: dict, frames: list[dict], *,
                candidates: list[dict] | None = None, curves: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    if candidates is not None:
        from scripts.openmontage_retime_style import style_sample_times
        if (len(candidates) != len(mechanical['detected_shots']) or
                [(row['cut_index'], row['record_frame']) for row in frames] != style_sample_times(candidates, curves or [])):
            raise ValueError('reference style must retain every current speed-boundary and ordinary sample')
    pairs, skipped = [], []
    for index, (shot, visual) in enumerate(zip(mechanical["detected_shots"], review["shots"]), 1):
        if visual["shot_id"] != shot["id"]:
            raise ValueError("reference shot order changed")
        temporal = shot["frames"]
        reference = Path(temporal[len(temporal) // 2]["absolute_path"])
        targets = [frame for frame in frames if frame["cut_index"] == index]
        if candidates is None and len(targets) != 3:
            raise ValueError("color preparation needs three fresh repaired frames per cut")
        if candidates is None:
            middle = targets[1]
        else:
            midpoint = candidates[index - 1]['frames'][1]['record_frame']
            middle, = [row for row in targets if row['record_frame'] == midpoint]
        target = Path(middle["path"])
        for image in (reference, target):
            if image.is_symlink() or not image.is_file() or not image.resolve().is_relative_to(workspace):
                raise ValueError("style frame is missing or outside the workspace")
        row = {"id": f"cut-{index}", "cut_index": index, "reference_shot_id": shot["id"],
            "reference": str(reference), "png": str(target), "record_frame": middle["record_frame"],
            "reference_observation": visual["frame_reads"][len(visual["frame_reads"]) // 2]["observation"],
            "reference_lighting": visual["lighting"]}
        layout = detect_frame_canvas_layout(reference)
        target_layout = detect_frame_canvas_layout(target)
        if layout != "full_frame" or target_layout != "full_frame":
            skipped.append({**row, "reason": "matte or unknown canvas: no whole-frame color trim",
                "reference_canvas": layout, "target_canvas": target_layout})
        else:
            pairs.append(row)
    if candidates is None and len(frames) != len(mechanical["detected_shots"]) * 3:
        raise ValueError("style frames contain incomplete or extra cuts")
    return pairs, skipped


def style_state(job: Path, approved_sha: str) -> dict:
    state = {"style_status": None, "style_receipt_path": None,
             "style_ready_count": None, "style_total_count": None,
             "style_layout_count": None, "style_layout_status": None, "style_framing_policy": None,
             "style_texture_policy": None, "style_texture_count": None}
    pointer = job / "style-current.json"
    if not pointer.exists():
        return state
    value = json.loads(pointer.read_text(encoding="utf-8"))
    path = Path(value["receipt_path"])
    if (pointer.is_symlink() or path.is_symlink() or path.parent.is_symlink()
            or path.name != "operation.json" or path.parent.parent.resolve() != job
            or not path.parent.name.startswith("style-") or value["job_id"] != job.name
            or value["plan_sha256"] != approved_sha or json.loads(path.read_text(encoding="utf-8")) != value):
        raise ValueError("style receipt does not belong to this job")
    state.update(style_status=value["status"], style_receipt_path=str(path),
                 style_ready_count=len(value.get("grades", [])), style_total_count=value["shot_count"],
                 style_matching_policy=value.get("matching_policy"),
                 style_framing_policy=value.get("framing_policy", REFERENCE_FRAMING),
                 style_texture_policy=value.get("texture_policy", NO_TEXTURE),
                 style_texture_count=len(value.get("texture_preparation", {}).get("cut_indices", [])),
                 style_layout_count=len(value.get("layout_preparation", {}).get("layouts", [])),
                 style_layout_status=value.get("layout_preparation", {}).get("status"))
    return state


def execution_state(job: Path, approved_sha: str) -> dict:
    state = {"style_execution_status": None, "style_execution_receipt_path": None,
             "styled_job_id": None, "style_comparison_frames": []}
    path = job / "style-execution-current.json"
    if not path.exists():
        return state
    value = json.loads(path.read_text(encoding="utf-8"))
    if path.is_symlink() or value["job_id"] != job.name or value["plan_sha256"] != approved_sha:
        raise ValueError("style execution belongs to another job")
    state.update(style_execution_status=value["status"], styled_job_id=value.get("styled_job_id"),
                 style_execution_receipt_path=value["receipt_path"])
    if value["status"] == "styled_variant_pending_review":
        child = job.parent / value["styled_job_id"]
        if child.parent != job.parent or not child.name.startswith("openmontage-app-"):
            raise ValueError("style child is outside generated jobs")
        rejection = rejected_style(child, approved_sha)
        if rejection is not None:
            state["style_execution_status"] = "style_rejected"
            # A rejected preparation must be replaced, not reapplied unchanged.
            prepared = json.loads((job / "style-current.json").read_text(encoding="utf-8"))
            if prepared["receipt_path"] == value["prepared_receipt_path"]:
                state["style_reprepare_required"] = True
        else:
            from scripts.openmontage_preview import final_state
            if final_state(child, approved_sha)["final_status"] == "completed":
                state["style_execution_status"] = "style_completed"
                prepared = json.loads((job / "style-current.json").read_text(encoding="utf-8"))
                state["style_reprepare_required"] = prepared["receipt_path"] == value["prepared_receipt_path"]
    return state


def rejected_style(job: Path, approved_sha: str) -> dict | None:
    path = job / "style-review-current.json"
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    operation = json.loads((job / "style-variant-operation.json").read_text(encoding="utf-8"))
    if (path.is_symlink() or value["job_id"] != job.name or value["plan_sha256"] != approved_sha
            or value["status"] != "style_rejected"
            or operation["styled_job_id"] != job.name or operation["plan_sha256"] != approved_sha
            or operation["status"] != "styled_variant_pending_review"
            or value["operation_receipt_path"] != operation["receipt_path"]):
        raise ValueError("style rejection does not identify this applied variant")
    return value


def reject_style(workspace: Path, plan_path: str, approved_sha: str, observation: str) -> dict:
    job, _, receipt = load_job(workspace, plan_path, approved_sha)
    if (not receipt.get("style_variant") or checked_picture(job, receipt) is not None
            or (job / "final-current.json").exists()):
        raise ValueError("reject only an unaccepted styled variant before final export")
    if not isinstance(observation, str) or len(observation.strip()) < 10:
        raise ValueError("describe the actual visible color problem")
    if rejected_style(job, approved_sha) is not None:
        raise ValueError("style rejection is already recorded")
    frames = comparison_state(job, receipt, approved_sha)["style_comparison_frames"]
    operation_path = receipt["style_variant"]["operation_receipt_path"]
    result = {"job_id": job.name, "plan_sha256": approved_sha, "status": "style_rejected",
        "operation_receipt_path": operation_path, "observation": observation.strip(),
        "reviewed_comparison_frames": frames,
        "grade_applied": json.loads(Path(operation_path).read_text(encoding="utf-8"))["grade_applied"],
        "visual_style_verified": False, "final_film": False}
    write_json(job / "style-review-current.json", result)
    return result


def grade_content(parsed: dict) -> list[dict]:
    """Ignore cosmetic labels/layout/IDs; retain the actual grading content.

    The existing merger names an unlabeled base node 'Existing Node N'. That
    label is not a grade value; corrector enablement/parameters remain exact.
    """
    keys = ("enabled", "keyframed", "correctors", "params", "customCurves",
            "hslCurves", "powerWindow", "qualifier", "ofxTools")
    return [{key: node.get(key) for key in keys} for node in parsed["nodes"]]


IDENTITY_MATRIX = [1, 0, 0, 0, 1, 0, 0, 0, 1]
# Resolve 21 adds these exact identity matrix records on DRX re-export, even to
# an empty original node. No other qualifier/window/long-tail record is ignored.
NATIVE_IDENTITY_PARAMETERS = {2284847153, 2289041438, 2286944272, 2293235730, 2295332884, 2297430029}


def native_grade_content(parsed: dict) -> list[dict]:
    rows = copy.deepcopy(grade_content(parsed))
    def is_identity(value):
        if isinstance(value, list):
            return value == IDENTITY_MATRIX
        if isinstance(value, dict) and set(value) == {"F10", "_fields"}:
            matrix = value["F10"]
            return (isinstance(matrix, dict) and set(matrix) == {"_fields", *(f"F{i}" for i in range(1, 10))}
                    and [matrix[f"F{i}"] for i in range(1, 10)] == IDENTITY_MATRIX)
        return False
    for row in rows:
        for key in ("softMatrix", "polygonMatrix", "gradientMatrix"):
            if row["params"].get(key) == IDENTITY_MATRIX:
                row["params"].pop(key)
        correctors = []
        for corrector in row["correctors"] or []:
            original_parameters = corrector["parameters"]
            parameters = [param for param in original_parameters if not (
                corrector.get("enabled") is True and param["id"] in NATIVE_IDENTITY_PARAMETERS and is_identity(param["value"]))]
            # Retain existing empty correctors; drop only records made empty by
            # removal of the observed neutral defaults, not disabled effects.
            if not original_parameters or parameters:
                corrector["parameters"] = parameters
                correctors.append(corrector)
        row["correctors"] = correctors
    return rows


# Resolve 21's measured 4096x2160 -> 1920x1080 natural-SDR roundtrip.
# Both the complete original wire containers and their ordered fields are
# registered; no window/sizing container or unknown parameter is ignored.
DCI_DEFAULT_MATRIX = [1, 0, 0, 0, .9375, 0, 0, 0, 1]
_DCI_CORRECTOR_WIRE = (
    'fea73a42be5e906af5ebed08142a57782381527f23ec343bf8975e1b0c3abfb7',
    '7b5ce56711b065c85dd97a479243ca079e46b73158a51a5d6a52352792caa37d',
    '7a5461d9269859942281b82139e62c9157657c7031718da2325a78f0d1bcaf28',
)
_DCI_CORRECTOR_FIELDS = (
    '08253f2f45d9480cf380285cd56c62754298c26a1f8c1e0a7ab7a0bcce6ff61b',
    '424a161e55eae26e87ba04c1b3fff5c0b61439f3254def83c8abd88f802bea0e',
    'd1286a346a393016d62bf0b3c37dd51cc1893169195c80487245d62a9e9cec50',
)
_DCI_PARAMETER_TYPES = {
    2284847153: (2, 'Qualifier', 'unknown_2284847153'),
    2289041438: (3, 'WindowSoftness', 'window.softMatrix'),
    2286944272: (4, 'PowerWindow', 'window.trackingBlob'),
    2293235730: (5, 'LumMix', 'unknown_2293235730'),
    2295332884: (6, 'Offset', 'polygonShape.matrix'),
    2297430029: (18, 'Curves', 'gradientWindow.matrix'),
}


def _native_buffer(value):
    if (not isinstance(value, dict) or set(value) != {'type', 'data'}
            or value['type'] != 'Buffer' or not isinstance(value['data'], list)
            or len(value['data']) > 4096
            or any(type(b) is not int or not 0 <= b <= 255 for b in value['data'])):
        raise ValueError('native default wire buffer is unverified')
    return bytes(value['data'])


def _native_fields_sha(value):
    fields = value.get('_fields') if isinstance(value, dict) else None
    if not isinstance(fields, list) or not fields or len(fields) > 32:
        raise ValueError('native default field list is unverified')
    rows = []
    for field in fields:
        if (not isinstance(field, dict) or not {'fieldNum', 'wireType', 'rawValue', 'pos'} <= set(field)
                or not set(field) <= {'fieldNum', 'wireType', 'rawValue', 'value', 'pos'}
                or any(type(field[k]) is not int for k in ('fieldNum', 'wireType', 'pos'))
                or not 1 <= field['fieldNum'] < 2**29 or not 0 <= field['pos'] < 16 * 1024 * 1024):
            raise ValueError('native default wire field is unverified')
        raw = field['rawValue']
        if field['wireType'] == 2:
            raw = _native_buffer(raw).hex()
        elif field['wireType'] not in (0, 5) or type(raw) is not int:
            raise ValueError('native default scalar field is unverified')
        rows.append([field['fieldNum'], field['wireType'], raw])
    return hashlib.sha256(json.dumps(rows, separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def _native_field_buffer(parent, number):
    fields = parent.get('_fields') if isinstance(parent, dict) else None
    if (not isinstance(fields, list) or any(not isinstance(f, dict) or type(f.get('fieldNum')) is not int
                                            or type(f.get('wireType')) is not int for f in fields)):
        raise ValueError('native default parent field is unverified')
    matches = [f for f in fields if f.get('fieldNum') == number]
    if len(matches) != 1 or matches[0].get('wireType') != 2:
        raise ValueError('native default field must occur exactly once')
    return _native_buffer(matches[0].get('rawValue'))


def _is_dci_matrix(value):
    if not isinstance(value, dict) or set(value) != {'F10', '_fields'}:
        return False
    matrix = value['F10']
    if (not isinstance(matrix, dict) or set(matrix) != {'_fields', *(f'F{i}' for i in range(1, 10))}
            or any(type(matrix[f'F{i}']) not in (int, float) for i in range(1, 10))
            or [matrix[f'F{i}'] for i in range(1, 10)] != DCI_DEFAULT_MATRIX):
        return False
    outer, cells = value['_fields'], matrix['_fields']
    if (not isinstance(outer, list) or len(outer) != 1
            or not isinstance(outer[0], dict)
            or set(outer[0]) != {'fieldNum', 'wireType', 'pos', 'rawValue', 'value'}
            or any(type(outer[0].get(k)) is not int for k in ('fieldNum', 'wireType', 'pos'))
            or outer[0]['pos'] != 0
            or outer[0].get('fieldNum') != 10 or outer[0].get('wireType') != 2
            or outer[0].get('value') != matrix or not isinstance(cells, list) or len(cells) != 9):
        return False
    if hashlib.sha256(_native_buffer(outer[0].get('rawValue'))).hexdigest() != '4f405c2132ee133171767809cc7bf0074f14e4e51d7b7c3b395a3aab1ca618d9':
        return False
    bits = [1065353216, 0, 0, 0, 1064304640, 0, 0, 0, 1065353216]
    return all(isinstance(f, dict) and set(f) == {'fieldNum', 'wireType', 'pos', 'rawValue', 'value'}
               and all(type(f[k]) is int for k in ('fieldNum', 'wireType', 'pos'))
               and f['fieldNum'] == i + 1 and f['wireType'] == 5 and f['pos'] == i * 5
               and type(f['rawValue']) is int and f['rawValue'] == bits[i]
               and type(f['value']) in (int, float) and f['value'] == DCI_DEFAULT_MATRIX[i]
               for i, f in enumerate(cells))


def dci_native_grade_content(parsed: dict, basis: dict) -> list[dict]:
    """Normalize only the two fully registered, measured DCI native exports.

    This source-only helper deliberately rejects other captures, including
    changed identities or bookkeeping. Its two complete parsed registrations
    come from DRX SHA256 8cb779ec223bcccfba1fcfa1ee139b021a1f216f7714de2b570a03c63f3e2b0a
    and e335a14e771832939db015e2788e55b6f4599e256184862789c63c44238c773b.
    They bind the complete parsed object, including its retained wire fields,
    projections, graph and sizing. The caller must independently bind the
    original DRX file bytes: the parser does not expose every XML byte.
    Future production integration requires a separately reviewed provenance
    and identity-normalization contract. A .9375 matrix alone is never proof.
    """
    if (type(basis) is not dict or set(basis) != {'source_resolution', 'timeline_dimensions'}
            or type(basis['source_resolution']) is not str or basis['source_resolution'] != '4096x2160'
            or type(basis['timeline_dimensions']) is not list
            or basis['timeline_dimensions'] != [1920, 1080]
            or any(type(v) is not int for v in basis['timeline_dimensions'])):
        raise ValueError('DCI native default source/timeline basis is unverified')
    # The JSON codec duplicates convenience projections and _fields subtrees.
    # Validate both instead of trusting one copy or coercing tuple/bool metadata.
    remaining = 2_000_000
    def strict_json(value, depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 48:
            raise ValueError('DCI parsed evidence exceeds its structural bound')
        kind = type(value)
        if value is None or kind in (bool, int):
            return
        if kind is float:
            if not math.isfinite(value):
                raise ValueError('DCI parsed evidence contains a nonfinite number')
            return
        if kind is str:
            if len(value) > 1_048_576:
                raise ValueError('DCI parsed evidence contains an oversized string')
            return
        if kind is list:
            for child in value:
                strict_json(child, depth + 1)
            return
        if kind is dict and all(type(key) is str for key in value):
            for child in value.values():
                strict_json(child, depth + 1)
            return
        raise ValueError('DCI parsed evidence is not an exact JSON value')
    if type(parsed) is not dict:
        raise ValueError('DCI native parsed evidence must be an object')
    strict_json(parsed)
    try:
        encoded = json.dumps(parsed, sort_keys=True, separators=(',', ':'),
                             ensure_ascii=True, allow_nan=False).encode('ascii')
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError('DCI native parsed evidence is not canonical') from error
    if len(encoded) > 16 * 1024 * 1024 or hashlib.sha256(encoded).hexdigest() not in {
        '339792ccefbf09b587ffe5d550a9b966ece9ce103995ae28cc2f200575369050',
        '0045db1aba5f83dc941ca28bb7767e6ab0d5d5a7e006eda6caf6801259616590',
    }:
        raise ValueError('DCI native export is outside the complete measured registrations')
    # Both registered exports have the same three decoded nodes. The exact
    # raw graph above also proves the array projections used by three IDs;
    # the other three values retain the codec's {_fields, F10} representation.
    rows = copy.deepcopy(grade_content(parsed))
    for row in rows:
        for key in ('softMatrix', 'polygonMatrix', 'gradientMatrix'):
            row['params'].pop(key)
        correctors = []
        for corrector in row['correctors']:
            parameters = [parameter for parameter in corrector['parameters']
                          if parameter['id'] not in NATIVE_IDENTITY_PARAMETERS]
            if not corrector['parameters'] or parameters:
                corrector['parameters'] = parameters
                correctors.append(corrector)
        row['correctors'] = correctors
    return rows


def trim_node(parsed: dict, label: str) -> dict:
    if len(parsed["nodes"]) != 1 or parsed["nodes"][0].get("keyframed"):
        raise ValueError("reference trim must be one static calibrated node")
    params = parsed["nodes"][0]["params"]
    gain, offset = params["gain"], params["offset"]
    for key, bounds in (("gain", (0.89999, 1.10001)), ("offset", (-0.07501, 0.07501))):
        for value in params[key].values():
            if isinstance(value, bool) or not math.isfinite(value) or not bounds[0] <= value <= bounds[1]:
                raise ValueError("reference trim exceeds its calibrated limits")
    # Only the matcher's calibrated controls; never encode its decoded defaults,
    # qualifier/OFX or saturation (the parser's saturation is in panel units).
    return {"label": label, "params": {"space": "drx", "gain": gain, "offset": offset}}


async def read_pipeline(call) -> dict:
    settings = (await call("project_manager", "project_settings_snapshot"))["settings"]
    custom = (await call("timeline", "get_setting", {"name": "useCustomSettings"}))["settings"]
    return supported_pipeline(settings, {"useCustomSettings": custom})


async def read_grades(call, candidates: list[dict]) -> list[dict]:
    rows = []
    for index, candidate in enumerate(candidates):
        graph = await call("timeline_item_color", "grade_boundary_report", {
            "track_type": "video", "track_index": 1, "item_index": candidate.get("item_index", index), "max_nodes": 64})
        if graph["item"]["id"] != candidate["timeline_item_id"]:
            raise ValueError("grade locator changed")
        rows.append(graph)
    return rows


def style_tool_json(result, tool: str, action: str) -> dict:
    # The Pro confirmation response intentionally contains an error. Preserve
    # only this specific pending gate; all other MCP failures stay failures.
    blocks = [block.text for block in result.content if block.type == "text"]
    if tool == "timeline_item_color" and action == "safe_apply_drx" and len(blocks) == 1:
        value = json.loads(blocks[0])
        if (value.get("status") == "confirmation_required"
                and isinstance(value.get("error"), dict) and value["error"].get("code") == "CONFIRMATION_REQUIRED"
                and value["error"].get("category") == "pending_user_decision"
                and isinstance(value.get("confirm_token"), str) and value["confirm_token"]):
            return value
    return _tool_json(result)


async def export_clip_grade(call, advanced, candidate: dict, folder: Path, fps: float) -> tuple[Path, dict]:
    folder.mkdir()
    frame = candidate["frames"][1]["record_frame"]
    nominal = round(fps)
    seconds, ff = divmod(frame, nominal)
    minutes, ss = divmod(seconds, 60)
    hh, mm = divmod(minutes, 60)
    if not (await call("timeline_markers", "set_current_timecode", {"timecode": f"{hh:02}:{mm:02}:{ss:02}:{ff:02}"}))["success"]:
        raise ValueError("could not select grade export frame")
    if (await call("timeline_markers", "get_current_video_item"))["id"] != candidate["timeline_item_id"]:
        raise ValueError("gallery grade export points to another clip")
    exported = await call("gallery_stills", "grab_and_export", {
        "folder_path": str(folder), "prefix": "OriginalGrade", "format": "png", "cleanup": False,
        "delete_after": True})
    paths = [Path(row["path"]) for row in exported["files"] if row["path"].endswith(".drx")]
    if len(paths) != 1 or paths[0].parent != folder or paths[0].is_symlink() or not paths[0].is_file():
        raise ValueError("original grade export did not create exactly one local DRX")
    parsed = await advanced("parse", {"drxPath": str(paths[0])})
    if not parsed.get("nodes"):
        raise ValueError("original grade export is empty")
    return paths[0], parsed


async def execute_style(call, advanced, workspace: Path, job: Path, plan: dict, receipt: dict,
                        approved_sha: str, prepared_path: str, *, new_variant_after_failure: bool = False,
                        new_variant_after_completion: bool = False) -> dict:
    """One explicit mutation attempt, on a new duplicate and a new App job only."""
    from scripts.openmontage_audio import audio_tracks, source_snapshot
    prepared_state = style_state(job, approved_sha)
    previous_execution = execution_state(job, approved_sha)
    previous_status = previous_execution["style_execution_status"]
    if not isinstance(new_variant_after_failure, bool) or (new_variant_after_failure and previous_status not in {"failed_requires_inspection", "style_rejected"}):
        raise ValueError("a new failure-recovery variant requires an explicit failed attempt")
    if (not isinstance(new_variant_after_completion, bool)
            or (new_variant_after_completion and (new_variant_after_failure or previous_status != "style_completed"))):
        raise ValueError("a new completed-style revision requires an explicitly completed child")
    if (prepared_state["style_status"] != "style_prepared_pending_execution"
            or prepared_state["style_receipt_path"] != prepared_path
            or (previous_status is not None and not (new_variant_after_failure or new_variant_after_completion))
            or receipt.get("style_variant")):
        raise ValueError("style execution requires the current unapplied preparation and no previous mutation attempt")
    prepared = json.loads(Path(prepared_path).read_text(encoding="utf-8"))
    if prepared.get("layout_preparation", {}).get("status") == "prepared_pending_bridge_validation":
        raise ValueError("参考布局仍待 Fusion 桥接验证；不能把离线方案当成已验证的时间线效果")
    if (prepared.get("matching_policy") != MATCHING_POLICY
            or previous_execution.get("style_reprepare_required")):
        raise ValueError("prepare a fresh scene-palette/reference-layout correction; do not replay the prior scheme")
    if checked_picture(job, receipt) is None:
        raise ValueError("finish picture checks before applying style")
    mechanical, _ = reference_inputs(workspace, plan)
    before = await inspect_live(call, receipt)
    if (before != (prepared["review_timeline"], prepared["review_candidates"], prepared["review_geometry"])
            or await read_pipeline(call) != prepared["pipeline"]):
        raise ValueError("prepared style picture or pipeline changed")
    before_grades = await read_grades(call, before[1])
    if [row["item"] for row in before_grades] != [row["item"] for row in prepared["before_grades"]]:
        raise ValueError("existing grade changed after preparation")
    if any(track["items"] for track in await audio_tracks(call)):
        raise ValueError("先创建参考调色副本，再为新副本导入配乐；不丢弃或重复导入已有音轨")
    if ";" in before[0].get("start_timecode", ""):
        raise ValueError("drop-frame grade export is not supported by this variant workflow")
    from scripts.openmontage_reference_layout import LAYOUT_POLICY, LAYOUT_READY, project_layout, apply_layouts
    from scripts.openmontage_reference_animation import (
        ANIMATION_POLICY, MIXED_LAYOUT_POLICY, apply_animated_layouts, measured_scaling_samples,
    )
    from scripts.openmontage_reference_position import (
        MIXED_POSITION_LAYOUT_POLICY, POSITION_POLICY, apply_position_layouts, measured_position_samples,
    )
    from scripts.reference_canvas_layout import measure_reference_canvas_layout
    from PIL import Image
    preparation = prepared.get("layout_preparation", {})
    layouts = preparation.get("layouts", [])
    framing_policy = validate_framing_policy(prepared.get("framing_policy", REFERENCE_FRAMING))
    if framing_policy == UNIFORM_FRAMING:
        if layouts:
            raise ValueError("uniform_16_9 preparation cannot apply reference inset layouts")
        verify_uniform_picture(prepared["frames"])
    if receipt.get('retime_variant') and layouts:
        raise ValueError('native reference inset layouts need a separately bound speed-layer recipe')
    layout_indices = [row["cut_index"] for row in layouts]
    grade_indices = [int(row["id"].removeprefix("cut-")) for row in prepared["grades"]]
    valid_indices = set(range(1, len(before[1]) + 1))
    texture_policy = validate_texture_policy(prepared.get("texture_policy", NO_TEXTURE))
    texture = prepared.get("texture_preparation", {})
    texture_indices = sorted(valid_indices) if texture_policy != NO_TEXTURE else []
    if texture_policy != NO_TEXTURE and (texture.get("cut_indices") != texture_indices
            or texture.get("node") != texture_node(texture_policy)):
        raise ValueError("prepare a fresh exact texture recipe for every replacement cut")
    if (not (layouts or grade_indices or texture_indices) or len(set(layout_indices)) != len(layout_indices)
            or len(set(grade_indices)) != len(grade_indices)
            or not set(layout_indices + grade_indices) <= valid_indices
            or set(layout_indices) & set(grade_indices)):
        raise ValueError("style requires disjoint, exact color/layout cut bindings")
    expected_layout_policy = {
        ANIMATED_REFERENCE_FRAMING: MIXED_LAYOUT_POLICY,
        POSITION_REFERENCE_FRAMING: MIXED_POSITION_LAYOUT_POLICY,
    }.get(framing_policy, LAYOUT_POLICY)
    if layouts and (preparation.get("policy") != expected_layout_policy or preparation.get("status") != LAYOUT_READY):
        raise ValueError("prepare a fresh native inset recipe")
    for row in layouts:
        index = row["cut_index"]
        refs = [Path(frame["absolute_path"]) for frame in mechanical["detected_shots"][index - 1]["frames"]]
        target = next(Path(frame["path"]) for frame in prepared["frames"] if frame["cut_index"] == index)
        shot = mechanical["detected_shots"][index - 1]
        with Image.open(target) as picture:
            if 'position_policy' in row:
                if (framing_policy != POSITION_REFERENCE_FRAMING or row['position_policy'] != POSITION_POLICY
                        or row['reference_shot'] != shot or row['samples'] != measured_position_samples(shot)
                        or row['output_size'] != list(picture.size)):
                    raise ValueError("measured position changed after preparation")
            elif 'animation_policy' in row:
                if (framing_policy != ANIMATED_REFERENCE_FRAMING or row['animation_policy'] != ANIMATION_POLICY
                        or row['reference_shot'] != shot or row['samples'] != measured_scaling_samples(shot)
                        or row['output_size'] != list(picture.size)):
                    raise ValueError("measured animation changed after preparation")
            else:
                measured = measure_reference_canvas_layout(refs)
                projected = project_layout(measured, picture.size) if measured else None
                if measured != row["measured"] or projected != row["projected"]:
                    raise ValueError("measured inset changed after preparation")
        if row["reference_frames"] != [str(path) for path in refs]:
            raise ValueError("reference layout frame bindings changed after preparation")
        transform, crop = before[2][index - 1]["transform"], before[2][index - 1]["crop"]
        if (any(transform.get(key) != value for key, value in {"RotationAngle": 0, "FlipX": False, "FlipY": False,
                "ZoomX": 1, "ZoomY": 1, "Pan": 0, "Tilt": 0}.items()) or any(crop.values())):
            raise ValueError("inset needs a neutral repaired Edit transform; existing framing is not overwritten")
        locator = {"track_type": "video", "track_index": 1, "item_index": index - 1}
        if (await call("timeline_item_fusion", "get_comp_count", locator))["count"] != 0:
            raise ValueError("existing Fusion composition is never overwritten")
    original = await source_snapshot(call, receipt)
    new_job = workspace / "work" / ("openmontage-app-" + uuid.uuid4().hex)
    new_job.mkdir()
    operation_path = new_job / "style-variant-operation.json"
    result = {"job_id": job.name, "plan_sha256": approved_sha, "status": "started",
        "styled_job_id": new_job.name, "styled_plan_path": str(new_job / "assembly-plan.json"),
        "receipt_path": str(operation_path), "prepared_receipt_path": prepared_path,
        "previous_failed_receipt_path": previous_execution["style_execution_receipt_path"] if new_variant_after_failure else None,
        "previous_completed_receipt_path": previous_execution["style_execution_receipt_path"] if new_variant_after_completion else None,
        "grade_applied": False, "layout_applied": False, "visual_style_verified": False,
        "final_film": False, "applied": [], "applied_layouts": [], "framing_policy": framing_policy,
        "texture_policy": texture_policy, "texture_applied": False}
    def save():
        write_json(operation_path, result)
        write_json(job / "style-execution-current.json", result)
    save()
    page = (await call("resolve_control", "get_page"))["page"]
    try:
        backup = new_job / "BeforeReferenceStyle.drp"
        await call("project_manager", "export_project", {"name": receipt["project"]["name"],
            "path": str(backup), "with_stills_and_luts": True})
        if not backup.is_file() or backup.stat().st_size == 0:
            raise ValueError("pre-style project backup failed")
        result["project_backup"] = str(backup)
        await call("resolve_control", "open_page", {"page": "color"})
        originals = []
        for index, candidate in enumerate(before[1], 1):
            base, parsed = await export_clip_grade(call, advanced, candidate, new_job / f"original-grade-{index}", receipt["timeline_fps"])
            originals.append((base, parsed))
        result["original_grade_paths"] = [str(base) for base, _ in originals]
        parent_speed_baseline = None
        if receipt.get('retime_variant'):
            from scripts.openmontage_retime_job import read_video_probes, verify_variant_live
            probes, parent_geometry = await read_video_probes(call)
            if parent_geometry != before[2]:
                raise ValueError('speed parent geometry changed before style duplication')
            media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
            parent_speed_baseline = new_job / 'ParentSpeedReferenceStyle.drp'
            parent_speed_bound = await verify_variant_live(call, workspace, receipt, before[0], probes, media, parent_speed_baseline)
            result.update(parent_retime_native_readback_path=str(parent_speed_baseline),
                parent_retime_native_readback_entry=parent_speed_bound['entry'])
            save()
        # Revalidate the source before the first persistent timeline mutation.
        if await inspect_live(call, receipt) != before or await read_pipeline(call) != prepared["pipeline"]:
            raise ValueError("source picture or pipeline changed before duplication")
        name = "OpenMontage Reference Style " + new_job.name[-12:]
        await call("timeline", "duplicate", {"name": name})
        rows = (await call("timeline", "list"))["timelines"]
        duplicate = [row for row in rows if row["name"] == name]
        if len(duplicate) != 1 or duplicate[0]["id"] == before[0]["id"]:
            raise ValueError("style duplicate could not be identified")
        await call("timeline", "set_current", {"index": duplicate[0]["index"]})
        variant = copy.deepcopy(receipt)
        for key in ("picture_check_receipt", "picture_preview", "project_export"):
            variant.pop(key, None)
        source = [row for row in rows if row["id"] == before[0]["id"]]
        if len(source) != 1:
            raise ValueError("original assembly disappeared")
        variant.update(source_timeline=source[0], working_timeline=duplicate[0],
            timeline_items=(await call("timeline", "get_items", {"track_type": "video", "index": 1}))["items"],
            style_variant={"parent_job_id": job.name, "prepared_receipt_path": prepared_path,
                           "operation_receipt_path": str(operation_path), "pipeline": prepared["pipeline"],
                           "framing_policy": framing_policy, "texture_policy": texture_policy,
                           "texture_count": len(texture_indices)}, project_export=str(backup))
        if receipt.get('retime_variant'):
            from scripts.openmontage_retime_style import rebound_style_retime
            variant['retime_variant'] = rebound_style_retime(receipt['retime_variant'],
                receipt['timeline_items'], variant['timeline_items'], job.name, operation_path)
            # A music-revision parent may retain a pre-removal audio baseline.
            # Bind the full actual, verified silent parent, not a music waiver.
            variant['retime_variant'].update(native_readback_path=str(parent_speed_baseline),
                native_readback_entry=parent_speed_bound['entry'])
        live, candidates, geometry = await inspect_live(call, variant)
        if geometry != before[2] or any(track["items"] for track in await audio_tracks(call)):
            raise ValueError("duplicate did not preserve repaired silent picture")
        speed_before = None
        if receipt.get('retime_variant'):
            from scripts.openmontage_retime_job import read_video_probes, verify_variant_live
            probes, _ = await read_video_probes(call)
            media = (await call('media_pool', 'phase18a_inventory_snapshot'))['clips']
            speed_before = new_job / 'BeforeSpeedReferenceStyle.drp'
            speed_bound = await verify_variant_live(call, workspace, variant, live, probes, media, speed_before)
            result['retime_before_entry'] = speed_bound['entry']
            result['retime_before_path'] = str(speed_before)
            save()
        grades = {int(row["id"].removeprefix("cut-")): row for row in prepared["grades"]}
        if len(grades) != len(prepared["grades"]) or not set(grades) <= set(range(1, len(candidates) + 1)):
            raise ValueError("prepared grades have invalid cut bindings")
        merged_dir = new_job / "merged-grades"
        merged_dir.mkdir()
        expected_grades = {index: parsed for index, (_, parsed) in enumerate(originals, 1)}
        for index in sorted(set(grades) | set(texture_indices)):
            base, base_parsed = originals[index - 1]
            nodes = []
            if index in grades:
                trim = Path(grades[index]["drxPath"])
                if trim.is_symlink() or not trim.is_file() or trim.parent != Path(prepared_path).parent / "grades":
                    raise ValueError("prepared trim is outside its grade preparation")
                trim_parsed = await advanced("parse", {"drxPath": str(trim)})
                nodes.append(trim_node(trim_parsed, "OpenMontage Reference Trim"))
            if index in texture_indices:
                nodes.append(texture_node(texture_policy))
            merged = merged_dir / f"cut-{index}.drx"
            await advanced("merge", {"basePath": str(base), "newNodes": nodes, "outputPath": str(merged)})
            parsed = await advanced("parse", {"drxPath": str(merged)})
            if (len(parsed["nodes"]) != len(base_parsed["nodes"]) + len(nodes)
                    or grade_content(parsed)[:-len(nodes)] != grade_content(base_parsed)):
                raise ValueError("merged reference grade did not retain all original nodes")
            if index in texture_indices:
                verify_texture_node(parsed["nodes"][-1], texture_policy)
            expected_grades[index] = parsed
            locator = {"track_type": "video", "track_index": 1, "item_index": index - 1}
            if (await call("timeline_item", "get_unique_id", locator))["id"] != candidates[index - 1]["timeline_item_id"]:
                raise ValueError("style application clip identity changed")
            if await read_pipeline(call) != prepared["pipeline"]:
                raise ValueError("color pipeline changed before grade application")
            version = "OpenMontage Reference " + new_job.name[-12:]
            if not (await call("timeline_item_color", "add_version", {**locator, "name": version, "type": 0}))["success"]:
                raise ValueError("could not create recoverable local grade version")
            selected_version = (await call("timeline_item_color", "get_current_version", locator))["version"]
            if selected_version != {"versionName": version, "versionType": 0}:
                raise ValueError("new local grade version is not selected")
            result["applied"].append({"cut_index": index, "timeline_item_id": candidates[index - 1]["timeline_item_id"],
                "merged_drx": str(merged), "grade_version": version, "status": "started",
                "color_applied": index in grades, "texture_applied": index in texture_indices})
            save()
            params = {**locator, "path": str(merged), "source": "item", "grade_mode": 0, "require_temp_path": False}
            applied = await call("timeline_item_color", "safe_apply_drx", params)
            if applied.get("status") == "confirmation_required":
                applied = await call("timeline_item_color", "safe_apply_drx", {**params, "confirm_token": applied["confirm_token"]})
            if applied.get("success") is not True:
                raise ValueError("safe DRX application was not confirmed")
            # Export actual Resolve grade: API success alone is not a readback.
            _, actual = await export_clip_grade(call, advanced, candidates[index - 1], new_job / f"applied-grade-{index}", receipt["timeline_fps"])
            if native_grade_content(actual) != native_grade_content(parsed):
                raise ValueError("Resolve grade readback differs from the preserved merged grade")
            result["applied"][-1]["status"] = "readback_verified"
            save()
        def record_layouts(rows):
            result["applied_layouts"] = rows
            save()
        if layouts:
            static = [row for row in layouts if 'animation_policy' not in row and 'position_policy' not in row]
            animated = [row for row in layouts if 'animation_policy' in row]
            positioned = [row for row in layouts if 'position_policy' in row]
            applied_static = await apply_layouts(call, advanced, static, candidates, record_layouts)
            def record_animation(rows):
                record_layouts(applied_static + rows)
            applied_animated = await apply_animated_layouts(call, advanced, animated, candidates, record_animation, new_job)
            def record_position(rows):
                record_layouts(applied_static + applied_animated + rows)
            applied_position = await apply_position_layouts(
                call, advanced, positioned, candidates, record_position, new_job)
            variant["style_variant"]["layout_readback"] = sorted(applied_static + applied_animated + applied_position,
                key=lambda row: row['cut_index'])
            result["applied_layouts"] = variant["style_variant"]["layout_readback"]
        if speed_before is not None:
            # Re-read every final active grade, including skipped/non-target cuts.
            # A later apply must not silently alter an earlier readback.
            final_exports = {}
            for index, candidate in enumerate(candidates, 1):
                path, actual = await export_clip_grade(call, advanced, candidate,
                    new_job / f'final-grade-{index}', receipt['timeline_fps'])
                if native_grade_content(actual) != native_grade_content(expected_grades[index]):
                    raise ValueError('final reference-grade scope changed after application')
                final_exports[index] = str(path)
            for row in result['applied']:
                row['readback_drx'] = final_exports[row['cut_index']]
            from scripts.openmontage_retime_style import bind_styled_retime
            variant['retime_variant'] = await bind_styled_retime(call, workspace, variant,
                live, candidates, geometry, speed_before, speed_bound['entry'],
                new_job / 'SpeedReferenceStyleReadback.drp', result['applied'])
            variant['style_variant']['grade_readback'] = variant['retime_variant']['grade_readback']
            result['retime_style_baseline'] = variant['retime_variant']['reference_style_baseline']
            save()
        after = await inspect_live(call, variant)
        if after != (live, candidates, geometry):
            raise ValueError("styled picture geometry or source ranges changed")
        await call("timeline", "set_current", {"index": source[0]["index"]})
        if (await inspect_live(call, receipt) != before or await source_snapshot(call, receipt) != original
                or [row["item"] for row in await read_grades(call, before[1])] != [row["item"] for row in before_grades]):
            raise ValueError("original accepted assembly or source changed during styling")
        await call("timeline", "set_current", {"index": duplicate[0]["index"]})
        captured = new_job / ("preview-" + uuid.uuid4().hex)
        captured.mkdir()
        frames = (await capture_job_frames(call, variant, live, candidates, captured)
            if variant.get('retime_variant') else await capture_frames(call, candidates, live['id'], captured))
        if framing_policy == UNIFORM_FRAMING:
            verify_uniform_picture(frames)
        if await inspect_live(call, variant) != (live, candidates, geometry):
            raise ValueError("styled picture changed during capture")
        variant["style_variant"]["grade_readback"] = [row["item"] for row in await read_grades(call, candidates)]
        capture = {"job_id": new_job.name, "plan_sha256": approved_sha, "operation": "frames",
            "status": "frames_ready_for_review", "picture_verification": "pending", "picture_preview": None,
            "frames": frames, "review_timeline": live, "review_candidates": candidates, "review_geometry": geometry,
            "frame_capture_receipt": str(captured / "operation.json"), "final_film": False}
        write_json(captured / "operation.json", capture)
        write_json(new_job / "preview-current.json", capture)
        result.update(status="styled_variant_pending_review", grade_applied=bool(grades), layout_applied=bool(layouts),
            texture_applied=bool(texture_indices), after_frames=frames,
            before_frames=prepared["frames"], pairs=prepared["pairs"], skipped=prepared["skipped"],
            review_geometry=geometry)
        # Publish an assembled job only after all mutations and readbacks finish.
        write_json(new_job / "resolve-receipt.json", variant)
        write_json(new_job / "assembly-plan.json", plan)
        if variant.get('retime_variant'):
            write_json(new_job / 'retime-job-operation.json', {**result,
                'status': 'retime_variant_pending_review', 'canonical_job_created': True,
                'retime_job_id': new_job.name, 'retime_plan_path': str(new_job / 'assembly-plan.json'),
                'retime_variant': variant['retime_variant']})
        from scripts.openmontage_project import ARTIFACTS
        for name in ARTIFACTS:
            artifact_path = job / (name + ".json")
            if artifact_path.is_file():
                write_json(new_job / (name + ".json"), json.loads(artifact_path.read_text(encoding="utf-8")))
        save()
        return result
    except BaseException as exc:
        result.update(status="failed_requires_inspection", error=str(exc))
        save()
        raise
    finally:
        await call("resolve_control", "open_page", {"page": page})


def word_card_technical_variant(plan: dict, receipt: dict) -> bool:
    """A recovered local SDR technical pass has no reference-image comparison.

    This only classifies comparison evidence. Native grade/pipeline checks,
    all-frame picture review and final playback gates still apply.
    """
    variant = receipt.get("style_variant") or {}
    if "technical_color_policy" not in variant:
        return False
    from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
    from scripts.openmontage_resolve import plan_sha256
    if (variant.get("technical_color_policy") != "native_source_profile_cst_sdr_only"
            or variant.get("manual_recovery_route") is not True
            or plan.get("source_index_kind") != "local_verified"
            or plan.get("format") != "openmontage-resolve-assembly-1"
            or plan.get("reference_style_binding")
            or plan.get("source_clock_validation") != SOURCE_CLOCK_POLICY
            or plan.get("plan_sha256") != receipt.get("openmontage_plan_sha256")
            or plan_sha256(plan) != plan.get("plan_sha256")
            or variant.get("framing_policy") != UNIFORM_FRAMING
            or variant.get("texture_policy") != NO_TEXTURE
            or variant.get("texture_count") != 0):
        raise ValueError("technical word-card color cannot bypass reference, HDR or picture evidence")
    pipeline = variant.get("pipeline")
    if not isinstance(pipeline, dict) or "timeline_settings" not in pipeline:
        raise ValueError("technical word-card color requires its native SDR pipeline")
    if supported_pipeline(pipeline, pipeline["timeline_settings"]) != pipeline:
        raise ValueError("technical word-card color pipeline changed")
    items, grades = receipt.get("timeline_items"), variant.get("grade_readback")
    if (not isinstance(items, list) or not items or not isinstance(grades, list)
            or len(grades) != len(items) or any(not isinstance(row, dict) for row in grades)
            or [row.get("id") for row in grades] != [row.get("id") for row in items]
            or len({row.get("id") for row in items}) != len(items)
            or any(not row.get("id") for row in items)):
        raise ValueError("technical word-card color requires complete item-bound native grade readback")
    return True


def comparison_state(job: Path, receipt: dict, approved_sha: str) -> dict:
    if receipt.get("effects_variant") or (receipt.get("retime_variant")
            and not receipt['retime_variant'].get('reference_style_baseline')):
        # Grades are inherited and independently checked, not reapplied here.
        # Blend-safe sample times no longer match the parent's style pairs.
        return {"style_comparison_frames": []}
    if not receipt.get("style_variant"):
        return {"style_comparison_frames": []}
    if "technical_color_policy" in receipt["style_variant"]:
        plan = json.loads((job / "assembly-plan.json").read_text(encoding="utf-8"))
        if plan.get("plan_sha256") != approved_sha:
            raise ValueError("technical word-card comparison belongs to another plan")
        if word_card_technical_variant(plan, receipt):
            return {"style_comparison_frames": []}
    if receipt.get("native_recovery"):
        if not (job / "preview-current.json").is_file():
            return {"style_comparison_frames": []}
        basis = receipt["native_recovery"]["style_comparison_basis"]
        current = json.loads((job / "preview-current.json").read_text(encoding="utf-8"))
        if (basis is None or basis["approvals_transferred"] is not False
                or current["job_id"] != job.name or current["plan_sha256"] != approved_sha):
            raise ValueError("恢复风格对照不属于新任务的当前画面")
        if current["review_geometry"] != basis["geometry"]:
            return {"style_comparison_frames": []}
        keys = lambda rows: [(row["cut_index"], row["record_frame"]) for row in rows]
        if keys(current["frames"]) != keys(basis["frames"]):
            raise ValueError("恢复风格对照与新检查帧的时间不一致")
        rows = [{**frame, **{key: old[key] for key in ("before_path", "reference_path", "applied", "layout_applied")}}
            for frame, old in zip(current["frames"], basis["frames"])]
        for row in rows:
            for key in ("path", "before_path", "reference_path"):
                if Path(row[key]).is_symlink() or not Path(row[key]).is_file():
                    raise ValueError("恢复风格对照图片不可用")
        return {"style_comparison_frames": rows}
    if receipt.get("revision_parent"):
        if not (job / "preview-current.json").is_file():
            return {"style_comparison_frames": []}
        current = json.loads((job / "preview-current.json").read_text(encoding="utf-8"))
        parent = receipt["revision_parent"]
        if current["review_geometry"] != parent["geometry"]:
            return {"style_comparison_frames": []}
        before = parent["picture_frames"]
        after = current["frames"]
        if (len(before) != len(after) or [(r["cut_index"], r["record_frame"]) for r in before]
                != [(r["cut_index"], r["record_frame"]) for r in after]):
            raise ValueError("music version picture times differ from the preserved original")
        references = {row["path"]: row for row in parent["comparison_frames"]}
        rows = [{**frame, "before_path": old["path"], "reference_path": references[old["path"]]["reference_path"],
                 "applied": references[old["path"]]["applied"],
                 "layout_applied": references[old["path"]].get("layout_applied", False)} for old, frame in zip(before, after)]
        for row in rows:
            for key in ("path", "before_path", "reference_path"):
                if Path(row[key]).is_symlink() or not Path(row[key]).is_file():
                    raise ValueError("preserved music version comparison frame is unavailable")
        return {"style_comparison_frames": rows}
    path = job / "style-variant-operation.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    if (path.is_symlink() or result["styled_job_id"] != job.name or result["plan_sha256"] != approved_sha
            or result["status"] != "styled_variant_pending_review"):
        raise ValueError("styled variant has no completed application readback")
    refs = {row["cut_index"]: row for row in result["pairs"] + [row for row in result["skipped"] if "cut_index" in row]}
    current = json.loads((job / "preview-current.json").read_text(encoding="utf-8"))
    if current["review_geometry"] != result["review_geometry"]:
        return {"style_comparison_frames": []}
    rows = []
    if len(current["frames"]) != len(result["before_frames"]):
        raise ValueError("style comparison frame scope changed")
    for before, after in zip(result["before_frames"], current["frames"]):
        if (before["cut_index"], before["record_frame"]) != (after["cut_index"], after["record_frame"]):
            raise ValueError("style comparison frames do not share the same picture time")
        row = refs[after["cut_index"]]
        rows.append({**after, "before_path": before["path"], "reference_path": row["reference"],
                     "applied": any(grade["cut_index"] == after["cut_index"] for grade in result["applied"]),
                     "layout_applied": any(layout["cut_index"] == after["cut_index"] for layout in result.get("applied_layouts", []))})
    for row in rows:
        for key in ("path", "before_path", "reference_path"):
            if Path(row[key]).is_symlink() or not Path(row[key]).is_file():
                raise ValueError("style comparison frame is unavailable")
    return {"style_comparison_frames": rows}


async def prepare_style(call, advanced, workspace: Path, job: Path, plan: dict, receipt: dict, approved_sha: str,
                        *, framing_policy: str = UNIFORM_FRAMING, texture_policy: str = NO_TEXTURE) -> dict:
    validate_framing_policy(framing_policy)
    validate_texture_policy(texture_policy)
    if receipt.get('retime_variant') and framing_policy != UNIFORM_FRAMING:
        raise ValueError('speed reference preparation currently preserves a uniform 16:9 picture; inset-layer binding remains pending')
    checked = checked_picture(job, receipt)
    if checked is None:
        raise ValueError("finish picture checks before reference color preparation")
    mechanical, review = reference_inputs(workspace, plan)
    reference_encoding = await asyncio.to_thread(reference_color, mechanical)
    current, candidates, geometry = await inspect_live(call, receipt)
    expected = [{"transform": row["picture_repair"]["transform_after"],
                 "crop": row["picture_repair"]["crop_after"]} for row in checked["candidates"]]
    if geometry != expected:
        raise ValueError("picture geometry changed; review fresh frames before styling")
    settings = (await call("project_manager", "project_settings_snapshot"))["settings"]
    timeline_settings = (await call("timeline", "get_setting", {"name": "useCustomSettings"}))["settings"]
    pipeline = supported_pipeline(settings, {"useCustomSettings": timeline_settings})
    prior = style_state(job, approved_sha)
    if prior["style_status"] == "preparing":
        raise ValueError("a style preparation is already started; inspect its receipt")
    output = job / ("style-" + uuid.uuid4().hex)
    output.mkdir()
    path = output / "operation.json"
    result = {"job_id": job.name, "plan_sha256": approved_sha, "receipt_path": str(path),
        "status": "preparing", "shot_count": len(candidates), "reference_binding": plan["reference_style_binding"],
        "framing_policy": framing_policy,
        "texture_policy": texture_policy,
        "reference_encoding": reference_encoding,
        "pipeline": pipeline, "review_timeline": current, "review_candidates": candidates,
        "review_geometry": geometry, "matching_policy": MATCHING_POLICY,
        "grade_applied": False, "visual_style_verified": False, "final_film": False}
    def save():
        write_json(path, result)
        write_json(job / "style-current.json", result)
    save()
    try:
        graphs = []
        for index, candidate in enumerate(candidates):
            locator = {"track_type": "video", "track_index": 1, "item_index": index}
            graph = await call("timeline_item_color", "grade_boundary_report", {**locator, "max_nodes": 64})
            if graph["item"]["id"] != candidate["timeline_item_id"]:
                raise ValueError("grade boundary does not identify the exact picture item")
            graphs.append(graph)
        result["before_grades"] = graphs
        result["frames"] = (await capture_job_frames(call, receipt, current, candidates, output)
            if receipt.get('retime_variant') else await capture_frames(call, candidates, current['id'], output))
        from scripts.openmontage_reference_layout import prepare_layouts, LAYOUT_POLICY
        if framing_policy == REFERENCE_FRAMING:
            result["layout_preparation"] = await prepare_layouts(advanced, workspace, mechanical, result["frames"], output)
        elif framing_policy == ANIMATED_REFERENCE_FRAMING:
            from scripts.openmontage_reference_animation import prepare_reference_layouts
            result["layout_preparation"] = await prepare_reference_layouts(
                advanced, workspace, mechanical, result["frames"], output)
        elif framing_policy == POSITION_REFERENCE_FRAMING:
            from scripts.openmontage_reference_position import prepare_reference_positions
            result["layout_preparation"] = await prepare_reference_positions(
                advanced, workspace, mechanical, result["frames"], output)
        else:
            verify_uniform_picture(result["frames"])
            result["layout_preparation"] = {"policy": LAYOUT_POLICY, "status": "not_requested",
                "layouts": [], "skipped": [], "limitations": [
                    "Uniform 16:9 preserves the replacement picture; reference inset layouts are not copied."]}
        pairs, skipped = style_pairs(workspace, mechanical, review, result['frames'],
            **({'candidates': candidates, 'curves': receipt['retime_variant']['curves']}
               if receipt.get('retime_variant') else {}))
        result["pairs"], result["skipped"] = pairs, skipped
        result["style_card"] = {"name": "参考片逐镜颜色起始匹配", "reference_source": plan["reference_style_binding"],
            "framing_policy": framing_policy,
            "palette": "derive per-shot chroma from the paired reference pixels, not filenames",
            "white_balance": "restrained reference chroma trim; no cross-IDT conversion",
            "contrast_density": "gain bounded 0.90–1.10; not a tone-curve or exposure reconstruction",
            "black_point": "offset bounded ±0.015 normalized; inspect detail after application",
            "highlight_behavior": "preserve target luma; no promised highlight-rolloff reconstruction",
            "saturation": "no independent saturation change", "skin_handling": "scene palette only; RGB skin-like pixels are not verified skin correspondences",
            "texture": texture_policy, "hdr_constraints": "SDR-only starting trim and optional grain; never apply to PQ/ACES",
            "limitations": ["Starting trims require post-apply visual review; composition/content affect measured colors.",
                "Unsupported or matted pairs stay explicitly skipped, never identity-success.",
                "Original grades must be preserved on a new recoverable variant before execution.",
                "Optional grain is an explicit preset, not measured reconstruction of reference grain.",
                "No transitions, speed effects or soundtrack are recreated by this preparation."]}
        write_json(output / "style-card.json", result["style_card"])
        result["texture_preparation"] = {"cut_indices": [], "node": None}
        if texture_policy != NO_TEXTURE:
            node = texture_node(texture_policy)
            texture_path = output / "texture.drx"
            await advanced("generate", {"gradeParams": node["params"], "outputPath": str(texture_path),
                "metadata": {"label": node["label"]}})
            parsed_texture = await advanced("parse", {"drxPath": str(texture_path)})
            if len(parsed_texture["nodes"]) != 1:
                raise ValueError("texture author must produce one independent grain node")
            verify_texture_node(parsed_texture["nodes"][0], texture_policy)
            result["texture_preparation"] = {"cut_indices": list(range(1, len(candidates) + 1)),
                "node": node, "authored_drx": str(texture_path), "native_validation": "pending"}
        grades_dir = output / "grades"
        grades_dir.mkdir()
        matched = await advanced("match_to_reference", {"clips": [{key: row[key] for key in ("id", "png", "reference")} for row in pairs],
            "outDir": str(grades_dir), "lumaPreserve": True, "skinGate": False,
            "clampGain": [0.9, 1.1], "clampOffset": [-0.015, 0.015]}) if pairs else {
                "grades": [], "skipped": [], "warnings": [], "gradeCount": 0}
        write_json(output / "matcher.json", matched)
        identities = {row["id"] for row in pairs}
        returned = [row["id"] for row in matched["grades"]] + [row["id"] for row in matched["skipped"]]
        if len(returned) != len(identities) or set(returned) != identities or matched["gradeCount"] != len(matched["grades"]):
            raise ValueError("matcher did not account for every paired cut exactly once")
        result["grades"] = []
        for grade in matched["grades"]:
            drx = Path(grade["drxPath"])
            if drx.is_symlink() or not drx.is_file() or drx.parent != grades_dir:
                raise ValueError("matcher DRX escaped its job output")
            parsed = await advanced("parse", {"drxPath": str(drx)})
            if not parsed.get("nodes"):
                raise ValueError("matcher authored an empty grade")
            write_json(grades_dir / (grade["id"] + "-parsed.json"), parsed)
            result["grades"].append(grade)
        result["skipped"].extend(matched["skipped"])
        result["warnings"] = matched["warnings"]
        fresh = await inspect_live(call, receipt)
        fresh_settings = (await call("project_manager", "project_settings_snapshot"))["settings"]
        fresh_timeline = (await call("timeline", "get_setting", {"name": "useCustomSettings"}))["settings"]
        if fresh != (current, candidates, geometry) or supported_pipeline(fresh_settings, {"useCustomSettings": fresh_timeline}) != pipeline:
            raise ValueError("picture or color pipeline changed during preparation")
        for index, graph in enumerate(graphs):
            fresh_graph = await call("timeline_item_color", "grade_boundary_report", {
                "track_type": "video", "track_index": 1, "item_index": index, "max_nodes": 64})
            if fresh_graph["item"] != graph["item"]:
                raise ValueError("existing grade changed during preparation")
        result["status"] = "style_prepared_pending_execution" if (result["grades"]
            or result["layout_preparation"]["layouts"] or result["texture_preparation"]["cut_indices"]) else "style_unavailable"
        save()
        return result
    except Exception as exc:
        result.update(status="failed_requires_inspection", error=str(exc))
        save()
        raise


async def run_style_preparation(workspace: Path, plan_path: str, approved_sha: str,
                                *, framing_policy: str = UNIFORM_FRAMING, texture_policy: str = NO_TEXTURE) -> dict:
    validate_framing_policy(framing_policy)
    validate_texture_policy(texture_policy)
    return await run_style_operation(workspace, plan_path, approved_sha,
        framing_policy=framing_policy, texture_policy=texture_policy)


async def run_style_execution(workspace: Path, plan_path: str, approved_sha: str, prepared_path: str,
                              *, new_variant_after_failure: bool = False, new_variant_after_completion: bool = False) -> dict:
    return await run_style_operation(workspace, plan_path, approved_sha, prepared_path,
                                     new_variant_after_failure=new_variant_after_failure,
                                     new_variant_after_completion=new_variant_after_completion)


async def run_style_operation(workspace: Path, plan_path: str, approved_sha: str, prepared_path: str | None = None,
                              *, new_variant_after_failure: bool = False, new_variant_after_completion: bool = False,
                              framing_policy: str = UNIFORM_FRAMING, texture_policy: str = NO_TEXTURE) -> dict:
    from scripts.resolve_task_backend import require_legacy
    require_legacy(workspace, plan_path, approved_sha)
    job, plan, receipt = load_job(workspace, plan_path, approved_sha)
    config = json.loads((workspace / ".claude/montage-mcp.json").read_text(encoding="utf-8"))["mcpServers"]["davinci-resolve-advanced"]
    server = StdioServerParameters(command=config["command"], args=config["args"], env={**os.environ, **config.get("env", {})})
    async with stdio_client(_server_from_config(workspace / ".claude/montage-mcp.json")) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            async def call(tool, action, params=None):
                return style_tool_json(await client.call_tool(tool, {"action": action, "params": params or {}}), tool, action)
            async with stdio_client(server) as (advanced_read, advanced_write):
                async with ClientSession(advanced_read, advanced_write) as advanced_client:
                    await advanced_client.initialize()
                    async def advanced(action, args, *, tool="drx"):
                        return _tool_json(await advanced_client.call_tool(tool, {"action": action, "args": args}))
                    if prepared_path is not None:
                        return await execute_style(call, advanced, workspace, job, plan, receipt, approved_sha, prepared_path,
                                                   new_variant_after_failure=new_variant_after_failure,
                                                   new_variant_after_completion=new_variant_after_completion)
                    return await prepare_style(call, advanced, workspace, job, plan, receipt, approved_sha,
                                               framing_policy=framing_policy, texture_policy=texture_policy)
