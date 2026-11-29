import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts import openmontage_preview as preview
from scripts import openmontage_style as style
from scripts import macos_app_bridge as bridge
from scripts.openmontage_resolve import plan_sha256
from tests import test_openmontage_style as style_fixtures


class OpenMontageStyleExecutionTests(unittest.IsolatedAsyncioTestCase):
    write_inputs = style_fixtures.OpenMontageStyleTests.write_inputs
    prepare = style_fixtures.OpenMontageStyleTests.prepare
    call = style_fixtures.OpenMontageStyleTests.call
    capture = style_fixtures.OpenMontageStyleTests.capture
    advanced = style_fixtures.OpenMontageStyleTests.advanced

    async def test_uniform_execution_rejects_inset_recipes_before_creating_a_duplicate(self):
        prepared = await self.prepare()
        prepared["layout_preparation"]["layouts"] = [{"cut_index": 1}]
        style.write_json(Path(prepared["receipt_path"]), prepared)
        style.write_json(self.job / "style-current.json", prepared)
        with self.assertRaisesRegex(ValueError, "cannot apply reference inset"):
            await self.execute(prepared)
        self.assertFalse(any(action == "duplicate" for _, action, _ in self.execution_calls))
        self.assertEqual(self.rows, [{"id": "working", "name": "Duplicate", "index": 1}])

    async def test_uniform_execution_records_the_policy_without_changing_timing_or_original(self):
        prepared = await self.prepare()
        before = copy.deepcopy(self.plan)
        result = await self.execute(prepared)
        self.assertEqual(result["framing_policy"], style.UNIFORM_FRAMING)
        self.assertEqual(result["applied_layouts"], [])
        self.assertFalse(result["layout_applied"])
        self.assertTrue(result["grade_applied"])
        child = self.workspace / "work" / result["styled_job_id"]
        receipt = json.loads((child / "resolve-receipt.json").read_text())
        self.assertEqual(receipt["style_variant"]["framing_policy"], style.UNIFORM_FRAMING)
        self.assertEqual(json.loads((child / "assembly-plan.json").read_text()), before)
        self.assertEqual(self.plan, before)
        self.assertFalse(result["final_film"])

    async def test_historical_preparation_executes_with_its_original_framing_policy(self):
        prepared = await self.prepare(framing_policy=style.REFERENCE_FRAMING)
        prepared.pop("framing_policy")
        style.write_json(Path(prepared["receipt_path"]), prepared)
        style.write_json(self.job / "style-current.json", prepared)
        result = await self.execute(prepared)
        self.assertEqual(result["framing_policy"], style.REFERENCE_FRAMING)
        self.assertEqual(result["status"], "styled_variant_pending_review")

    def setUp(self):
        style_fixtures.OpenMontageStyleTests.setUp(self)
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.sha = self.plan["plan_sha256"]
        self.receipt["openmontage_plan_sha256"] = self.sha
        self.current.update(name="Duplicate", start_timecode="00:00:04:04")
        self.receipt["source_timeline"].update(name="Original")
        self.live[1][0].update(frames=[{"record_frame": f} for f in (100, 112, 123)])
        self.write_inputs()
        self.base = {"nodes": [{"label": "Original WB", "enabled": True, "keyframed": False,
            "correctors": [{"parameters": [{"name": "temperature", "value": 450}]}],
            "params": {"temperature": 450}}]}
        self.trim = {"nodes": [{"label": "trim", "keyframed": False,
            "params": {"gain": {"r": 1.05, "g": 1., "b": .95, "master": 1.},
                       "offset": {"r": .01, "g": .01, "b": .01}, "saturation": 50}}]}
        self.rows = [{"id": "working", "name": "Duplicate", "index": 1}]
        self.parsed = {}
        self.merged = None
        self.version = None
        self.mutated = False
        self.bad_merge = False
        self.bad_readback = False
        self.apply_failure = False
        self.no_duplicate = False
        self.no_backup = False
        self.execution_calls = []

    async def execute_call(self, tool, action, params=None):
        self.execution_calls.append((tool, action, copy.deepcopy(params)))
        if action == "export_project":
            if not self.no_backup:
                Path(params["path"]).write_bytes(b"recoverable project")
            return {"success": True}
        if action == "duplicate":
            if not self.no_duplicate:
                self.rows.append({"id": "styled", "name": params["name"], "index": 2})
            return {"success": True}
        if action == "list":
            return {"timelines": copy.deepcopy(self.rows)}
        if action in {"open_page", "set_current"}:
            return {"success": True}
        if action == "get_page":
            return {"page": "edit"}
        if action == "get_items":
            return {"items": [{**row, "id": "styled-item"} for row in self.items]}
        if action == "get_unique_id":
            return {"id": "styled-item"}
        if action == "add_version":
            self.version = {"versionName": params["name"], "versionType": 0}
            return {"success": True}
        if action == "get_current_version":
            return {"version": self.version}
        if action == "safe_apply_drx":
            self.assertEqual(params["source"], "item")
            if "confirm_token" not in params:
                return {"status": "confirmation_required", "code": "CONFIRMATION_REQUIRED", "confirm_token": "one-live-token"}
            self.assertEqual(params["confirm_token"], "one-live-token")
            if self.apply_failure:
                return {"success": False}
            self.mutated = True
            return {"success": True}
        return await self.call(tool, action, params)

    async def execution_live(self, call, receipt):
        if receipt.get("style_variant"):
            current = {**self.current, "id": "styled", "name": self.rows[-1]["name"]}
            candidates = [{**candidate, "timeline_item_id": "styled-item"} for candidate in self.live[1]]
            return current, candidates, copy.deepcopy(self.live[2])
        return copy.deepcopy(self.live)

    async def export(self, call, advanced, candidate, folder, fps):
        folder.mkdir()
        path = folder / "grade.drx"
        path.write_text("<Grade/>")
        parsed = copy.deepcopy(self.merged if folder.name.startswith("applied") else self.base)
        if self.bad_readback and folder.name.startswith("applied"):
            parsed["nodes"][0]["params"]["temperature"] = 0
        self.parsed[str(path)] = parsed
        return path, parsed

    async def merge_advanced(self, action, args):
        if action == "parse":
            return copy.deepcopy(self.parsed.get(args["drxPath"], self.trim))
        self.assertEqual(action, "merge")
        self.assertEqual(args["newNodes"][0]["params"]["space"], "drx")
        self.assertNotIn("saturation", args["newNodes"][0]["params"])
        added = []
        for node in args["newNodes"]:
            parsed = {**copy.deepcopy(node), "keyframed": False}
            if "ofx" in node["params"]:
                parsed["ofxTools"] = [{"pluginId": style.GRAIN_PLUGIN, "enabled": True,
                    "instanceId": "OfxImageEffectContextFilter", "params": {
                        **copy.deepcopy(node["params"]["ofx"]["params"]),
                        "resolvefxVersion": node["params"]["ofx"]["options"]["version"]}}]
            added.append(parsed)
        self.merged = {"nodes": copy.deepcopy(self.base["nodes"]) + added}
        if self.bad_merge:
            self.merged["nodes"][0]["params"]["temperature"] = 0
        Path(args["outputPath"]).write_text("<PreservedMergedGrade/>")
        self.parsed[args["outputPath"]] = self.merged
        return {"outputPath": args["outputPath"]}

    async def test_texture_and_palette_are_appended_without_replacing_original_nodes(self):
        prepared = await self.prepare(texture_policy=style.SUBTLE_GRAIN)
        result = await self.execute(prepared)
        self.assertEqual(result["texture_policy"], style.SUBTLE_GRAIN)
        self.assertTrue(result["texture_applied"])
        self.assertEqual(len(self.merged["nodes"]), len(self.base["nodes"]) + 2)
        self.assertEqual(style.grade_content(self.merged)[:1], style.grade_content(self.base))
        child, _, receipt = preview.load_job(self.workspace, result["styled_plan_path"], self.sha)
        self.assertEqual(receipt["style_variant"]["texture_policy"], style.SUBTLE_GRAIN)
        self.assertEqual(receipt["style_variant"]["texture_count"], 1)
        self.assertIsNone(preview.checked_picture(child, receipt))
        self.assertFalse(result["visual_style_verified"])
        self.assertFalse(result["final_film"])

    async def test_palette_skip_can_still_create_a_texture_only_version(self):
        self.skip = True
        prepared = await self.prepare(texture_policy=style.SUBTLE_GRAIN)
        result = await self.execute(prepared)
        self.assertFalse(result["grade_applied"])
        self.assertTrue(result["texture_applied"])
        self.assertEqual(len(self.merged["nodes"]), len(self.base["nodes"]) + 1)
        self.assertFalse(result["applied"][0]["color_applied"])
        self.assertTrue(result["applied"][0]["texture_applied"])

    async def test_altered_texture_recipe_stops_before_backup_or_duplicate(self):
        prepared = await self.prepare(texture_policy=style.SUBTLE_GRAIN)
        prepared["texture_preparation"]["node"]["params"]["ofx"]["params"]["GrainStrength"] = 2
        style.write_json(Path(prepared["receipt_path"]), prepared)
        style.write_json(self.job / "style-current.json", prepared)
        with self.assertRaisesRegex(ValueError, "exact texture recipe"):
            await self.execute(prepared)
        self.assertFalse(any(action in {"duplicate", "export_project", "safe_apply_drx"}
            for _, action, _ in self.execution_calls))

    async def test_dropped_grain_does_not_publish_a_texture_version(self):
        prepared = await self.prepare(texture_policy=style.SUBTLE_GRAIN)
        original = self.merge_advanced
        async def dropping(action, args):
            reply = await original(action, args)
            if action == "parse" and "merged-grades" in args["drxPath"]:
                reply["nodes"][-1].pop("ofxTools")
            return reply
        with patch.object(self, "merge_advanced", side_effect=dropping):
            with self.assertRaisesRegex(ValueError, "enabled native Film Grain"):
                await self.execute(prepared)
        failure = json.loads((self.job / "style-execution-current.json").read_text())
        self.assertEqual(failure["status"], "failed_requires_inspection")
        self.assertFalse(Path(failure["styled_plan_path"]).exists())

    async def grades(self, call, candidates):
        return [{**self.graph, "item": {**self.graph["item"], "id": candidate["timeline_item_id"]}}
                for candidate in candidates]

    async def execute(self, prepared, *, new_variant_after_failure=False, new_variant_after_completion=False):
        with (patch.object(style, "reference_inputs", return_value=(self.mechanical, self.review)),
              patch.object(style, "inspect_live", side_effect=self.execution_live),
              patch.object(style, "read_grades", side_effect=self.grades),
              patch.object(style, "capture_frames", side_effect=self.capture),
              patch.object(style, "export_clip_grade", side_effect=self.export),
              patch("scripts.openmontage_audio.audio_tracks", new=AsyncMock(return_value=[])),
              patch("scripts.openmontage_audio.source_snapshot", new=AsyncMock(return_value={"original": True}))):
            return await style.execute_style(self.execute_call, self.merge_advanced, self.workspace, self.job,
                self.plan, self.receipt, self.sha, prepared["receipt_path"], new_variant_after_failure=new_variant_after_failure,
                new_variant_after_completion=new_variant_after_completion)

    async def test_completed_child_is_preserved_and_requires_explicit_fresh_revision(self):
        prepared = await self.prepare()
        original = await self.execute(prepared)
        child = Path(original["styled_plan_path"]).parent
        protected = {p.name:p.read_bytes() for p in child.glob("*.json")}
        with patch.object(preview,"final_state", return_value={"final_status":"rendered_pending_review"}):
            with self.assertRaisesRegex(ValueError,"completed child"):
                await self.execute(prepared,new_variant_after_completion=True)
        with patch.object(preview,"final_state", return_value={"final_status":"completed"}):
            state = style.execution_state(self.job,self.sha)
            self.assertEqual(state["style_execution_status"],"style_completed")
            self.assertTrue(state["style_reprepare_required"])
            with self.assertRaisesRegex(ValueError,"fresh scene-palette"):
                await self.execute(prepared,new_variant_after_completion=True)
            fresh = await self.prepare()
            self.assertFalse(style.execution_state(self.job,self.sha)["style_reprepare_required"])
            with self.assertRaisesRegex(ValueError,"no previous mutation"):
                await self.execute(fresh)
            result = await self.execute(fresh,new_variant_after_completion=True)
        self.assertNotEqual(result["styled_job_id"],original["styled_job_id"])
        self.assertEqual(result["previous_completed_receipt_path"],original["receipt_path"])
        for name,data in protected.items(): self.assertEqual((child/name).read_bytes(),data)
        new_child = Path(result["styled_plan_path"]).parent
        self.assertFalse((new_child/"final-review-current.json").exists())
        self.assertIsNone(preview.checked_picture(new_child,json.loads((new_child/"resolve-receipt.json").read_text())))

    async def test_layout_only_execution_publishes_new_pending_picture_not_color_success(self):
        from PIL import Image
        from tests.test_openmontage_reference_layout import compiled_graph
        for frame in self.mechanical["detected_shots"][0]["frames"]:
            picture = Image.new("RGB",(128,72),"gray")
            picture.paste("blue",(44,4,84,68))
            picture.save(frame["absolute_path"])
        transform = {"RotationAngle":0,"FlipX":False,"FlipY":False,"ZoomX":1,"ZoomY":1,"Pan":0,"Tilt":0}
        self.live[2][0]["transform"] = transform
        self.checked["candidates"][0]["picture_repair"]["transform_after"] = transform
        style.write_json(Path(self.receipt["picture_check_receipt"]),self.checked)
        async def advanced(action,args,*,tool): return {"apiCalls":compiled_graph(args["spec"])}
        with patch.object(self,"advanced",side_effect=advanced):
            prepared = await self.prepare(framing_policy=style.REFERENCE_FRAMING)
        self.assertEqual(prepared["grades"],[])
        original_call = self.execute_call
        async def native(tool,action,params=None):
            if action == "get_comp_count": return {"count":0}
            return await original_call(tool,action,params)
        with (patch.object(self,"execute_call",side_effect=native),
              patch("scripts.openmontage_reference_layout.apply_layouts",new=AsyncMock(return_value=[
                  {"cut_index":1,"status":"readback_verified_pending_picture_review"}])) as apply):
            result = await self.execute(prepared)
        self.assertFalse(result["grade_applied"])
        self.assertTrue(result["layout_applied"])
        self.assertFalse(result["visual_style_verified"])
        child,_,receipt = preview.load_job(self.workspace,result["styled_plan_path"],self.sha)
        self.assertIsNone(preview.checked_picture(child,receipt))
        self.assertTrue(all(row["layout_applied"] and not row["applied"] for row in style.comparison_state(child,receipt,self.sha)["style_comparison_frames"]))
        apply.assert_awaited_once()

    async def test_variant_preserves_old_job_and_grade_and_stays_pending_review(self):
        prepared = await self.prepare()
        old = {path.name: path.read_bytes() for path in self.job.glob("*.json")}
        result = await self.execute(prepared)
        self.assertEqual(result["status"], "styled_variant_pending_review")
        self.assertTrue(result["grade_applied"])
        self.assertFalse(result["visual_style_verified"])
        self.assertFalse(result["final_film"])
        self.assertTrue(self.mutated)
        for name, data in old.items():
            self.assertEqual((self.job / name).read_bytes(), data)
        child, plan, receipt = preview.load_job(self.workspace, result["styled_plan_path"], self.sha)
        self.assertEqual(plan, self.plan)
        self.assertEqual(receipt["source_timeline"]["id"], "working")
        self.assertEqual(receipt["working_timeline"]["id"], "styled")
        self.assertIsNone(preview.checked_picture(child, receipt))
        self.assertEqual(preview.preview_state(child, receipt, self.sha)["picture_check_status"], "pending")
        comparisons = style.comparison_state(child, receipt, self.sha)["style_comparison_frames"]
        self.assertEqual(len(comparisons), 3)
        self.assertTrue(all(row["applied"] for row in comparisons))
        self.assertFalse(any(action in {"append_to_timeline", "safe_execute_delivery", "set_setting"}
                             for _, action, _ in self.execution_calls))
        self.assertEqual(sum(action == "duplicate" for _, action, _ in self.execution_calls), 1)
        with self.assertRaisesRegex(ValueError, "no previous mutation"):
            await self.execute(prepared)

    async def animated_preparation(self):
        from tests import test_openmontage_reference_animation as animation_fixtures
        transform = {"RotationAngle": 0, "FlipX": False, "FlipY": False, "ZoomX": 1, "ZoomY": 1, "Pan": 0, "Tilt": 0}
        self.live[2][0]['transform'] = transform
        self.checked['candidates'][0]['picture_repair']['transform_after'] = transform
        style.write_json(Path(self.receipt['picture_check_receipt']), self.checked)
        shot = self.mechanical['detected_shots'][0]
        shot.update(in_seconds=0, out_seconds=4)
        from PIL import Image
        for frame, width in zip(shot['frames'], [32, 48, 64]):
            frame['time_seconds'] = frame['index']
            picture = Image.new('RGB', (128, 72), 'gray')
            height = width * 3 // 4
            picture.paste('blue', (64-width//2, 36-height//2, 64+width//2, 36+height//2))
            picture.save(frame['absolute_path'])
        async def advanced(action, args, *, tool):
            return {'apiCalls': animation_fixtures.animated_calls(args['spec'])}
        with patch.object(self, 'advanced', side_effect=advanced):
            return await self.prepare(framing_policy=style.ANIMATED_REFERENCE_FRAMING)

    async def position_preparation(self):
        from tests.test_openmontage_reference_position import compiled as position_calls
        transform = {"RotationAngle": 0, "FlipX": False, "FlipY": False, "ZoomX": 1, "ZoomY": 1, "Pan": 0, "Tilt": 0}
        self.live[2][0]['transform'] = transform
        self.checked['candidates'][0]['picture_repair']['transform_after'] = transform
        style.write_json(Path(self.receipt['picture_check_receipt']), self.checked)
        shot = self.mechanical['detected_shots'][0]
        shot.update(in_seconds=0, out_seconds=4)
        from PIL import Image
        for frame, center in zip(shot['frames'], [32, 64, 96]):
            frame['time_seconds'] = frame['index']
            picture = Image.new('RGB', (128,72), 'gray')
            picture.paste('blue', (center-16,24,center+16,48))
            picture.save(frame['absolute_path'])
        async def advanced(action, args, *, tool):
            return {'apiCalls': position_calls(args['spec'])}
        with patch.object(self, 'advanced', side_effect=advanced):
            return await self.prepare(framing_policy=style.POSITION_REFERENCE_FRAMING)

    async def test_animation_execution_dispatches_only_explicit_new_recipe_and_preserves_pending_review(self):
        prepared = await self.animated_preparation()
        self.assertEqual(prepared['grades'], [])
        original_call = self.execute_call
        async def native(tool, action, params=None):
            if action == 'get_comp_count': return {'count': 0}
            return await original_call(tool, action, params)
        with (patch.object(self, 'execute_call', side_effect=native),
              patch('scripts.openmontage_reference_animation.apply_animated_layouts', new=AsyncMock(return_value=[
                  {'cut_index': 1, 'status': 'readback_verified_pending_picture_review',
                   'animation_policy': 'sampled_centered_inset_scale_fusion_v1'}])) as apply):
            result = await self.execute(prepared)
        apply.assert_awaited_once()
        self.assertEqual(result['framing_policy'], style.ANIMATED_REFERENCE_FRAMING)
        self.assertTrue(result['layout_applied'])
        self.assertFalse(result['grade_applied'])
        self.assertFalse(result['visual_style_verified'])
        child, _, receipt = preview.load_job(self.workspace, result['styled_plan_path'], self.sha)
        self.assertIsNone(preview.checked_picture(child, receipt))
        self.assertEqual(receipt['style_variant']['layout_readback'][0]['animation_policy'],
            'sampled_centered_inset_scale_fusion_v1')

    async def test_animation_recipe_tampering_is_rejected_before_duplicate(self):
        prepared = await self.animated_preparation()
        prepared['layout_preparation']['layouts'][0]['samples'][0]['shot_fraction'] = .1
        style.write_json(Path(prepared['receipt_path']), prepared)
        style.write_json(self.job / 'style-current.json', prepared)
        with self.assertRaisesRegex(ValueError, 'animation changed'):
            await self.execute(prepared)
        self.assertFalse(any(action == 'duplicate' for _, action, _ in self.execution_calls))

    async def test_position_execution_dispatches_only_explicit_output_space_recipe(self):
        prepared = await self.position_preparation()
        original_call = self.execute_call
        async def native(tool, action, params=None):
            if action == 'get_comp_count': return {'count': 0}
            return await original_call(tool, action, params)
        with (patch.object(self, 'execute_call', side_effect=native),
              patch('scripts.openmontage_reference_position.apply_position_layouts', new=AsyncMock(return_value=[
                  {'cut_index':1, 'status':'readback_verified_pending_picture_review',
                   'position_policy':'sampled_output_inset_position_fusion_v1'}])) as apply):
            result = await self.execute(prepared)
        apply.assert_awaited_once()
        self.assertEqual(result['framing_policy'], style.POSITION_REFERENCE_FRAMING)
        self.assertTrue(result['layout_applied'])
        self.assertFalse(result['visual_style_verified'])
        child, _, receipt = preview.load_job(self.workspace, result['styled_plan_path'], self.sha)
        self.assertIsNone(preview.checked_picture(child, receipt))
        self.assertEqual(receipt['style_variant']['layout_readback'][0]['position_policy'],
            'sampled_output_inset_position_fusion_v1')

    async def test_unvalidated_layout_stops_before_backup_or_duplicate(self):
        prepared = await self.prepare()
        prepared["layout_preparation"] = {"status":"prepared_pending_bridge_validation", "layouts":[{"cut_index":1}]}
        style.write_json(Path(prepared["receipt_path"]), prepared)
        style.write_json(self.job / "style-current.json", prepared)
        with self.assertRaisesRegex(ValueError, "Fusion"):
            await self.execute(prepared)
        self.assertEqual(self.execution_calls, [])
        self.assertFalse((self.job / "style-execution-current.json").exists())

    async def test_merged_grade_loss_or_live_readback_mismatch_never_publishes_job(self):
        for field in ("bad_merge", "bad_readback", "apply_failure", "no_duplicate", "no_backup"):
            with self.subTest(field=field):
                prepared = await self.prepare()
                setattr(self, field, True)
                with self.assertRaises(ValueError):
                    await self.execute(prepared)
                current = json.loads((self.job / "style-execution-current.json").read_text())
                self.assertEqual(current["status"], "failed_requires_inspection")
                self.assertFalse(Path(current["styled_plan_path"]).exists())
                with self.assertRaises(ValueError):
                    await self.execute(prepared)
                (self.job / "style-execution-current.json").unlink()
                setattr(self, field, False)
                self.rows = self.rows[:1]

    async def test_changed_picture_or_imported_audio_stops_before_backup_or_duplicate(self):
        prepared = await self.prepare()
        self.live[2][0]["transform"]["RotationAngle"] = 180
        with self.assertRaisesRegex(ValueError, "picture or pipeline"):
            await self.execute(prepared)
        self.assertFalse(self.execution_calls)
        self.live[2][0]["transform"]["RotationAngle"] = 0
        with (patch.object(style, "reference_inputs", return_value=(self.mechanical, self.review)),
              patch.object(style, "inspect_live", side_effect=self.execution_live),
              patch.object(style, "read_grades", side_effect=self.grades),
              patch("scripts.openmontage_audio.audio_tracks", new=AsyncMock(return_value=[{"items": [{}]}]))):
            with self.assertRaisesRegex(ValueError, "配乐"):
                await style.execute_style(self.execute_call, self.merge_advanced, self.workspace, self.job,
                    self.plan, self.receipt, self.sha, prepared["receipt_path"])
        self.assertFalse((self.job / "style-execution-current.json").exists())

    async def test_explicit_failure_recovery_creates_another_job_and_preserves_failure(self):
        prepared = await self.prepare()
        self.apply_failure = True
        with self.assertRaises(ValueError):
            await self.execute(prepared)
        failed = json.loads((self.job / "style-execution-current.json").read_text())
        old_path = Path(failed["receipt_path"])
        old_bytes = old_path.read_bytes()
        self.apply_failure = False
        result = await self.execute(prepared, new_variant_after_failure=True)
        self.assertNotEqual(result["styled_job_id"], failed["styled_job_id"])
        self.assertEqual(old_path.read_bytes(), old_bytes)
        self.assertEqual(result["previous_failed_receipt_path"], str(old_path))
        with self.assertRaises(ValueError):
            await self.execute(prepared, new_variant_after_failure=True)

    def test_raw_calibrated_trim_rejects_nonfinite_out_of_bounds_and_keyframes(self):
        node = style.trim_node(self.trim, "reference")
        self.assertEqual(set(node["params"]), {"space", "gain", "offset"})
        for field, value in (("gain", 1.2), ("offset", .08), ("gain", float("nan")), ("offset", True)):
            changed = copy.deepcopy(self.trim)
            changed["nodes"][0]["params"][field]["r"] = value
            with self.assertRaises(ValueError):
                style.trim_node(changed, "reference")
        changed = copy.deepcopy(self.trim)
        changed["nodes"][0]["keyframed"] = True
        with self.assertRaises(ValueError):
            style.trim_node(changed, "reference")

    def test_merger_auto_labels_do_not_change_original_grading_content(self):
        original = copy.deepcopy(self.base)
        original["nodes"][0]["label"] = ""
        merged = copy.deepcopy(original)
        merged["nodes"][0]["label"] = "Existing Node 2"
        self.assertEqual(style.grade_content(original), style.grade_content(merged))
        merged["nodes"][0]["params"]["temperature"] = 0
        self.assertNotEqual(style.grade_content(original), style.grade_content(merged))

    def test_native_reexport_accepts_only_observed_exact_identity_defaults(self):
        expected = copy.deepcopy(self.trim)
        expected["nodes"][0].update(enabled=True, correctors=[])
        actual = copy.deepcopy(expected)
        matrix = {"_fields": [], "F10": {"_fields": [], **{f"F{i}": value for i, value in enumerate(style.IDENTITY_MATRIX, 1)}}}
        actual["nodes"][0]["params"]["softMatrix"] = style.IDENTITY_MATRIX[:]
        actual["nodes"][0]["correctors"] = [{"type": 2, "enabled": True, "parameters": [
            {"id": 2284847153, "name": "observed neutral matrix", "value": matrix}]}]
        self.assertEqual(style.native_grade_content(expected), style.native_grade_content(actual))
        self.assertNotEqual(style.grade_content(expected), style.grade_content(actual))
        for mutation in (
            lambda row: row["params"]["softMatrix"].__setitem__(0, .99),
            lambda row: row["correctors"][0]["parameters"][0]["value"]["F10"].__setitem__("F1", .99),
            lambda row: row["correctors"][0]["parameters"][0].update(id=1234567),
            lambda row: row["correctors"][0].update(enabled=False),
            lambda row: row["params"]["gain"].update(r=.92)):
            changed = copy.deepcopy(actual)
            mutation(changed["nodes"][0])
            self.assertNotEqual(style.native_grade_content(expected), style.native_grade_content(changed))
        self.assertEqual(actual["nodes"][0]["params"]["softMatrix"], style.IDENTITY_MATRIX)

    def test_confirmation_parser_preserves_only_the_specific_live_drx_gate(self):
        gate = {"error": {"code": "CONFIRMATION_REQUIRED", "category": "pending_user_decision"},
                "status": "confirmation_required", "confirm_token": "token"}
        response = SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=json.dumps(gate))])
        self.assertEqual(style.style_tool_json(response, "timeline_item_color", "safe_apply_drx"), gate)
        for tool, action in (("timeline", "duplicate"), ("timeline_item_color", "add_version")):
            with self.assertRaises(ValueError):
                style.style_tool_json(response, tool, action)
        gate["error"]["code"] = "DRX_NOT_FOUND"
        response.content[0].text = json.dumps(gate)
        with self.assertRaises(ValueError):
            style.style_tool_json(response, "timeline_item_color", "safe_apply_drx")

    def test_execution_bridge_closed_shape(self):
        for command in ("execute_openmontage_style","new_openmontage_style_variant_after_completion"):
            with self.assertRaisesRegex(ValueError, "exact job"):
                bridge._command({"command": command, "params": {
                    "workspace_root": str(self.workspace), "plan_path": str(self.plan_path), "plan_sha256": self.sha,
                    "style_receipt_path": "/old.json", "arbitrary_drx": "/unapproved.drx"}})

    async def test_gallery_export_uses_real_timeline_markers_and_exact_clip(self):
        output = self.workspace / "export-native-grade"
        calls = []
        async def native(tool, action, params=None):
            calls.append((tool, action, params))
            if tool == "timeline_markers":
                if action == "set_current_timecode":
                    self.assertEqual(params["timecode"], "01:00:00:49")
                    return {"success": True}
                self.assertEqual(action, "get_current_video_item")
                return {"id": "exact-item"}
            self.assertEqual((tool, action), ("gallery_stills", "grab_and_export"))
            self.assertFalse(params["cleanup"])
            self.assertTrue(params["delete_after"])
            drx = output / "original.drx"
            drx.write_text("<original/>")
            return {"files": [{"path": str(drx)}]}
        advanced = AsyncMock(return_value=self.base)
        candidate = {"timeline_item_id": "exact-item", "frames": [{}, {"record_frame": 216049}, {}]}
        path, parsed = await style.export_clip_grade(native, advanced, candidate, output, 59.94)
        self.assertEqual(path.parent, output)
        self.assertEqual(parsed, self.base)
        advanced.assert_awaited_once_with("parse", {"drxPath": str(path)})

    async def test_visible_rejection_preserves_applied_grade_and_requires_new_preparation(self):
        prepared = await self.prepare()
        result = await self.execute(prepared)
        child, _, receipt = preview.load_job(self.workspace, result["styled_plan_path"], self.sha)
        original = (child / "style-variant-operation.json").read_bytes()
        calls = copy.deepcopy(self.execution_calls)
        decision = style.reject_style(self.workspace, result["styled_plan_path"], self.sha,
            "Town, snow and sea show a strong magenta cast absent from the original frame.")
        self.assertEqual(decision["status"], "style_rejected")
        self.assertEqual((child / "style-variant-operation.json").read_bytes(), original)
        self.assertEqual(self.execution_calls, calls)
        self.assertIsNone(preview.checked_picture(child, receipt))
        with self.assertRaisesRegex(ValueError, "rejected style"):
            preview.load_picture_review(child, self.sha, [])
        state = style.execution_state(self.job, self.sha)
        self.assertEqual(state["style_execution_status"], "style_rejected")
        self.assertTrue(state["style_reprepare_required"])
        with self.assertRaisesRegex(ValueError, "fresh scene-palette"):
            await self.execute(prepared, new_variant_after_failure=True)
        self.assertEqual(self.execution_calls, calls)
        fresh = await self.prepare()
        self.assertNotEqual(fresh["receipt_path"], prepared["receipt_path"])
        self.assertFalse(style.execution_state(self.job, self.sha).get("style_reprepare_required", False))
        new_result = await self.execute(fresh, new_variant_after_failure=True)
        self.assertNotEqual(new_result["styled_job_id"], result["styled_job_id"])
        self.assertEqual((child / "style-variant-operation.json").read_bytes(), original)

    async def test_rejection_requires_exact_unaccepted_variant_and_real_observation(self):
        with self.assertRaisesRegex(ValueError, "unaccepted styled variant"):
            style.reject_style(self.workspace, str(self.plan_path), self.sha, "visible magenta cast")
        result = await self.execute(await self.prepare())
        child = Path(result["styled_plan_path"]).parent
        for observation in ("", "bad", None):
            with self.assertRaisesRegex(ValueError, "actual visible"):
                style.reject_style(self.workspace, result["styled_plan_path"], self.sha, observation)
        (child / "final-current.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "before final export"):
            style.reject_style(self.workspace, result["styled_plan_path"], self.sha, "magenta in snow and sea")

    async def test_old_skin_gated_preparation_cannot_be_applied_by_new_code(self):
        prepared = await self.prepare()
        prepared.pop("matching_policy")
        style.write_json(Path(prepared["receipt_path"]), prepared)
        style.write_json(self.job / "style-current.json", prepared)
        with self.assertRaisesRegex(ValueError, "fresh scene-palette"):
            await self.execute(prepared)
        self.assertFalse(self.execution_calls)

    def test_rejection_bridge_rejects_extra_or_cross_plan_inputs(self):
        with self.assertRaisesRegex(ValueError, "exact job"):
            bridge._command({"command": "reject_openmontage_style", "params": {
                "workspace_root": str(self.workspace), "plan_path": str(self.plan_path),
                "plan_sha256": self.sha, "observation": "actual magenta cast", "approved": True}})

    async def test_styled_picture_confirmation_requires_color_observations_and_complete_pairs(self):
        prepared = await self.prepare()
        result = await self.execute(prepared)
        child, _, receipt = preview.load_job(self.workspace, result["styled_plan_path"], self.sha)
        reviews = [{"path": row["path"], "observation": "sea chroma and shadow detail acceptable, upright full canvas",
            "orientation_correct": True, "mirror_checked": True, "framing_acceptable": True}
            for row in result["after_frames"]]
        with self.assertRaises(ValueError):
            preview.load_picture_review(child, self.sha, reviews)
        for row in reviews:
            row["color_acceptable"] = True
        self.assertEqual(len(preview.load_picture_review(child, self.sha, reviews)[0]["frames"]), 3)
        reviews[1]["color_acceptable"] = False
        with self.assertRaises(ValueError):
            preview.load_picture_review(child, self.sha, reviews)
        # A fresh capture of the same geometry/time must use the fresh after path,
        # while a changed repair geometry must not inherit the old comparison.
        pointer = json.loads((child / "preview-current.json").read_text())
        fresh_path = Path(pointer["frames"][0]["path"]).with_name("fresh.png")
        fresh_path.write_bytes(b"fresh")
        pointer["frames"][0]["path"] = str(fresh_path)
        style.write_json(child / "preview-current.json", pointer)
        self.assertEqual(style.comparison_state(child, receipt, self.sha)["style_comparison_frames"][0]["path"], str(fresh_path))
        pointer["review_geometry"][0]["transform"]["RotationAngle"] = 180
        style.write_json(child / "preview-current.json", pointer)
        self.assertEqual(style.comparison_state(child, receipt, self.sha)["style_comparison_frames"], [])
