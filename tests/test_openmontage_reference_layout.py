import json
import copy
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PIL import Image

from scripts.openmontage_reference_layout import project_layout, fusion_spec, prepare_layouts, validate_compiled, apply_layouts, verify_layouts


def compiled_graph(spec):
    steps = [{"action": "start_undo", "params": {"name": "Composition"}}]
    steps.extend({"action": "add_tool", "params": {"tool_type": n["type"], "name": n["name"]}} for n in spec["nodes"])
    steps.extend({"action": "set_input", "params": {"tool_name": n["name"], "input_name": k, "value": v}}
                 for n in spec["nodes"] for k, v in n.get("inputs", {}).items())
    for n in spec["nodes"]:
        ports = {**n.get("connections", {}), **({"EffectMask": n["effectMask"]} if "effectMask" in n else {})}
        steps.extend({"action": "connect", "params": {"target_tool": n["name"], "input_name": k, "source_tool": v.split(".")[0]}}
                     for k, v in ports.items())
    return steps + [{"action": "end_undo", "params": {"keep": True}}]


class OpenMontageReferenceLayoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(self.temp.cleanup)

    def image(self, name, bounds=None, size=(1280, 640)):
        width, height = size
        pixels = np.full((height, width, 3), 186, dtype=np.uint8)
        left, top, right, bottom = bounds or (0, 0, width, height)
        y, x = np.indices((bottom - top, right - left))
        pixels[top:bottom, left:right] = np.stack(((x + y) % 130 + 20,
            (x * 2 + y) % 130 + 30, (x + y * 2) % 130 + 40), axis=-1)
        path = self.root / name
        Image.fromarray(pixels).save(path)
        return path

    def test_projection_preserves_three_aspects_across_different_canvas_ratios(self):
        for bounds, expected, aspect in [([256, 32, 1024, 608], [384, 108, 1536, 972], 4/3),
            ([424, 32, 856, 608], [636, 108, 1284, 972], 3/4),
            ([352, 32, 928, 608], [528, 108, 1392, 972], 1)]:
            with self.subTest(bounds=bounds):
                projected = project_layout({"canvas": [1280, 640], "bounds": bounds}, (1920, 1080))
                self.assertEqual(projected["bounds"], expected)
                self.assertAlmostEqual(projected["width"] * 1920 / (projected["height"] * 1080), aspect)
                self.assertAlmostEqual(projected["cover_scale"], .8)
                self.assertEqual(projected["center"], [.5, .5])
        with self.assertRaises(ValueError):
            project_layout({"canvas": [1280, 640], "bounds": [256, 32, 1024, 608]}, (1920, 0))

    def test_graph_uses_uniform_scale_and_mask_not_anisotropic_stretch(self):
        measured = {"canvas": [1280, 640], "bounds": [424, 32, 856, 608], "matte_rgb": [186]*3}
        projected = project_layout(measured, (1920, 1080))
        nodes = {node["name"]: node for node in fusion_spec(measured, projected)["nodes"]}
        self.assertEqual(nodes["MontageInset"]["inputs"]["Size"], .8)
        self.assertEqual(nodes["MontageInset"]["inputs"]["Center"], [.5,.5])
        self.assertEqual(nodes["MontageInset"]["inputs"]["Aspect"], 1)
        self.assertEqual(nodes["MontageWindow"]["inputs"]["Center"], [.5, .5])
        self.assertEqual(nodes["MontageComposite"]["effectMask"], "MontageWindow.Mask")
        self.assertEqual(nodes["MediaOut1"]["connections"], {"Input": "MontageComposite.Output"})
        self.assertEqual(nodes["MontageMatte"]["inputs"]["TopLeftRed"], 186/255)

    def test_native_source_dimensions_not_preview_dimensions_control_scale_and_center(self):
        measured = {"canvas": [1280,640], "bounds": [424,32,856,608], "matte_rgb": [186]*3}
        projected = project_layout(measured, (1920,1080))
        nodes = {n["name"]: n for n in fusion_spec(measured, projected, (3840,2160))["nodes"]}
        self.assertEqual(nodes["MontageInset"]["inputs"]["Size"], .4)
        self.assertEqual(nodes["MontageInset"]["inputs"]["Center"], [.5,.5])
        shifted = {**projected, "center": [.75,.25]}
        nodes = {n["name"]: n for n in fusion_spec(measured, shifted, (3840,2160))["nodes"]}
        self.assertEqual(nodes["MontageInset"]["inputs"]["Center"], [.625,.375])
        self.assertEqual(nodes["MontageWindow"]["inputs"]["Center"], [.75,.25])

    def test_compiler_cannot_add_mutations_or_omit_or_rebind_graph(self):
        spec = fusion_spec({"matte_rgb": [186]*3}, project_layout({"canvas": [1280,640], "bounds": [424,32,856,608]}, (1920,1080)))
        calls = compiled_graph(spec)
        validate_compiled(spec, calls)
        variants = [calls[:-1], calls[:2] + calls[3:], calls[:2] + [calls[1]] + calls[2:]]
        changed = copy.deepcopy(calls)
        changed[-2]["params"]["source_tool"] = "ExternalMedia"
        variants.append(changed)
        variants.append(calls[:-1] + [{"action":"delete_tool","params":{"tool_name":"MediaIn1"}}] + calls[-1:])
        for variant in variants:
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                validate_compiled(spec, variant)

    async def test_prepare_compiles_all_three_frames_offline_without_claiming_application(self):
        paths = [self.image(f"reference-{i}.png", (424,32,856,608)) for i in range(3)]
        target = self.image("target.png", size=(1920,1080))
        mechanical = {"detected_shots": [{"id": "portrait", "frames": [{"absolute_path": str(path)} for path in paths]}]}
        frames = [{"cut_index": 1, "path": str(target), "record_frame": i} for i in range(3)]
        calls = []
        async def advanced(action, args, *, tool):
            calls.append((tool, action, args))
            return {"apiCalls": [{"action":"add_tool", "params":{"tool_type":"Background"}}]}
        result = await prepare_layouts(advanced, self.root, mechanical, frames, self.root)
        self.assertEqual([(tool, action) for tool, action, _ in calls], [("fusion","to_api_calls")])
        self.assertEqual(result["status"], "prepared_pending_native_execution")
        row = result["layouts"][0]
        self.assertEqual(row["reference_frames"], [str(path) for path in paths])
        self.assertEqual(row["measured"]["bounds"], [424,32,856,608])
        self.assertEqual(row["native_validation"], "pending")
        self.assertFalse(row["layout_applied"])
        self.assertEqual(json.loads(Path(row["spec_path"]).read_text()), calls[0][2]["spec"])
        self.assertTrue(Path(row["api_calls_path"]).is_file())

    async def test_moving_matte_or_missing_frame_is_not_a_ready_static_effect(self):
        paths = [self.image(f"reference-{i}.png", bounds) for i, bounds in enumerate(
            [(424,32,856,608), (424,32,856,608), (440,32,872,608)])]
        mechanical = {"detected_shots": [{"id":"moving", "frames":[{"absolute_path":str(path)} for path in paths]}]}
        async def unexpected(*args, **kwargs):
            self.fail("unknown/moving canvas must not compile as a static inset")
        result = await prepare_layouts(unexpected, self.root, mechanical, [], self.root)
        self.assertEqual(result["layouts"], [])
        self.assertEqual(result["skipped"][0]["reason"], "unreadable or non-static outer canvas")
        mechanical["detected_shots"][0]["frames"].pop()
        with self.assertRaisesRegex(ValueError, "three ordered"):
            await prepare_layouts(unexpected, self.root, mechanical, [], self.root)


class NativeInsetExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.count = 0
        self.nodes = {}
        self.values = {}
        self.calls = []
        self.animation = False
        self.bad_write = False
        self.attrs = {"TOOLB_PassThrough": False, "TOOLI_Clip_Width": 3840, "TOOLI_Clip_Height": 2160, "TOOLI_Clip_Aspect": 1,
            "TOOLS_Clip_Path":"/unchanged.mp4","TOOLI_Clip_TrimIn":300,"TOOLI_Clip_TrimOut":2000,
            "TOOLB_Clip_Reverse":False,"TOOLB_Clip_Loop":False}
        measured = {"canvas": [1280,640], "bounds": [424,32,856,608], "matte_rgb": [185,187,189]}
        self.layout = {"cut_index": 1, "measured": measured, "projected": project_layout(measured,(1920,1080))}

    async def call(self, tool, action, params):
        self.calls.append((tool,action,copy.deepcopy(params)))
        if action == "get_unique_id": return {"id":"item"}
        if action == "get_comp_count": return {"count": self.count}
        if action == "add_comp":
            self.count += 1
            self.nodes = {"MediaIn1":{"name":"MediaIn1","type":"MediaIn","attrs":copy.deepcopy(self.attrs),"inputs":[]},
                          "MediaOut1":{"name":"MediaOut1","type":"MediaOut","attrs":{"TOOLB_PassThrough":False},
                                       "inputs":[{"id":"Input","connected_to":"MediaIn1"}]}}
            return {"success":True}
        if action == "probe_fusion_comp": return {"tools":copy.deepcopy(list(self.nodes.values()))}
        if action == "safe_add_tool":
            self.nodes[params["name"]] = {"name":params["name"],"type":params["tool_type"],"attrs":{"TOOLB_PassThrough":False},"inputs":[]}
            return {"success":True,"tool":self.nodes[params["name"]]}
        if action == "safe_set_inputs":
            results = {}
            for name,value in params["inputs"].items():
                self.values[(params["tool_name"],name)] = value
                native = {str(i):v for i,v in enumerate(value,1)} if isinstance(value,list) else value
                results[name] = {"success":True,"value": .5 if self.bad_write else native}
            return {"success":True,"results":results}
        if action == "safe_connect_tools":
            inputs = self.nodes[params["target_tool"]]["inputs"]
            inputs[:] = [p for p in inputs if p["id"] != params["input_name"]]
            inputs.append({"id":params["input_name"],"connected_to":params["source_tool"]})
            return {"success":True}
        if action == "get_input": return {"value":self.values[(params["tool_name"],params["input_name"])]}
        if action == "get_keyframes": return {"keyframes":[{"time":10,"value":.4}] if self.animation else []}
        if action in {"start_undo","end_undo"}: return {"success":True}
        self.fail(action)

    async def advanced(self, action, args, *, tool):
        self.assertEqual((tool,action),("fusion","to_api_calls"))
        return {"apiCalls":compiled_graph(args["spec"])}

    async def apply(self):
        records = []
        result = await apply_layouts(self.call,self.advanced,[self.layout],[{"timeline_item_id":"item"}],lambda rows:records.append(copy.deepcopy(rows)))
        self.assertEqual(records[0][0]["status"],"started")
        self.assertEqual(records[-1][0]["status"],"readback_verified_pending_picture_review")
        return result

    async def test_real_values_and_wiring_are_read_back_but_not_visually_approved(self):
        rows = await self.apply()
        self.assertEqual(rows[0]["source_dimensions"],[3840,2160])
        self.assertEqual(self.values[("MontageInset","Size")],.4)
        self.assertNotIn("visual_style_verified",rows[0])
        self.assertTrue(all(p["timeline_item"]["item_index"] == 0 for t,a,p in self.calls if t == "fusion_comp"))
        await verify_layouts(self.call,rows)

    async def test_existing_comp_is_preserved_without_mutation(self):
        self.count = 1
        with self.assertRaisesRegex(ValueError,"never overwritten"): await self.apply()
        self.assertFalse(any(a == "add_comp" for _,a,_ in self.calls))

    async def test_bad_write_keeps_attempt_and_closes_undo_without_retry(self):
        self.bad_write = True
        with self.assertRaisesRegex(ValueError,"matching readback"): await self.apply()
        self.assertEqual(self.count,1)
        self.assertEqual(self.calls[-1][1],"end_undo")
        self.assertEqual(sum(a == "add_comp" for _,a,_ in self.calls),1)

    async def test_changed_input_wiring_bypass_animation_or_dimensions_fails_readonly(self):
        rows = await self.apply()
        baseline = copy.deepcopy((self.nodes,self.values))
        for change in (lambda:self.values.__setitem__(("MontageInset","Size"),.8),
                       lambda:self.nodes["MediaOut1"]["inputs"][0].update(connected_to="MediaIn1"),
                       lambda:self.nodes["MontageWindow"]["attrs"].update(TOOLB_PassThrough=True),
                       lambda:setattr(self,"animation",True),
                       lambda:self.nodes["MediaIn1"]["attrs"].update(TOOLI_Clip_TrimIn=0),
                       lambda:self.values.__setitem__(("MontageInset","Angle"),90),
                       lambda:self.nodes["MediaIn1"]["attrs"].update(TOOLI_Clip_Width=1920)):
            self.nodes,self.values = copy.deepcopy(baseline)
            self.animation = False
            change()
            before = len(self.calls)
            with self.assertRaises(ValueError): await verify_layouts(self.call,rows)
            self.assertFalse(any(a.startswith("safe_") or a == "add_comp" for _,a,_ in self.calls[before:]))
