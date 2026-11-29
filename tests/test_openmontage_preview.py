import asyncio
import copy
from contextlib import asynccontextmanager, contextmanager
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from scripts import openmontage_preview as preview
from scripts import macos_app_bridge as bridge
from scripts.openmontage_resolve import plan_sha256


class OpenMontagePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_technical_color_requires_new_color_review_and_native_binding(self):
        from unittest.mock import AsyncMock
        capture = await self.run_operation('frames')
        operation = self.job / 'source-color-operation.json'
        pipeline = {'target': 'fixture'}
        self.receipt['source_color_variant'] = {'parent_job_id': 'parent',
            'operation_receipt_path': str(operation), 'pipeline': pipeline,
            'grade_readback': [{'id': 'item'}]}
        value = {'format': 'openmontage-source-color-execution-1', 'receipt_path': str(operation),
            'parent_job_id': 'parent', 'status': 'source_color_applied_pending_picture_review',
            'canonical_job_created': True, 'grade_applied': True, 'visual_verified': False,
            'working_timeline': self.receipt['working_timeline'],
            'child_plan_path': str(self.plan_path), 'plan_sha256': self.sha}
        operation.write_text(json.dumps(value))
        (self.job / 'resolve-receipt.json').write_text(json.dumps(self.receipt))
        # This test covers generic geometry/color flags with synthetic native
        # data; complete official lineage is covered by the color-child suite.
        from scripts.resolve_production_backend import _sha
        pointer=self.job/'preview-current.json'
        capture_path=Path(capture['receipt_path'])
        self.enterContext(patch('scripts.resolve_color_review_binding.bind_color_capture_for_review',
            return_value={'anchors':{str(pointer):_sha(pointer),str(capture_path):_sha(capture_path)}}))
        jobs = bridge._list_openmontage_jobs({'workspace_root': str(self.workspace)}, self.workspace)['jobs']
        self.assertTrue(jobs[0]['is_source_color_variant'])
        self.assertFalse(jobs[0]['is_style_variant'])
        reviews = self.frame_reviews(capture)
        with self.assertRaises(ValueError):
            preview.load_picture_review(self.job, self.sha, reviews)
        for row in reviews:
            row['color_acceptable'] = True
        with self.runtime(), patch('scripts.openmontage_source_color_job._raw_pipeline', new=AsyncMock(return_value=pipeline)), patch('scripts.openmontage_style.read_grades', new=AsyncMock(return_value=[{'item': {'id': 'item'}}])):
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, reviews)
        checked = preview.checked_picture(self.job, self.receipt)
        self.assertEqual(checked['source_color_review'], 'explicit_frame_observations')
        with patch('scripts.openmontage_source_color_job._raw_pipeline', new=AsyncMock(return_value={'changed': True})):
            with self.assertRaisesRegex(ValueError, 'technical color pipeline'):
                await preview.inspect_live(self.call, self.receipt)
        for field, wrong in [('grade_applied', False), ('visual_verified', True), ('working_timeline', {'id': 'wrong'})]:
            operation.write_text(json.dumps({**value, field: wrong}))
            with self.assertRaisesRegex(ValueError, 'publication'):
                preview.load_job(self.workspace, str(self.plan_path), self.sha)

    async def test_animated_layout_is_rechecked_through_its_separate_contract_before_preview(self):
        from unittest.mock import AsyncMock
        rows = [{'cut_index': 1, 'animation_policy': 'sampled_centered_inset_scale_fusion_v1'}]
        self.receipt['style_variant'] = {'layout_readback': rows}
        with patch('scripts.openmontage_reference_animation.verify_animated_layouts', new=AsyncMock()) as verify:
            await preview.inspect_live(self.call, self.receipt)
            verify.assert_awaited_once_with(self.call, rows)
        rows[0]['animation_policy'] = 'arbitrary_motion'
        with self.assertRaisesRegex(ValueError, 'unknown animated'):
            await preview.inspect_live(self.call, self.receipt)

    async def test_position_layout_is_rechecked_through_its_separate_contract_before_preview(self):
        from unittest.mock import AsyncMock
        rows = [{'cut_index':1, 'position_policy':'sampled_output_inset_position_fusion_v1'}]
        self.receipt['style_variant'] = {'layout_readback': rows}
        with patch('scripts.openmontage_reference_position.verify_position_layouts', new=AsyncMock()) as verify:
            await preview.inspect_live(self.call, self.receipt)
            verify.assert_awaited_once_with(self.call, rows)
        rows[0]['position_policy'] = 'source_space_motion'
        with self.assertRaisesRegex(ValueError, 'unknown position'):
            await preview.inspect_live(self.call, self.receipt)

    async def test_native_layout_readback_is_rechecked_before_picture_or_render(self):
        from unittest.mock import AsyncMock
        rows = [{"cut_index":1,"timeline_item_id":"item","spec":{"nodes":[]}}]
        self.receipt["style_variant"] = {"layout_readback":rows}
        with patch("scripts.openmontage_reference_layout.verify_layouts",new=AsyncMock()) as verify:
            await preview.inspect_live(self.call,self.receipt)
            verify.assert_awaited_once_with(self.call,rows)
        with patch("scripts.openmontage_reference_layout.verify_layouts",new=AsyncMock(side_effect=ValueError("inset wiring changed"))):
            with self.assertRaisesRegex(ValueError,"inset wiring changed"):
                await preview.inspect_live(self.call,self.receipt)

    def test_upstream_inspector_reuses_bridge_python_without_external_venv(self):
        root = Path('/configured/OpenMontage')
        movie = Path('/job/Film.mp4')
        upstream = {"status": "pass", "checks": {"technical_probe": {"valid_container": True}}}
        with (patch.object(preview, 'engine_root', return_value=root),
              patch.object(preview.subprocess, 'run', return_value=SimpleNamespace(
                  returncode=0, stdout=json.dumps(upstream))) as run):
            self.assertEqual(preview.probe_preview(self.workspace, movie), upstream)
        args, options = run.call_args
        self.assertEqual(args[0][0], sys.executable)
        self.assertEqual(args[0][-2:], [str(root), str(movie)])
        self.assertEqual(args[0][1:4], ['-X', 'utf8', '-c'])
        self.assertIn('VideoCompose()._run_final_review', args[0][4])
        self.assertEqual(options['cwd'], self.workspace)
        self.assertEqual(options['env']['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertEqual(options['timeout'], 150)

    def test_upstream_inspector_failure_is_not_accepted_or_silently_retried(self):
        for failure in (SimpleNamespace(returncode=1, stdout='', stderr='import failed'),
                        subprocess.TimeoutExpired('inspector', 150)):
            with self.subTest(failure=failure):
                options = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
                with (patch.object(preview, 'engine_root', return_value=Path('/configured/OpenMontage')),
                      patch.object(preview.subprocess, 'run', **options) as run):
                    with self.assertRaises((ValueError, subprocess.TimeoutExpired)):
                        preview.probe_preview(self.workspace, Path('/job/Film.mp4'))
                    self.assertEqual(run.call_count, 1)

    def test_upstream_inspector_failure_preserves_actual_error_for_app_receipt(self):
        message = 'PermissionError: cannot read the configured external engine'
        with (patch.object(preview, 'engine_root', return_value=Path('/configured/OpenMontage')),
              patch.object(preview.subprocess, 'run', return_value=SimpleNamespace(
                  returncode=1, stdout='', stderr=message + '\n'))):
            with self.assertRaisesRegex(ValueError, 'exit 1.*PermissionError') as failure:
                preview.probe_preview(self.workspace, Path('/job/Film.mp4'))
            self.assertIn(message, str(failure.exception))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.job = self.workspace / "work/openmontage-app-test"
        self.job.mkdir(parents=True)
        self.plan_path = self.job / "assembly-plan.json"
        self.plan = {"format": "openmontage-resolve-assembly-1", "shots": [
            {"source_path": "/footage/local.mov", "source_in_seconds": 0, "source_out_seconds": 1}],
            "duration_seconds": 1, "deferred_components": ["music"]}
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.sha = self.plan["plan_sha256"]
        self.items = [{"id": "item", "name": "local", "start": 100, "end": 124, "duration": 24}]
        self.current = {"id": "working", "start_frame": 100, "end_frame": 124}
        self.receipt = {"openmontage_plan_sha256": self.sha, "status": "assembled_pending_audio_render",
            "shots": self.plan["shots"], "source_timeline": {"id": "source"},
            "working_timeline": {"id": "working", "name": "Duplicate"},
            "project": {"id": "project", "name": "Test"}, "timeline_fps": 24,
            "timeline_items": self.items}
        self.structure = {"start_frame": 100, "end_frame": 124, "tracks": {"video": {"tracks": [
            {"items": [{"timeline_item_id": "item", "media_pool_item_id": "media", "source_start": 0,
                        "source_end": 24, "start": 100, "end": 124, "duration": 24,
                        "file_path": "/footage/local.mov", "file_exists": True, "media_status": "Online"}]}]}}}
        self.calls = []
        self.geometry = {"RotationAngle": 0}
        self.overrides = {}
        self.capture_change = None
        self.render_change = None
        self.page = "deliver"
        self.probe = {"checks": {"technical_probe": {"valid_container": True, "resolution": "1920x1080",
            "codec": "h264", "has_audio": False, "fps": 24, "duration_seconds": 1}}}
        self.write_inputs()

    def write_inputs(self):
        self.plan_path.write_text(json.dumps(self.plan))
        (self.job / "resolve-receipt.json").write_text(json.dumps(self.receipt))

    def check_picture(self):
        frames = []
        for index in range(3):
            image = self.job / f"checked-{index}.png"
            image.write_bytes(b"fixture")
            frames.append({"absolute_path": str(image)})
        checked = {"success": True, "status": "repaired_frames_verified", "timeline_id": "working",
            "candidate_count": 1, "candidates": [{"timeline_item_id": "item", "frames": frames,
                "picture_repair": {"verification_status": "verified", "status": "checked_no_change",
                    "timeline_item_id": "item", "duplicate_timeline_id": "working",
                    "transform_after": {"RotationAngle": 0}, "crop_after": {}}}]}
        path = self.job / "checked.json"
        path.write_text(json.dumps(checked))
        self.receipt["picture_check_receipt"] = str(path)
        self.write_inputs()
        return checked

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if (tool, action) in self.overrides:
            return copy.deepcopy(self.overrides[tool, action])
        if (tool, action) == ("resolve_control", "launch"):
            return {"success": True}
        if (tool, action) == ("resolve_control", "get_page"):
            return {"page": self.page}
        if (tool, action) == ("resolve_control", "open_page"):
            self.page = params["page"]
            return {"success": True}
        if tool == "project_manager":
            return self.receipt["project"]
        if action == "get_current":
            return self.current
        if action == "get_setting":
            return {"settings": "24"}
        if action == "get_items":
            return {"items": self.items}
        if action == "phase18a_inventory_snapshot":
            return {"clips": [{"file_path": "/footage/local.mov", "id": "media", "fps": "24"}]}
        if action == "probe_timeline_structure":
            return self.structure
        if action == "get_unique_id":
            return {"id": "item"}
        if action in {"get_source_start_frame", "get_source_end_frame"}:
            return {"frame": 0 if action == "get_source_start_frame" else 24}
        if action == "get_right_offset":
            return {"offset": 0}
        if action == "get_transform":
            return self.geometry
        if action == "get_crop":
            return {}
        if action == "candidate_review_capture":
            self.assertEqual(self.page, "color")
            captured = copy.deepcopy(params["candidates"])
            for row in captured:
                for frame in row["frames"]:
                    frame["time_seconds"] = frame.pop("source_time_seconds")
                    image = Path(params["output_directory"]) / f'{row["candidate_id"]}-{frame["index"]}.png'
                    image.write_bytes(b"fixture")
                    frame["absolute_path"] = str(image)
            result = {"timeline_id": "working", "candidate_count": len(captured), "candidates": captured}
            if self.capture_change:
                self.capture_change(result)
            return result
        if action == "safe_execute_delivery":
            output = Path(params["output_path"])
            output.write_bytes(b"fixture MP4")
            if self.render_change:
                self.render_change()
            return {"output_path": str(output), "output_size": output.stat().st_size, "upload_enabled": False}
        raise AssertionError((tool, action))

    @contextmanager
    def runtime(self):
        owner = self
        async def commit(workspace, plan_path, approved_sha, reviews, *, ai_report_path=None):
            return await preview.commit_picture_review_with_call(
                owner.native_call, workspace, plan_path, approved_sha, reviews, ai_report_path=ai_report_path)
        @asynccontextmanager
        async def stdio(_):
            yield None, None
        class Client:
            def __init__(self, *_): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *_): pass
            async def initialize(self): pass
            async def call_tool(self, tool, value):
                result = await owner.call(tool, value["action"], value["params"])
                return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=json.dumps(result))])
        with (patch.object(preview, "stdio_client", stdio), patch.object(preview, "ClientSession", Client),
              patch.object(preview, "_server_from_config", return_value=None),
              patch.object(preview, "commit_picture_review", side_effect=commit),
              patch.object(preview, "probe_preview", side_effect=lambda *_: self.probe)):
            yield

    async def run_operation(self, operation):
        with self.runtime():
            return await preview.run_preview_with_call(self.native_call, self.workspace, str(self.plan_path), self.sha, operation)

    async def native_call(self, tool, action, params=None):
        # Native responses are detached JSON; later fake mutations must not
        # retroactively alter the saved preflight objects.
        return json.loads(json.dumps(await self.call(tool, action, params)))

    async def test_callback_capture_uses_current_native_candidates_without_external_connection_or_review(self):
        originals = {name: (self.job / name).read_bytes()
                     for name in ("assembly-plan.json", "resolve-receipt.json")}
        _, candidates, _ = await preview.inspect_live(self.call, self.receipt)
        self.calls.clear()
        with patch.object(preview, "stdio_client", side_effect=AssertionError("external connection")):
            result = await preview.run_preview_with_call(
                self.call, self.workspace, str(self.plan_path), self.sha)
        self.assertEqual(result["status"], "frames_ready_for_review")
        self.assertEqual(result["picture_verification"], "pending")
        self.assertFalse(result["final_film"])
        self.assertFalse((self.job / "picture-check-current.json").exists())
        self.assertIsNone(preview.checked_picture(self.job, self.receipt))
        request = next(params for _, action, params in self.calls if action == "candidate_review_capture")
        self.assertEqual(request["candidates"], candidates)
        self.assertEqual(self.page, "deliver")
        self.assertEqual(originals, {name: (self.job / name).read_bytes() for name in originals})
        self.assertEqual(json.loads((self.job / "preview-current.json").read_text()), result)

    async def test_callback_capture_failure_or_cancellation_preserves_previous_pointer_and_restores_page(self):
        await self.run_operation("frames")
        previous = (self.job / "preview-current.json").read_bytes()
        for error in (ValueError("capture rejected"), asyncio.CancelledError()):
            self.calls.clear()
            async def fail_capture(tool, action, params=None):
                if action == "candidate_review_capture":
                    raise error
                return await self.call(tool, action, params)
            with self.subTest(error=type(error).__name__):
                with patch.object(preview, "stdio_client", side_effect=AssertionError("external connection")):
                    with self.assertRaises(type(error)):
                        await preview.run_preview_with_call(
                            fail_capture, self.workspace, str(self.plan_path), self.sha)
                self.assertEqual((self.job / "preview-current.json").read_bytes(), previous)
                self.assertEqual(self.page, "deliver")
        failures = [json.loads(path.read_text()) for path in self.job.glob("preview-*/operation.json")]
        self.assertEqual(sum(row["status"] == "failed_requires_inspection" for row in failures), 2)

    async def test_capture_publication_guard_failure_keeps_previous_pointer(self):
        await self.run_operation('frames')
        previous = (self.job / 'preview-current.json').read_bytes()
        async def reject(result):
            self.assertEqual(self.page, 'deliver')
            self.assertEqual(result['status'], 'frames_ready_for_review')
            self.assertEqual((self.job / 'preview-current.json').read_bytes(), previous)
            raise ValueError('post-capture grade changed')
        with self.assertRaisesRegex(ValueError, 'post-capture grade changed'):
            await preview.run_preview_with_call(self.call, self.workspace, str(self.plan_path), self.sha,
                                                before_publish=reject)
        self.assertEqual((self.job / 'preview-current.json').read_bytes(), previous)
        self.assertEqual(self.page, 'deliver')

    async def test_callback_capture_rejects_native_change_after_stills_without_publishing(self):
        await self.run_operation("frames")
        previous = (self.job / "preview-current.json").read_bytes()
        self.capture_change = lambda _: setattr(self, "geometry", {"RotationAngle": 90})
        with self.assertRaisesRegex(ValueError, "timeline changed"):
            await preview.run_preview_with_call(self.call, self.workspace, str(self.plan_path), self.sha)
        self.assertEqual((self.job / "preview-current.json").read_bytes(), previous)
        self.assertEqual(self.page, "deliver")
        self.assertFalse((self.job / "picture-check-current.json").exists())

    async def test_callback_capture_validates_plan_before_any_native_call_or_output(self):
        with self.assertRaises(ValueError):
            await preview.run_preview_with_call(self.call, self.workspace, str(self.plan_path), "0" * 64)
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.job.glob("preview-*")), [])

    async def test_offline_media_blocks_capture_review_and_delivery_preserving_receipts(self):
        capture = await self.run_operation("frames")
        with self.runtime():
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, self.frame_reviews(capture))
        pointers = {name: (self.job / name).read_bytes()
                    for name in ("preview-current.json", "picture-check-current.json", "resolve-receipt.json")}
        checks = set(self.job.glob("picture-check-*.json"))
        self.structure["tracks"]["video"]["tracks"][0]["items"][0].update(file_exists=False, media_status="Offline")
        self.calls.clear()
        for operation in ("frames", "render"):
            with self.assertRaisesRegex(ValueError, "素材离线"):
                await self.run_operation(operation)
        with self.runtime(), self.assertRaisesRegex(ValueError, "素材离线"):
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, self.frame_reviews(capture))
        with self.assertRaisesRegex(ValueError, "素材离线"):
            await preview.render_final(self.call, self.workspace, self.job, self.receipt, self.sha, "no_audio")
        for name, data in pointers.items():
            self.assertEqual((self.job / name).read_bytes(), data)
        self.assertEqual(set(self.job.glob("picture-check-*.json")), checks)
        self.assertFalse(any(action in {"candidate_review_capture", "safe_execute_delivery"}
                             for _, action, _ in self.calls))
        self.assertFalse(list(self.job.glob("final-*")))

    async def test_media_availability_fails_closed_without_requiring_optional_status(self):
        row = self.structure["tracks"]["video"]["tracks"][0]["items"][0]
        for change in ({"file_exists": None}, {"file_exists": 1}, {"file_path": None},
                       {"media_status": "OFFLINE"}, {"media_status": "Missing"}):
            original = copy.deepcopy(row)
            row.update(change)
            with self.assertRaisesRegex(ValueError, "素材离线"):
                await preview.inspect_live(self.call, self.receipt)
            row.clear()
            row.update(original)
        row["media_status"] = None  # Resolve versions may omit the optional status property.
        await preview.inspect_live(self.call, self.receipt)
        self.structure["tracks"]["audio"] = {"tracks": [{"items": [{"file_exists": False}]}]}
        await preview.inspect_live(self.call, self.receipt)
        self.structure["tracks"]["video"]["tracks"][0]["items"].append(copy.deepcopy(row))
        with self.assertRaisesRegex(ValueError, "availability is unverified"):
            await preview.inspect_live(self.call, self.receipt)

    async def test_extract_does_not_approve_picture_or_change_assembly(self):
        before = (self.job / "resolve-receipt.json").read_bytes()
        result = await self.run_operation("frames")
        self.assertEqual(result["status"], "frames_ready_for_review")
        self.assertEqual(result["picture_verification"], "pending")
        self.assertFalse(result["final_film"])
        self.assertEqual(result["audio_review"], "audio_not_reviewed")
        self.assertEqual(len(result["frames"]), 3)
        self.assertEqual([f["record_frame"] for f in result["frames"]], [100, 112, 123])
        self.assertEqual((self.job / "resolve-receipt.json").read_bytes(), before)
        self.assertEqual(preview.preview_state(self.job, self.receipt, self.sha)["picture_check_status"], "pending")
        self.assertEqual(self.calls[0][:2], ("resolve_control", "launch"))

    async def test_native_eof_review_uses_verified_half_open_range_and_last_frame(self):
        self.overrides[("media_pool", "phase18a_inventory_snapshot")] = {"clips": [
            {"file_path": "/footage/local.mov", "id": "media", "fps": "24", "frames": "24"}]}
        self.overrides[("timeline_item", "get_source_end_frame")] = {"frame": 23}
        current, candidates, _ = await preview.inspect_live(self.call, self.receipt)
        self.assertEqual(current, self.current)
        self.assertEqual(candidates[0]["source_end_frame"], 24)
        self.assertEqual([f["expected_source_frame"] for f in candidates[0]["frames"]], [0, 12, 23])
        self.assertIn(("timeline_item", "get_right_offset", {"track_type": "video", "track_index": 1, "item_index": 0}), self.calls)
        self.overrides[("timeline_item", "get_right_offset")] = {"offset": 1}
        with self.assertRaisesRegex(ValueError, "native assembled"):
            await preview.inspect_live(self.call, self.receipt)

    async def test_render_without_verified_picture_never_launches_resolve(self):
        with self.assertRaisesRegex(ValueError, "真实画面检查"):
            await self.run_operation("render")
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.job.glob("preview-*")), [])

    def frame_reviews(self, capture):
        return [{"path": frame["path"], "observation": f"Fixture frame {frame['record_frame']}: upright, no mirror defect or unwanted borders",
            "orientation_correct": True, "mirror_checked": True, "framing_acceptable": True}
            for frame in capture["frames"]]

    async def test_new_job_explicit_picture_review_unlocks_preview_without_rewriting_assembly(self):
        originals = {name: (self.job / name).read_bytes() for name in ("assembly-plan.json", "resolve-receipt.json")}
        capture = await self.run_operation("frames")
        with self.runtime():
            result = await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, self.frame_reviews(capture))
        self.assertEqual(result["status"], "picture_checked")
        self.assertFalse(result["final_film"])
        checked = preview.checked_picture(self.job, self.receipt)
        self.assertEqual(len(checked["candidates"][0]["frame_observations"]), 3)
        self.assertEqual(checked["review_method"], "explicit_frame_observations")
        rendered = await self.run_operation("render")
        self.assertEqual(rendered["status"], "picture_preview_ready")
        self.assertEqual(preview.preview_state(self.job, self.receipt, self.sha)["frame_capture_receipt"], capture["receipt_path"])
        self.assertEqual(originals, {name: (self.job / name).read_bytes() for name in originals})

    async def test_picture_review_requires_all_frames_real_notes_and_no_unrepaired_defects(self):
        capture = await self.run_operation("frames")
        reviews = self.frame_reviews(capture)
        mutations = [lambda r: r.pop(), lambda r: r.reverse(),
            lambda r: r[0].update(observation="  "), lambda r: r[0].update(framing_acceptable=False),
            lambda r: r[0].update(mirror_checked="true"), lambda r: r[0].update(path="/outside/frame.png")]
        self.calls = []
        for mutation in mutations:
            bad = copy.deepcopy(reviews)
            mutation(bad)
            with self.runtime(), self.assertRaises(ValueError):
                await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, bad)
        self.assertFalse((self.job / "picture-check-current.json").exists())
        self.assertEqual(self.calls, [])

    async def test_changed_geometry_and_superseded_capture_cannot_be_confirmed(self):
        capture = await self.run_operation("frames")
        reviews = self.frame_reviews(capture)
        self.geometry = {"RotationAngle": 90}
        with self.runtime(), self.assertRaisesRegex(ValueError, "changed after capture"):
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, reviews)
        self.assertFalse((self.job / "picture-check-current.json").exists())
        new = await self.run_operation("frames")
        with self.runtime(), self.assertRaisesRegex(ValueError, "explicit geometry"):
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, reviews)
        self.assertNotEqual(new["frames"], capture["frames"])

    async def test_geometry_repair_can_be_recaptured_and_old_review_does_not_unlock_it(self):
        self.check_picture()
        self.geometry = {"RotationAngle": 90}
        capture = await self.run_operation("frames")
        self.assertEqual(capture["picture_verification"], "pending")
        self.assertEqual(preview.preview_state(self.job, self.receipt, self.sha)["picture_check_status"], "pending")
        with self.runtime():
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, self.frame_reviews(capture))
        self.assertEqual(preview.preview_state(self.job, self.receipt, self.sha)["picture_check_status"], "verified_existing")
        self.assertEqual((await self.run_operation("render"))["status"], "picture_preview_ready")

    async def test_missing_reviewed_frame_and_wrong_plan_are_not_accepted(self):
        capture = await self.run_operation("frames")
        current_path = self.job / "preview-current.json"
        current = json.loads(current_path.read_text())
        current["plan_sha256"] = "wrong-plan"
        current_path.write_text(json.dumps(current))
        with self.runtime(), self.assertRaisesRegex(ValueError, "another job or plan"):
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, self.frame_reviews(capture))
        current["plan_sha256"] = self.sha
        current_path.write_text(json.dumps(current))
        Path(capture["frames"][0]["path"]).unlink()
        with self.runtime(), self.assertRaisesRegex(ValueError, "frame is missing"):
            await preview.commit_picture_review(self.workspace, str(self.plan_path), self.sha, self.frame_reviews(capture))

    async def test_extraction_retains_old_preview_and_render_retains_frames(self):
        self.check_picture()
        old = self.job / "old.mp4"
        old.write_bytes(b"old output")
        self.receipt["picture_preview"] = str(old)
        self.write_inputs()
        first = await self.run_operation("frames")
        self.assertEqual(preview.preview_state(self.job, self.receipt, self.sha)["picture_preview"], str(old))
        rendered = await self.run_operation("render")
        state = preview.preview_state(self.job, self.receipt, self.sha)
        self.assertEqual(state["picture_frames"], first["frames"])
        self.assertEqual(state["picture_preview"], rendered["picture_preview"])
        next_frames = await self.run_operation("frames")
        state = preview.preview_state(self.job, self.receipt, self.sha)
        self.assertEqual(state["picture_preview"], rendered["picture_preview"])
        self.assertEqual(state["picture_frames"], next_frames["frames"])
        self.assertEqual(old.read_bytes(), b"old output")
        self.assertFalse(rendered["final_film"])
        params = next(p for _, action, p in self.calls if action == "safe_execute_delivery")
        self.assertFalse(params["settings"]["ExportAudio"])
        self.assertEqual(params["settings"]["FrameRate"], 24)

    async def test_bad_capture_preserves_last_good_readback(self):
        await self.run_operation("frames")
        before = (self.job / "preview-current.json").read_bytes()
        changes = [lambda r: r.update(timeline_id="source"),
                   lambda r: r["candidates"][0].update(timeline_item_id="other"),
                   lambda r: r["candidates"][0]["frames"][0].update(record_frame=101),
                   lambda r: r["candidates"][0]["frames"].pop()]
        for change in changes:
            self.capture_change = change
            with self.assertRaises(ValueError):
                await self.run_operation("frames")
            self.assertEqual((self.job / "preview-current.json").read_bytes(), before)
            self.assertEqual(self.page, "deliver")
        failed = [json.loads(p.read_text()) for p in self.job.glob("preview-*/operation.json")]
        self.assertEqual(sum(r["status"] == "failed_requires_inspection" for r in failed), 4)

    async def test_capture_restores_page_on_success_and_batches_are_bounded(self):
        _, candidates, _ = await preview.inspect_live(self.call, self.receipt)
        many = []
        for index in range(16):
            row = copy.deepcopy(candidates[0])
            row["candidate_id"] = f"cut-{index + 1}"
            row["item_index"] = index
            many.append(row)
        output = self.job / "batch-test"
        output.mkdir()
        frames = await preview.capture_frames(self.call, many, "working", output)
        self.assertEqual(len(frames), 48)
        self.assertEqual(self.page, "deliver")
        batches = [p["candidates"] for _, action, p in self.calls if action == "candidate_review_capture"]
        self.assertEqual([len(b) for b in batches], [15, 1])
        self.assertEqual([p["page"] for tool, action, p in self.calls if action == "open_page"], ["color", "deliver"])
        self.calls = []
        self.page = "color"
        await self.run_operation("frames")
        self.assertFalse(any(action == "open_page" for _, action, _ in self.calls))

    async def test_capture_primary_error_and_cancellation_survive_failed_page_restore(self):
        for index, primary in enumerate((ValueError('native outcome unknown'), asyncio.CancelledError())):
            output = self.job / f'primary-failure-{index}'
            output.mkdir()
            calls = []
            async def failing(tool, action, params=None):
                calls.append((action, params))
                if action == 'get_page':
                    return {'page': 'deliver' if len(calls) == 1 else 'color'}
                if action == 'candidate_review_capture':
                    raise primary
                if params == {'page': 'deliver'}:
                    raise RuntimeError('unknown authority blocks restoration')
                return {'success': True}
            with self.assertRaises(type(primary)) as caught:
                await preview.capture_frames(failing, [{}], 'working', output)
            self.assertIs(caught.exception, primary)
            self.assertEqual(primary.__notes__, ['Original page restoration also failed: RuntimeError'])
            self.assertEqual(calls[-1], ('open_page', {'page': 'deliver'}))

    async def test_capture_page_restore_failure_after_success_is_not_suppressed(self):
        output = self.job / 'restore-failure'
        output.mkdir()
        reads = 0
        async def failing(tool, action, params=None):
            nonlocal reads
            if action == 'get_page':
                reads += 1
                return {'page': 'deliver' if reads == 1 else 'color'}
            if params == {'page': 'deliver'}:
                raise RuntimeError('page restoration failed')
            return {'success': True}
        with self.assertRaisesRegex(RuntimeError, 'page restoration failed'):
            await preview.capture_frames(failing, [], 'working', output)

    async def test_changed_geometry_blocks_render(self):
        self.check_picture()
        self.geometry = {"RotationAngle": 90}
        with self.assertRaisesRegex(ValueError, "几何已改变"):
            await self.run_operation("render")
        self.assertFalse(any(action == "safe_execute_delivery" for _, action, _ in self.calls))

    async def test_source_or_geometry_change_during_render_is_not_published(self):
        self.check_picture()
        changes = [lambda: self.overrides.update({("timeline_item", "get_source_end_frame"): {"frame": 25}}),
                   lambda: self.geometry.update(RotationAngle=90)]
        for change in changes:
            self.render_change = change
            with self.assertRaises(ValueError):
                await self.run_operation("render")
            self.assertFalse((self.job / "preview-current.json").exists())
            self.overrides = {}
            self.geometry = {"RotationAngle": 0}

    async def test_bad_probe_never_publishes_preview(self):
        self.check_picture()
        for field, value in [("fps", 30), ("fps", float("nan")), ("duration_seconds", 2),
                             ("duration_seconds", float("inf")), ("codec", "hevc"),
                             ("has_audio", True), ("valid_container", False), ("resolution", "3840x2160")]:
            with self.subTest(field=field, value=value):
                old = self.probe["checks"]["technical_probe"][field]
                self.probe["checks"]["technical_probe"][field] = value
                with self.assertRaisesRegex(ValueError, "media does not match"):
                    await self.run_operation("render")
                self.probe["checks"]["technical_probe"][field] = old
                self.assertFalse((self.job / "preview-current.json").exists())

    async def test_live_identity_source_fps_and_ending_are_checked(self):
        overrides = [("project_manager", "get_current", {"id": "wrong"}),
                     ("timeline", "get_current", {"id": "source"}),
                     ("timeline", "get_setting", {"settings": "30"}),
                     ("timeline", "get_current", {**self.current, "end_frame": 125}),
                     ("timeline_item", "get_unique_id", {"id": "other"}),
                     ("timeline_item", "get_source_end_frame", {"frame": 25})]
        for tool, action, value in overrides:
            self.overrides = {(tool, action): value}
            with self.assertRaises(ValueError):
                await preview.inspect_live(self.call, self.receipt)
        self.overrides = {}
        current, candidates, _ = await preview.inspect_live(self.call, self.receipt)
        self.assertEqual(current["id"], "working")
        self.assertEqual(candidates[0]["frames"][-1]["expected_source_frame"], 23)

    def test_plan_and_checked_picture_binding(self):
        for change in [lambda: self.receipt.update(status="partial_execution_requires_inspection"),
                       lambda: self.receipt["working_timeline"].update(id="source"),
                       lambda: self.receipt.update(shots=[])]:
            original = copy.deepcopy(self.receipt)
            change()
            self.write_inputs()
            with self.assertRaisesRegex(ValueError, "exact assembled"):
                preview.load_job(self.workspace, str(self.plan_path), self.sha)
            self.receipt = original
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, "plan changed"):
            preview.load_job(self.workspace, str(self.plan_path), "wrong")
        checked = self.check_picture()
        checked["candidates"][0]["picture_repair"]["verification_status"] = "pending"
        Path(self.receipt["picture_check_receipt"]).write_text(json.dumps(checked))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            preview.checked_picture(self.job, self.receipt)

    async def test_bridge_readback_keeps_pending_assembly_and_preview_entry_is_closed(self):
        await self.run_operation("frames")
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        self.assertEqual(jobs[0]["status"], "assembled_pending_audio_render")
        self.assertEqual(jobs[0]["picture_check_status"], "pending")
        self.assertEqual(len(jobs[0]["picture_frames"]), 3)
        with self.assertRaisesRegex(bridge.BlueprintError, "exact job"):
            bridge._preview_openmontage_command({"workspace_root": str(self.workspace), "output_path": "/tmp/a.mp4"},
                                               self.workspace, "render")
