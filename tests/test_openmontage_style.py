import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from scripts import openmontage_style as style
from scripts import macos_app_bridge as bridge
from tests import test_openmontage_preview as fixtures


class OpenMontageStyleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.OpenMontagePreviewTests.setUp(self)
        self.checked = fixtures.OpenMontagePreviewTests.check_picture(self)
        self.plan["reference_style_binding"] = {"mode": "remake"}
        self.mechanical = {"detected_shots": [{"id": "shot-1", "frames": []}]}
        for index in range(3):
            image = self.workspace / f"reference-{index}.png"
            Image.new("RGB", (128, 72), (90 + index * 15, 170, 210)).save(image)
            self.mechanical["detected_shots"][0]["frames"].append({"absolute_path": str(image), "index": index + 1})
        self.review = {"shots": [{"shot_id": "shot-1", "lighting": "cool daylight",
            "frame_reads": [{"observation": f"visible shore at temporal frame {i}"} for i in range(3)]}]}
        self.live = (self.current, [{"timeline_item_id": "item"}], [{"transform": {"RotationAngle": 0}, "crop": {}}])
        self.settings = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 (Scene)",
            "colorSpaceOutput": "Rec.709 (Scene)", "colorSpaceTimelineGamma": "", "colorSpaceOutputGamma": "",
            "isAutoColorManage": "0", "hdrMasteringOn": "0", "hdrDolbyControlsOn": "0",
            "hdr10PlusControlsOn": "0", "separateColorSpaceAndGamma": "0"}
        self.graph = {"item": {"id": "item", "versions": {"local": ["Version 1"]}, "node_graph": {"count": 1}}}
        self.timeline_setting = "0"
        self.skip = False
        self.invalid_match = None
        self.capture_changes = None
        self.matcher_calls = []
        self.frames = []

    def write_inputs(self):
        fixtures.OpenMontagePreviewTests.write_inputs(self)

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "project_settings_snapshot":
            return {"settings": copy.deepcopy(self.settings)}
        if action == "get_setting":
            return {"settings": self.timeline_setting}
        if action == "grade_boundary_report":
            return copy.deepcopy(self.graph)
        raise AssertionError("unexpected live call " + action)

    async def capture(self, call, candidates, timeline_id, output):
        self.frames = []
        for index in range(3):
            image = output / f"frame-{index}.png"
            Image.new("RGB", (128, 72), (80, 140 + index * 15, 210)).save(image)
            self.frames.append({"path": str(image), "cut_index": 1, "record_frame": 100 + index * 11})
        if self.capture_changes:
            self.capture_changes()
        return copy.deepcopy(self.frames)

    async def advanced(self, action, args):
        self.matcher_calls.append((action, args))
        if action == "generate":
            Path(args["outputPath"]).write_text("<Texture/>")
            return {"outputPath": args["outputPath"]}
        if action == "parse":
            if Path(args["drxPath"]).name == "texture.drx":
                return {"nodes": [{"ofxTools": [{"pluginId": style.GRAIN_PLUGIN, "enabled": True,
                    "instanceId": "OfxImageEffectContextFilter",
                    "params": {**style.texture_node(style.SUBTLE_GRAIN)["params"]["ofx"]["params"],
                        "resolvefxVersion": "3.3"}}]}]}
            return {"nodes": [{"label": "reference trim"}]}
        self.assertEqual(action, "match_to_reference")
        drx = Path(args["outDir"]) / "cut-1_matchref.drx"
        drx.write_text("<DaVinciResolve><trim/></DaVinciResolve>")
        result = {"gradeCount": 0 if self.skip else 1, "warnings": [],
            "skipped": [{"id": "cut-1", "reason": "target has no skin pixels to match"}] if self.skip else [],
            "grades": [] if self.skip else [{"id": "cut-1", "drxPath": str(drx), "correctionPct": 10}]}
        if self.invalid_match:
            self.invalid_match(result)
        return result

    async def prepare(self, live=None, *, framing_policy=style.UNIFORM_FRAMING, texture_policy=style.NO_TEXTURE):
        with (patch.object(style, "reference_inputs", return_value=(self.mechanical, self.review)),
              patch.object(style, "reference_color", return_value={"color_transfer": "bt709"}),
              patch.object(style, "inspect_live", new=AsyncMock(side_effect=live or [self.live, self.live])),
              patch.object(style, "capture_frames", side_effect=self.capture)):
            return await style.prepare_style(self.call, self.advanced, self.workspace, self.job,
                self.plan, self.receipt, self.sha, framing_policy=framing_policy, texture_policy=texture_policy)

    async def test_preparation_uses_existing_matcher_and_never_applies_grades(self):
        before = (self.job / "resolve-receipt.json").read_bytes()
        result = await self.prepare()
        self.assertEqual(result["status"], "style_prepared_pending_execution")
        self.assertFalse(result["grade_applied"])
        self.assertFalse(result["visual_style_verified"])
        self.assertFalse(result["final_film"])
        self.assertEqual(result["pairs"][0]["reference"], self.mechanical["detected_shots"][0]["frames"][1]["absolute_path"])
        self.assertEqual(result["pairs"][0]["png"], self.frames[1]["path"])
        action, options = self.matcher_calls[0]
        self.assertEqual(action, "match_to_reference")
        self.assertEqual(options["clampGain"], [0.9, 1.1])
        self.assertEqual(options["clampOffset"], [-0.015, 0.015])
        self.assertFalse(options["skinGate"])
        self.assertEqual(result["matching_policy"], style.MATCHING_POLICY)
        self.assertTrue(options["lumaPreserve"])
        self.assertEqual((self.job / "resolve-receipt.json").read_bytes(), before)
        self.assertFalse(any(action in {"safe_apply_drx", "duplicate", "append_to_timeline", "set_setting", "safe_execute_delivery"}
                             for _, action, _ in self.calls))
        self.assertEqual(style.style_state(self.job, self.sha)["style_ready_count"], 1)

    async def test_grade_readback_uses_raw_item_indices_across_transition_entries(self):
        candidates = [{"timeline_item_id": "left", "item_index": 0},
            {"timeline_item_id": "right", "item_index": 2}]
        calls = []
        async def call(tool, action, params):
            calls.append((tool, action, params))
            return {"item": {"id": {0: "left", 1: "transition", 2: "right"}[params["item_index"]]}}
        rows = await style.read_grades(call, candidates)
        self.assertEqual([row["item"]["id"] for row in rows], ["left", "right"])
        self.assertEqual([params["item_index"] for _, _, params in calls], [0, 2])
        candidates[1]["item_index"] = 1
        with self.assertRaisesRegex(ValueError, "grade locator changed"):
            await style.read_grades(call, candidates)

    def test_pipeline_rejects_hdr_aces_managed_missing_or_timeline_override(self):
        self.assertEqual(style.supported_pipeline(self.settings, {"useCustomSettings": "0"})["colorScienceMode"], "davinciYRGB")
        for key, value in [("colorScienceMode", "aces"), ("colorSpaceTimeline", "Rec.2020 ST2084 1000 nit"),
            ("colorSpaceOutput", "Rec.2100 HLG"), ("hdrMasteringOn", "1"), ("hdrDolbyControlsOn", "1"),
            ("hdr10PlusControlsOn", "1"), ("isAutoColorManage", "1"), ("separateColorSpaceAndGamma", "1")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                style.supported_pipeline({**self.settings, key: value}, {"useCustomSettings": "0"})
        for timeline in ({"useCustomSettings": "1"}, {}):
            with self.assertRaises(ValueError):
                style.supported_pipeline(self.settings, timeline)
        missing = copy.deepcopy(self.settings)
        missing.pop("hdrMasteringOn")
        with self.assertRaises(ValueError):
            style.supported_pipeline(missing, {"useCustomSettings": "0"})

    def test_reference_hdr_hlg_and_missing_color_tags_are_not_display_references(self):
        mechanical = {"reference_file": {"absolute_path": "/local/reference.mov"}}
        good = {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}
        for tags in (good, {**good, "color_transfer": "smpte2084"}, {**good, "color_transfer": "arib-std-b67"}, {}):
            with patch.object(style.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": [tags]}))) as run:
                if tags == good:
                    self.assertEqual(style.reference_color(mechanical), good)
                else:
                    with self.assertRaisesRegex(ValueError, "SDR BT.709"):
                        style.reference_color(mechanical)
                self.assertEqual(run.call_args.args[0][-1], "/local/reference.mov")
                self.assertEqual(run.call_args.kwargs["timeout"], 30)

    async def test_missing_picture_or_changed_geometry_stops_before_artifact_or_matcher(self):
        for change in (lambda: self.checked.update(success=False),
                       lambda: self.live[2][0]["transform"].update(RotationAngle=180)):
            with self.subTest(change=change):
                with patch.object(style, "checked_picture", return_value=None):
                    with self.assertRaisesRegex(ValueError, "picture checks"):
                        await self.prepare()
                self.assertFalse(list(self.job.glob("style-*")))
        changed = copy.deepcopy(self.live)
        changed[2][0]["transform"]["RotationAngle"] = 180
        with self.assertRaisesRegex(ValueError, "geometry changed"):
            await self.prepare(live=[changed])
        self.assertFalse(self.matcher_calls)

    async def test_skip_is_unavailable_not_identity_grade_success(self):
        self.skip = True
        result = await self.prepare()
        self.assertEqual(result["status"], "style_unavailable")
        self.assertEqual(result["grades"], [])
        self.assertEqual(len(result["skipped"]), 1)
        self.assertFalse(result["grade_applied"])

    async def test_matted_and_unknown_frames_are_not_sent_to_whole_frame_matcher(self):
        with patch.object(style, "detect_frame_canvas_layout", return_value="portrait_insert"):
            result = await self.prepare(framing_policy=style.REFERENCE_FRAMING)
        self.assertEqual(result["status"], "style_unavailable")
        self.assertFalse(self.matcher_calls)
        self.assertEqual(result["skipped"][0]["reference_canvas"], "portrait_insert")
        self.assertFalse(result["visual_style_verified"])

    async def test_matted_reference_prepares_offline_layout_not_an_identity_color_grade(self):
        for frame in self.mechanical["detected_shots"][0]["frames"]:
            image = Image.new("RGB", (128,72), "gray")
            image.paste("blue", (44,4,84,68))
            image.save(frame["absolute_path"])
        calls = []
        async def fusion(action, args, *, tool):
            calls.append((tool, action))
            return {"apiCalls": [{"action":"add_tool", "params":{"tool_type":"Background"}}]}
        with patch.object(self, "advanced", side_effect=fusion):
            result = await self.prepare(framing_policy=style.REFERENCE_FRAMING)
        self.assertEqual(calls, [("fusion", "to_api_calls")])
        self.assertEqual(result["grades"], [])
        self.assertEqual(result["status"], "style_prepared_pending_execution")
        state = style.style_state(self.job, self.sha)
        self.assertEqual(state["style_layout_count"], 1)
        self.assertEqual(state["style_layout_status"], "prepared_pending_native_execution")
        self.assertFalse(result["grade_applied"])
        self.assertFalse(result["visual_style_verified"])

    async def test_default_uniform_framing_never_compiles_reference_insets(self):
        before = copy.deepcopy(self.plan)
        for frame in self.mechanical["detected_shots"][0]["frames"]:
            image = Image.new("RGB", (128,72), "gray")
            image.paste("blue", (44,4,84,68))
            image.save(frame["absolute_path"])
        with patch("scripts.openmontage_reference_layout.prepare_layouts", new=AsyncMock()) as layouts:
            result = await self.prepare()
        layouts.assert_not_awaited()
        self.assertEqual(result["framing_policy"], style.UNIFORM_FRAMING)
        self.assertEqual(result["layout_preparation"]["layouts"], [])
        self.assertEqual(result["layout_preparation"]["status"], "not_requested")
        self.assertEqual(result["grades"], [])
        self.assertEqual(result["status"], "style_unavailable")
        self.assertEqual(result["style_card"]["framing_policy"], style.UNIFORM_FRAMING)
        self.assertEqual(style.style_state(self.job, self.sha)["style_framing_policy"], style.UNIFORM_FRAMING)
        self.assertEqual(self.plan, before)
        self.assertFalse(self.matcher_calls)

    async def test_uniform_framing_keeps_the_existing_color_matching_policy(self):
        result = await self.prepare()
        self.assertEqual(result["framing_policy"], style.UNIFORM_FRAMING)
        self.assertEqual(result["matching_policy"], style.MATCHING_POLICY)
        self.assertEqual(len(result["grades"]), 1)
        self.assertEqual(result["layout_preparation"]["layouts"], [])
        self.assertFalse(result["grade_applied"])
        self.assertFalse(result["final_film"])

    async def test_invalid_framing_stops_before_capture_or_live_work(self):
        for value in (None, [], "auto", "uniform_9_16"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "reference framing"):
                await self.prepare(framing_policy=value)
        self.assertFalse(self.calls)
        self.assertFalse(self.frames)
        self.assertFalse(list(self.job.glob("style-*")))

    def test_uniform_framing_does_not_claim_to_remove_existing_mattes(self):
        for size, matte in [((128,72), True), ((128,64), False)]:
            path = self.workspace / "existing-layout.png"
            image = Image.new("RGB", size, "gray" if matte else "blue")
            if matte:
                image.paste("blue", (44,4,84,68))
            image.save(path)
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, "原任务"):
                style.verify_uniform_picture([{"path": str(path)}])

    async def test_historical_preparation_still_reports_its_original_layout_policy(self):
        result = await self.prepare(framing_policy=style.REFERENCE_FRAMING)
        result.pop("framing_policy")
        style.write_json(Path(result["receipt_path"]), result)
        style.write_json(self.job / "style-current.json", result)
        self.assertEqual(style.style_state(self.job, self.sha)["style_framing_policy"], style.REFERENCE_FRAMING)

    async def test_incomplete_wrong_duplicate_or_escaping_matcher_grades_fail(self):
        mutations = [lambda r: r.update(gradeCount=2), lambda r: r.update(grades=[]),
            lambda r: r["grades"].append(copy.deepcopy(r["grades"][0])),
            lambda r: r["grades"][0].update(id="other"),
            lambda r: r["grades"][0].update(drxPath="/tmp/escape.drx")]
        for mutate in mutations:
            self.invalid_match = mutate
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                await self.prepare()
            self.assertEqual(style.style_state(self.job, self.sha)["style_status"], "failed_requires_inspection")

    async def test_changed_picture_pipeline_or_grade_during_preparation_is_not_ready(self):
        changed = copy.deepcopy(self.live)
        changed[0]["end_frame"] += 1
        with self.assertRaisesRegex(ValueError, "picture or color"):
            await self.prepare(live=[self.live, changed])
        self.assertEqual(style.style_state(self.job, self.sha)["style_status"], "failed_requires_inspection")
        self.capture_changes = lambda: self.settings.update(colorSpaceOutput="Rec.2100 HLG")
        with self.assertRaises(ValueError):
            await self.prepare()
        self.settings["colorSpaceOutput"] = "Rec.709 (Scene)"
        self.capture_changes = None
        original = self.call
        grade_reads = 0
        async def changing(tool, action, params=None):
            nonlocal grade_reads
            if action == "grade_boundary_report":
                grade_reads += 1
                if grade_reads % 2 == 0:
                    self.graph["item"]["versions"]["local"].append("Changed")
            return await original(tool, action, params)
        with patch.object(self, "call", side_effect=changing):
            with self.assertRaisesRegex(ValueError, "grade changed"):
                await self.prepare()

    async def test_started_preparation_cannot_be_replayed_and_old_receipts_are_retained(self):
        first = await self.prepare()
        path = Path(first["receipt_path"])
        before = path.read_bytes()
        second = await self.prepare()
        self.assertNotEqual(second["receipt_path"], str(path))
        self.assertEqual(path.read_bytes(), before)
        second["status"] = "preparing"
        style.write_json(Path(second["receipt_path"]), second)
        style.write_json(self.job / "style-current.json", second)
        with self.assertRaisesRegex(ValueError, "already started"):
            await self.prepare()

    async def test_style_readback_rejects_cross_job_tamper_and_symlink(self):
        result = await self.prepare()
        for field, value in [("job_id", "other"), ("plan_sha256", "other"), ("receipt_path", "/tmp/operation.json")]:
            bad = {**result, field: value}
            style.write_json(self.job / "style-current.json", bad)
            with self.assertRaises(ValueError):
                style.style_state(self.job, self.sha)
        style.write_json(self.job / "style-current.json", result)
        Path(result["receipt_path"]).write_text("{}")
        with self.assertRaises(ValueError):
            style.style_state(self.job, self.sha)

    def test_reference_input_cannot_be_invented_for_idea_only_plan(self):
        with self.assertRaisesRegex(ValueError, "没有已绑定"):
            style.reference_inputs(self.workspace, {"shots": []})

    def test_bridge_style_command_has_closed_parameters(self):
        with self.assertRaisesRegex(ValueError, "exact reference job"):
            bridge._command({"command": "prepare_openmontage_style", "params": {
                "workspace_root": str(self.workspace), "plan_path": str(self.plan_path),
                "plan_sha256": self.sha, "output_path": "/tmp/new"}})

    def test_bridge_passes_only_the_explicit_framing_choice(self):
        for value in (None, style.UNIFORM_FRAMING, style.REFERENCE_FRAMING,
                      style.ANIMATED_REFERENCE_FRAMING, style.POSITION_REFERENCE_FRAMING):
            params = {"workspace_root": str(self.workspace), "plan_path": str(self.plan_path), "plan_sha256": self.sha}
            if value is not None:
                params["framing_policy"] = value
            with patch.object(style, "run_style_preparation", new=AsyncMock(return_value={"status": "prepared"})) as run:
                self.assertEqual(bridge._command({"command": "prepare_openmontage_style", "params": params}), {"status": "prepared"})
                self.assertEqual(run.await_args.kwargs, {"framing_policy": value or style.UNIFORM_FRAMING,
                    "texture_policy": style.NO_TEXTURE})
        params["framing_policy"] = "unknown"
        with patch.object(style, "run_style_preparation", new=AsyncMock()) as run:
            with self.assertRaisesRegex(ValueError, "reference framing"):
                bridge._command({"command": "prepare_openmontage_style", "params": params})
            run.assert_not_awaited()

    async def test_explicit_animation_preparation_uses_separate_author_without_application(self):
        with patch('scripts.openmontage_reference_animation.prepare_reference_layouts', new=AsyncMock(return_value={
            'policy': 'measured_static_and_sampled_scale_fusion_v1',
            'status': 'prepared_pending_native_execution', 'layouts': [{'cut_index': 1}], 'skipped': []})) as prepare:
            result = await self.prepare(framing_policy=style.ANIMATED_REFERENCE_FRAMING)
        prepare.assert_awaited_once()
        self.assertEqual(result['framing_policy'], 'follow_reference_animation')
        self.assertEqual(style.style_state(self.job, self.sha)['style_layout_count'], 1)
        self.assertFalse(result['grade_applied'])
        self.assertFalse(result['visual_style_verified'])
        self.assertFalse(any(action in {'duplicate', 'add_comp', 'add_keyframe'} for _, action, _ in self.calls))

    async def test_explicit_position_preparation_uses_separate_author_without_application(self):
        with patch('scripts.openmontage_reference_position.prepare_reference_positions', new=AsyncMock(return_value={
            'policy': 'measured_static_and_sampled_position_fusion_v1',
            'status': 'prepared_pending_native_execution', 'layouts': [{'cut_index': 1}], 'skipped': []})) as prepare:
            result = await self.prepare(framing_policy=style.POSITION_REFERENCE_FRAMING)
        prepare.assert_awaited_once()
        self.assertEqual(result['framing_policy'], 'follow_reference_position')
        self.assertEqual(style.style_state(self.job, self.sha)['style_layout_count'], 1)
        self.assertFalse(result['grade_applied'])
        self.assertFalse(result['visual_style_verified'])
        self.assertFalse(any(action in {'duplicate', 'add_comp', 'add_keyframe'} for _, action, _ in self.calls))

    async def test_texture_default_is_off_and_preparation_never_mutates_resolve(self):
        default = await self.prepare()
        self.assertEqual(default["texture_policy"], style.NO_TEXTURE)
        self.assertEqual(default["texture_preparation"]["cut_indices"], [])
        self.assertFalse(any(action == "generate" for action, _ in self.matcher_calls))
        selected = await self.prepare(texture_policy=style.SUBTLE_GRAIN)
        self.assertEqual(selected["texture_policy"], style.SUBTLE_GRAIN)
        self.assertEqual(selected["texture_preparation"]["cut_indices"], [1])
        self.assertEqual(selected["texture_preparation"]["native_validation"], "pending")
        self.assertEqual(selected["style_card"]["texture"], style.SUBTLE_GRAIN)
        self.assertEqual(style.style_state(self.job, self.sha)["style_texture_count"], 1)
        self.assertFalse(any(action in {"safe_apply_drx", "duplicate", "set_setting"}
            for _, action, _ in self.calls))

    async def test_unknown_texture_is_rejected_before_live_calls(self):
        with self.assertRaisesRegex(ValueError, "reference texture"):
            await self.prepare(texture_policy="film_lut")
        self.assertFalse(self.calls)
        self.assertFalse(self.matcher_calls)

    def test_bridge_texture_choice_is_closed_and_default_remains_none(self):
        params = {"workspace_root": str(self.workspace), "plan_path": str(self.plan_path),
            "plan_sha256": self.sha, "texture_policy": style.SUBTLE_GRAIN}
        with patch.object(style, "run_style_preparation", new=AsyncMock(return_value={})) as run:
            bridge._command({"command": "prepare_openmontage_style", "params": params})
            self.assertEqual(run.await_args.kwargs["texture_policy"], style.SUBTLE_GRAIN)
        for invalid in ("hdr_grain", None, False, {"strength": 3}):
            params["texture_policy"] = invalid
            with patch.object(style, "run_style_preparation", new=AsyncMock()) as run:
                with self.assertRaisesRegex(ValueError, "reference texture"):
                    bridge._command({"command": "prepare_openmontage_style", "params": params})
                run.assert_not_awaited()

    def test_ofx_changes_are_real_grade_changes(self):
        original = {"nodes": [{"params": {}, "ofxTools": [{"pluginId": style.GRAIN_PLUGIN,
            "enabled": True, "params": {"GrainStrength": .12}}]}]}
        changed = copy.deepcopy(original)
        changed["nodes"][0]["ofxTools"][0]["params"]["GrainStrength"] = 1
        self.assertNotEqual(style.grade_content(original), style.grade_content(changed))
        changed["nodes"][0].pop("ofxTools")
        self.assertNotEqual(style.grade_content(original), style.grade_content(changed))
