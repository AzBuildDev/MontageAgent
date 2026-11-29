"""Measured static insets via the existing Advanced author and scoped live bridge."""
from __future__ import annotations

from pathlib import Path
import math

from PIL import Image

from scripts.candidate_geometry_plan import write_json
from scripts.reference_canvas_layout import measure_reference_canvas_layout, detect_frame_canvas_layout


LAYOUT_POLICY = "measured_static_inset_fusion_v1"
LAYOUT_READY = "prepared_pending_native_execution"
SOURCE_KEYS = ("TOOLS_Clip_Path", "TOOLI_Clip_TrimIn", "TOOLI_Clip_TrimOut", "TOOLB_Clip_Reverse", "TOOLB_Clip_Loop")


def project_layout(measured: dict, output_size: tuple[int, int]) -> dict:
    """Uniformly fit the reference canvas, preserving the inset's actual aspect."""
    width, height = output_size
    reference_width, reference_height = measured["canvas"]
    if min(width, height, reference_width, reference_height) <= 0:
        raise ValueError("layout canvas dimensions must be positive")
    scale = min(width / reference_width, height / reference_height)
    offset_x = (width - reference_width * scale) / 2
    offset_y = (height - reference_height * scale) / 2
    left, top, right, bottom = measured["bounds"]
    bounds = [offset_x + left * scale, offset_y + top * scale,
              offset_x + right * scale, offset_y + bottom * scale]
    content_width, content_height = (right - left) * scale, (bottom - top) * scale
    return {"canvas": [width, height], "bounds": bounds,
            "width": content_width / width, "height": content_height / height,
            "center": [(bounds[0] + bounds[2]) / (2 * width), 1 - (bounds[1] + bounds[3]) / (2 * height)],
            "cover_scale": max(content_width / width, content_height / height),
            "framing": "uniform_scale_center_crop_no_stretch"}


def fusion_spec(measured: dict, projected: dict, source_size: tuple[int, int] | None = None) -> dict:
    """The Advanced generator compiles this graph; no hand-written .comp syntax."""
    width, height = projected["canvas"]
    source_width, source_height = source_size or (width, height)
    if min(source_width, source_height) <= 0:
        raise ValueError("native MediaIn dimensions must be positive")
    bounds = projected["bounds"]
    size = max((bounds[2] - bounds[0]) / source_width, (bounds[3] - bounds[1]) / source_height)
    center = [.5 + (projected["center"][0] - .5) * width / source_width,
              .5 + (projected["center"][1] - .5) * height / source_height]
    red, green, blue = [value / 255 for value in measured["matte_rgb"]]
    return {"nodes": [
        {"name": "MediaIn1", "type": "MediaIn"},
        {"name": "MontageMatte", "type": "Background", "inputs": {
            "UseFrameFormatSettings": 0, "Width": width, "Height": height,
            "TopLeftRed": red, "TopLeftGreen": green, "TopLeftBlue": blue, "TopLeftAlpha": 1}},
        {"name": "MontageInset", "type": "Transform", "inputs": {
            "Size": size, "Center": center, "UseSizeAndAspect": 1, "Aspect": 1,
            "Angle": 0, "FlipHoriz": 0, "FlipVert": 0},
            "connections": {"Input": "MediaIn1.Output"}},
        {"name": "MontageWindow", "type": "RectangleMask", "inputs": {
            "Width": projected["width"], "Height": projected["height"],
            "Center": projected["center"], "SoftEdge": 0, "Angle": 0, "CornerRadius": 0, "Invert": 0, "Level": 1}},
        {"name": "MontageComposite", "type": "Merge", "inputs": {"Size": 1, "Angle": 0, "Blend": 1}, "connections": {
            "Background": "MontageMatte.Output", "Foreground": "MontageInset.Output"},
            "effectMask": "MontageWindow.Mask"},
        {"name": "MediaOut1", "type": "MediaOut", "connections": {"Input": "MontageComposite.Output"}},
    ]}


async def prepare_layouts(advanced, workspace: Path, mechanical: dict, frames: list[dict], output: Path) -> dict:
    prepared, skipped = [], []
    for index, shot in enumerate(mechanical["detected_shots"], 1):
        paths = [Path(frame["absolute_path"]) for frame in shot["frames"]]
        if len(paths) != 3:
            raise ValueError("layout preparation needs three ordered reference frames")
        for path in paths:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(workspace):
                raise ValueError("reference layout frame is unavailable or outside the workspace")
        measured = measure_reference_canvas_layout(paths)
        if measured is None:
            skipped.append({"cut_index": index, "reason": "unreadable or non-static outer canvas"})
            continue
        if measured["layout"] == "full_frame":
            continue
        targets = [frame for frame in frames if frame["cut_index"] == index]
        if len(targets) != 3:
            raise ValueError("layout preparation needs all three current picture frames")
        target = Path(targets[1]["path"])
        if target.is_symlink() or not target.is_file() or not target.resolve().is_relative_to(workspace):
            raise ValueError("target layout frame is unavailable or outside the workspace")
        if detect_frame_canvas_layout(target) != "full_frame":
            skipped.append({"cut_index": index, "reason": "target already has a matte or unknown outer canvas"})
            continue
        with Image.open(target) as picture:
            projected = project_layout(measured, picture.size)
        spec = fusion_spec(measured, projected)
        folder = output / f"layout-cut-{index}"
        folder.mkdir()
        spec_path = folder / "spec.json"
        write_json(spec_path, spec)
        compiled = await advanced("to_api_calls", {"spec": spec}, tool="fusion")
        calls = compiled["apiCalls"]
        if not calls:
            raise ValueError("offline Fusion author returned no graph calls")
        write_json(folder / "api-calls.json", calls)
        prepared.append({"cut_index": index, "reference_shot_id": shot["id"],
            "reference_frames": [str(path) for path in paths], "measured": measured,
            "projected": projected, "spec_path": str(spec_path), "api_calls_path": str(folder / "api-calls.json"),
            "native_validation": "pending", "layout_applied": False})
    return {"policy": LAYOUT_POLICY, "status": LAYOUT_READY if prepared else "not_required",
            "layouts": prepared, "skipped": skipped,
            "limitations": ["Native MediaIn sizing and matte display color require Resolve-rendered validation.",
                "Center cropping can remove source subjects; review every resulting frame before export.",
                "No animated mattes, protected reference media/music, transitions or texture are copied."]}


def input_matches(actual, expected) -> bool:
    if isinstance(expected, list):
        if isinstance(actual, dict):
            actual = [actual.get(str(index)) for index in range(1, len(expected) + 1)]
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            input_matches(a, b) for a, b in zip(actual, expected))
    return isinstance(actual, (int, float)) and math.isfinite(actual) and abs(actual - expected) < 1e-6


def graph_connections(node: dict) -> dict:
    return {**node.get("connections", {}), **({"EffectMask": node["effectMask"]} if "effectMask" in node else {})}


def validate_compiled(spec: dict, calls: list[dict]) -> None:
    """Only the authoring of this exact graph may be replayed, not arbitrary MCP calls."""
    expected = []
    for node in spec["nodes"]:
        expected.append(("add_tool", node["name"], node["type"]))
        expected.extend(("set_input", node["name"], name, value) for name, value in node.get("inputs", {}).items())
        expected.extend(("connect", node["name"], name, port.split(".")[0]) for name, port in graph_connections(node).items())
    actual = []
    if not calls or calls[0]["action"] != "start_undo" or calls[-1]["action"] != "end_undo":
        raise ValueError("Fusion author did not provide one complete undo group")
    for step in calls[1:-1]:
        p = step["params"]
        if step["action"] == "add_tool":
            actual.append(("add_tool", p["name"], p["tool_type"]))
        elif step["action"] == "set_input":
            actual.append(("set_input", p["tool_name"], p["input_name"], p["value"]))
        elif step["action"] == "connect":
            actual.append(("connect", p["target_tool"], p["input_name"], p["source_tool"]))
        else:
            raise ValueError("unexpected Fusion author action")
    for step in actual:
        if step not in expected:
            raise ValueError("Fusion author changed the declared layout graph")
        expected.remove(step)
    if expected:
        raise ValueError("Fusion author omitted part of the layout graph")


async def verify_layouts(call, rows: list[dict]) -> None:
    """Recheck native graph identity, values and wiring before review/render."""
    for row in rows:
        locator = {"track_type": "video", "track_index": 1, "item_index": row["cut_index"] - 1}
        if (await call("timeline_item", "get_unique_id", locator))["id"] != row["timeline_item_id"]:
            raise ValueError("inset picture item changed")
        if (await call("timeline_item_fusion", "get_comp_count", locator))["count"] != 1:
            raise ValueError("inset composition count changed")
        scope = {"timeline_item": locator, "comp_index": 1}
        graph = await call("fusion_comp", "probe_fusion_comp", {**scope, "include_io": True})
        nodes = {node["name"]: node for node in graph["tools"]}
        if {name: node["type"] for name, node in nodes.items()} != {n["name"]: n["type"] for n in row["spec"]["nodes"]}:
            raise ValueError("inset native graph changed")
        attrs = nodes["MediaIn1"]["attrs"]
        if [attrs["TOOLI_Clip_Width"], attrs["TOOLI_Clip_Height"]] != row["source_dimensions"] or attrs["TOOLI_Clip_Aspect"] != 1:
            raise ValueError("inset MediaIn dimensions or pixel aspect changed")
        if {key: attrs[key] for key in SOURCE_KEYS} != row["source_binding"]:
            raise ValueError("inset MediaIn source or trim changed")
        for node in row["spec"]["nodes"]:
            native = nodes[node["name"]]
            if native["attrs"].get("TOOLB_PassThrough") is not False:
                raise ValueError("inset tool is bypassed or unreadable")
            connections = {port["id"]: port["connected_to"] for port in native["inputs"] if port["connected_to"]}
            if connections != {name: port.split(".")[0] for name, port in graph_connections(node).items()}:
                raise ValueError("inset wiring changed")
            for name, expected in node.get("inputs", {}).items():
                params = {**scope, "tool_name": node["name"], "input_name": name}
                if not input_matches((await call("fusion_comp", "get_input", params))["value"], expected):
                    raise ValueError("inset native input changed")
                if (await call("fusion_comp", "get_keyframes", params))["keyframes"]:
                    raise ValueError("static inset acquired animation")


async def apply_layouts(call, advanced, layouts: list[dict], candidates: list[dict], record) -> list[dict]:
    applied = []
    for layout in layouts:
        index = layout["cut_index"]
        locator = {"track_type": "video", "track_index": 1, "item_index": index - 1}
        item_id = candidates[index - 1]["timeline_item_id"]
        if (await call("timeline_item", "get_unique_id", locator))["id"] != item_id:
            raise ValueError("inset target identity changed")
        if (await call("timeline_item_fusion", "get_comp_count", locator))["count"] != 0:
            raise ValueError("existing Fusion composition is never overwritten")
        row = {"cut_index": index, "timeline_item_id": item_id, "status": "started"}
        applied.append(row)
        record(applied)
        if not (await call("timeline_item_fusion", "add_comp", locator))["success"]:
            raise ValueError("could not create inset composition")
        scope = {"timeline_item": locator, "comp_index": 1}
        initial = await call("fusion_comp", "probe_fusion_comp", {**scope, "include_io": True})
        if {(t["name"], t["type"]) for t in initial["tools"]} != {("MediaIn1", "MediaIn"), ("MediaOut1", "MediaOut")}:
            raise ValueError("new composition is not the native MediaIn/MediaOut graph")
        attrs = next(t["attrs"] for t in initial["tools"] if t["name"] == "MediaIn1")
        if attrs["TOOLI_Clip_Aspect"] != 1:
            raise ValueError("non-square source pixels need separate layout calibration")
        dimensions = [attrs["TOOLI_Clip_Width"], attrs["TOOLI_Clip_Height"]]
        spec = fusion_spec(layout["measured"], layout["projected"], dimensions)
        calls = (await advanced("to_api_calls", {"spec": spec}, tool="fusion"))["apiCalls"]
        validate_compiled(spec, calls)
        row.update(spec=spec, source_dimensions=dimensions, compiled_calls=calls,
                   source_binding={key: attrs[key] for key in SOURCE_KEYS})
        record(applied)
        await call("fusion_comp", "start_undo", {**scope, "name": "OpenMontage measured inset"})
        try:
            for step in calls[1:-1]:
                p = step["params"]
                if step["action"] == "add_tool" and p["name"] not in {"MediaIn1", "MediaOut1"}:
                    reply = await call("fusion_comp", "safe_add_tool", {**scope, "tool_type": p["tool_type"], "name": p["name"]})
                    if reply["tool"]["name"] != p["name"] or reply["tool"]["type"] != p["tool_type"]:
                        raise ValueError("native Fusion tool differs from compiled graph")
                elif step["action"] == "set_input":
                    reply = await call("fusion_comp", "safe_set_inputs", {**scope, "tool_name": p["tool_name"],
                        "inputs": {p["input_name"]: p["value"]}, "readback": True})
                    if not reply["success"] or not input_matches(reply["results"][p["input_name"]].get("value"), p["value"]):
                        raise ValueError("native Fusion input write has no matching readback")
                elif step["action"] == "connect":
                    if not (await call("fusion_comp", "safe_connect_tools", {**scope, "target_tool": p["target_tool"],
                        "source_tool": p["source_tool"], "input_name": p["input_name"]}))["success"]:
                        raise ValueError("native Fusion connection failed")
        finally:
            await call("fusion_comp", "end_undo", {**scope, "keep": True})
        await verify_layouts(call, [row])
        row["status"] = "readback_verified_pending_picture_review"
        record(applied)
    return applied
