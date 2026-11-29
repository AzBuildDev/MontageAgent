import copy
import json
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from scripts import openmontage_picture_ai as ai
from scripts import openmontage_preview as preview
from scripts import macos_app_bridge as bridge
from scripts.deepseek_candidate_supplement import (
    API_URL, JSON_API_URL, MODEL, decode_task_response, image_request_payload, request_json_images,
)
from scripts.production_model import ProviderCredential
from tests import test_openmontage_preview as preview_tests


class PictureAITests(unittest.IsolatedAsyncioTestCase):
    def test_selected_api_rejects_json_surrounded_by_prose_or_multiple_blocks(self):
        binding = {"model": "studio-vision"}
        boxed = '```json\n{"frames": []}\n```'
        reply = {"type": "message", "model": binding["model"], "stop_reason": "end_turn"}
        for invalid in ("Explanation\n" + boxed, boxed + "\n" + boxed, '```json\n{"frames":} \n```'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "有效的 JSON 图检报告"):
                decode_task_response({**reply, "content": [{"type": "text", "text": invalid}]}, binding)
        with self.assertRaisesRegex(ValueError, "模型与任务所选模型不一致"):
            decode_task_response({**reply, "model": "another-model", "content": [{"type": "text", "text": boxed}]}, binding)

    def test_selected_api_reports_actionable_transport_failures_without_fallback(self):
        base_url = "https://vision.example.test/anthropic"
        token = ProviderCredential("custom-fixture-secret", {"base_url": base_url, "model": "studio-vision"})
        content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}]
        observations = []
        for code, message in [(401, "检查 API 密钥"), (403, "模型访问权限"),
                              (400, "支持图片输入"), (415, "支持图片输入"),
                              (422, "支持图片输入"), (503, "HTTP 503"), (None, "无法连接所选 API")]:
            with self.subTest(http_code=code):
                calls = []

                def opener(request, timeout):
                    calls.append(request.full_url)
                    self.assertEqual(timeout, 120)
                    if code is None:
                        raise URLError("private gateway details")
                    raise HTTPError(request.full_url, code, "private gateway details", {}, BytesIO(b"raw provider response"))

                with self.assertRaisesRegex(ValueError, message) as err:
                    request_json_images(content, token=token, opener=opener, response_observer=observations.append)
                self.assertNotIn("private gateway details", str(err.exception))
                self.assertEqual(calls, [base_url + "/v1/messages"])
        self.assertEqual(observations, [])

        for error in (TimeoutError("private timeout"), URLError(TimeoutError("private timeout"))):
            with self.subTest(error=type(error).__name__):
                opener = Mock(side_effect=error)
                with self.assertRaisesRegex(ValueError, "所选 API 请求超时") as caught:
                    request_json_images(content, token=token, opener=opener, timeout=240)
                self.assertNotIn("private timeout", str(caught.exception))
                opener.assert_called_once()
                self.assertEqual(opener.call_args.kwargs["timeout"], 240)

    async def test_technical_color_snapshot_requires_color_review_without_reference_images(self):
        capture = await self.capture()
        f = self.fixture
        receipt = {**f.receipt, 'source_color_variant': {'parent_job_id': 'parent'}}
        with patch.object(ai, 'load_job', return_value=(f.job, f.plan, receipt)):
            _, evidence = ai.snapshot(f.workspace, str(f.plan_path), f.sha, capture['receipt_path'])
        self.assertTrue(evidence['styled'])
        self.assertEqual(evidence['comparisons'], [])

    def setUp(self):
        self.fixture = preview_tests.OpenMontagePreviewTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.requests = []
        self.mutation = None
        self.after_request = None

    async def capture(self):
        self.captured = await self.fixture.run_operation("frames")
        return self.captured

    def opener(self, request, timeout):
        self.assertEqual(request.full_url, JSON_API_URL)
        self.assertEqual(timeout, 120)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        payload = json.loads(request.data)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.requests.append(payload)
        content = payload["messages"][0]["content"]
        schema = json.loads(content[0]["text"].split("\n", 1)[1])["output_schema"]
        props = schema["properties"]["frames"]["items"]["properties"]
        rows = [{"frame_id": name, "observation": f"测试像素观察 {name}：画面主体、边缘与方向。",
                 "issues": [], **{flag: True for flag in props if flag in (*ai.FLAGS, "color_acceptable")}}
                for name in props["frame_id"]["enum"]]
        output = {"frames": rows}
        if self.mutation:
            self.mutation(output)
        if self.after_request:
            self.after_request()
        return BytesIO(json.dumps({"object": "chat.completion", "model": MODEL,
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(output)}}]}).encode())

    def run_review(self, **kwargs):
        f = self.fixture
        return ai.review_picture(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"],
            cloud_images_approved=True, token="test-secret", opener=self.opener, **kwargs)

    def reviews(self, result):
        f = self.fixture
        return ai.accepted_ai_reviews(f.workspace, str(f.plan_path), f.sha, result["receipt_path"])

    async def test_selected_api_owns_picture_review_and_completed_readback(self):
        binding = {"id": "12345678-1234-1234-ab12-123456789abc",
                   "base_url": "https://vision.example.test/anthropic", "model": "studio-vision"}
        await self.check_selected_picture_route(binding)

    async def test_deepseek_pro_planner_cannot_run_flash_picture_stage(self):
        endpoint = "https://api.deepseek.com/anthropic"
        planner = {"id": "11111111-1234-1234-ab12-123456789abc", "base_url": endpoint, "model": "deepseek-v4-pro"}
        picture = {"id": "22222222-1234-1234-ab12-123456789abc", "base_url": endpoint, "model": "deepseek-flash"}
        await self.check_selected_picture_route(picture, planner=planner)

    async def check_selected_picture_route(self, binding, *, planner=None):
        f = self.fixture
        f.plan["production_model"] = planner or binding
        if planner is not None:
            f.plan["picture_model"] = binding
        f.sha = f.plan["plan_sha256"] = preview.plan_sha256(f.plan)
        f.receipt["openmontage_plan_sha256"] = f.sha
        f.write_inputs()
        await self.capture()

        def custom_opener(request, timeout):
            self.assertEqual(request.full_url, binding["base_url"] + "/v1/messages")
            self.assertEqual(timeout, 240)
            self.assertEqual(request.get_header("X-api-key"), "custom-fixture-secret")
            payload = json.loads(request.data)
            self.assertEqual(payload["model"], binding["model"])
            if planner is not None:
                self.assertEqual(payload["thinking"], {"type": "disabled"})
            else:
                self.assertNotIn("thinking", payload)
            content = payload["messages"][0]["content"]
            self.assertEqual(sum(part["type"] == "image" for part in content), 3)
            self.requests.append(payload["model"])
            frames = [{"frame_id": f"f{index:05d}", "observation": "主体、边缘和方向均清楚。",
                       "issues": [], **dict.fromkeys(ai.FLAGS, True)} for index in range(1, 4)]
            return BytesIO(json.dumps({"type": "message", "model": binding["model"], "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "```json\n" + json.dumps({"frames": frames}) + "\n```"}]}).encode())

        def review(approved=True):
            return ai.review_picture(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"],
                cloud_images_approved=approved, opener=custom_opener)

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "legacy-fixture-secret"}, clear=True):
            with self.assertRaisesRegex(ValueError, "任务绑定"):
                review()
        if planner is not None:
            with patch.dict(os.environ, {"MONTAGE_PRODUCTION_MODEL": json.dumps(planner),
                                        "MONTAGE_PRODUCTION_MODEL_KEY": "custom-fixture-secret"}, clear=True):
                with self.assertRaisesRegex(ValueError, "任务绑定"):
                    review()
        self.assertFalse(self.requests)
        with patch.dict(os.environ, {"MONTAGE_PRODUCTION_MODEL": json.dumps(binding),
                                    "MONTAGE_PRODUCTION_MODEL_KEY": "custom-fixture-secret"}, clear=True):
            result = review()
        self.assertEqual(result["status"], "ready_to_adopt")
        self.assertEqual(ai.ai_state(f.job, f.sha)["picture_ai"]["model_id"], binding["model"])
        self.assertEqual(len(self.reviews(result)), 3)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(review(approved=False)["receipt_path"], result["receipt_path"])
        self.assertEqual(self.requests, [binding["model"]])
        self.assertNotIn("custom-fixture-secret", Path(result["receipt_path"]).read_text())

    async def test_model_result_never_approves_until_explicit_adoption_and_live_readback(self):
        await self.capture()
        f = self.fixture
        baseline = {name: (f.job / name).read_bytes() for name in ("assembly-plan.json", "resolve-receipt.json")}
        result = self.run_review()
        self.assertEqual(result["status"], "ready_to_adopt")
        self.assertEqual(len(self.requests[0]["messages"][0]["content"]), 7)
        self.assertFalse((f.job / "picture-check-current.json").exists())
        self.assertEqual(ai.ai_state(f.job, f.sha)["picture_ai"]["status"], "ready_to_adopt")
        self.assertNotIn("test-secret", Path(result["receipt_path"]).read_text())
        with f.runtime():
            committed = await preview.commit_picture_review(f.workspace, str(f.plan_path), f.sha,
                self.reviews(result), ai_report_path=result["receipt_path"])
        checked = preview.checked_picture(f.job, f.receipt)
        self.assertFalse(committed["final_film"])
        self.assertEqual(checked["review_method"], "explicitly_adopted_ai_observations")
        self.assertIs(checked["human_frames_viewed"], False)
        self.assertEqual(checked["ai_report_path"], result["receipt_path"])
        self.assertEqual(baseline, {name: (f.job / name).read_bytes() for name in baseline})

    async def test_defect_uncertainty_or_issue_needs_manual_review(self):
        await self.capture()
        for changes in ({"orientation_correct": False}, {"mirror_checked": None}, {"issues": ["疑似黑边"]}):
            with self.subTest(changes=changes):
                self.mutation = lambda output: output["frames"][0].update(changes)
                result = self.run_review()
                self.assertEqual(result["status"], "needs_manual_review")
                with self.assertRaisesRegex(ValueError, "异常"):
                    self.reviews(result)
        self.assertFalse((self.fixture.job / "picture-check-current.json").exists())

    async def test_expected_blending_is_prompt_context_not_a_programmatic_issue_override(self):
        await self.capture()
        self.mutation = lambda output: output["frames"][0].update(issues=["交叉溶解导致局部模糊"])
        result = self.run_review()
        prompt = self.requests[0]["messages"][0]["content"][0]["text"]
        self.assertIn("normal translucent double exposure", prompt)
        self.assertIn("NOT issues", prompt)
        self.assertEqual(result["status"], "needs_manual_review")
        with self.assertRaisesRegex(ValueError, "异常"):
            self.reviews(result)

    async def test_missing_duplicate_reordered_or_nonboolean_output_fails_with_receipt(self):
        await self.capture()
        mutations = [lambda o: o["frames"].pop(), lambda o: o["frames"].reverse(),
            lambda o: o["frames"][1].update(frame_id=o["frames"][0]["frame_id"]),
            lambda o: o["frames"][0].update(orientation_correct=1),
            lambda o: o["frames"][0].update(observation=" "),
            lambda o: o["frames"][0].update(command="approve"),
            lambda o: o["frames"][0].update(issues=[""])]
        for mutation in mutations:
            self.mutation = mutation
            with self.assertRaises(ValueError):
                self.run_review()
            state = ai.ai_state(self.fixture.job, self.fixture.sha)["picture_ai"]
            self.assertEqual(state["status"], "failed_requires_inspection")
            self.assertEqual(state["completed_batches"], 0)

    async def test_no_consent_or_key_sends_nothing_creates_nothing(self):
        await self.capture()
        f = self.fixture
        for approved, token in ((False, "key"), ("true", "key"), (True, "")):
            with self.assertRaises(ValueError):
                ai.review_picture(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"],
                    cloud_images_approved=approved, token=token, opener=self.opener)
        self.assertEqual(self.requests, [])
        self.assertEqual(list(f.job.glob("picture-ai-*")), [])

    async def test_changed_frame_or_capture_cannot_publish_or_adopt(self):
        await self.capture()
        f = self.fixture
        image = Path(self.captured["frames"][0]["path"])
        self.after_request = lambda: image.write_bytes(b"changed pixels")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.run_review()
        self.assertEqual(ai.ai_state(f.job, f.sha)["picture_ai"]["status"], "stale")
        self.after_request = None
        result = self.run_review()
        image.write_bytes(b"later changed pixels")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.reviews(result)
        await self.capture()
        with self.assertRaisesRegex(ValueError, "采样已更新"):
            self.reviews(result)

    async def test_old_report_and_caller_forged_observations_cannot_be_adopted(self):
        await self.capture()
        first = self.run_review()
        second = self.run_review()
        with self.assertRaisesRegex(ValueError, "当前 AI"):
            self.reviews(first)
        reviews = self.reviews(second)
        reviews[0]["observation"] = "caller claims"
        f = self.fixture
        with self.assertRaisesRegex(ValueError, "differ"), f.runtime():
            await preview.commit_picture_review(f.workspace, str(f.plan_path), f.sha,
                reviews, ai_report_path=second["receipt_path"])

    async def test_live_geometry_change_refuses_adoption(self):
        await self.capture()
        result = self.run_review()
        f = self.fixture
        f.geometry = {"RotationAngle": 90}
        with f.runtime(), self.assertRaisesRegex(ValueError, "changed after capture"):
            await preview.commit_picture_review(f.workspace, str(f.plan_path), f.sha,
                self.reviews(result), ai_report_path=result["receipt_path"])
        self.assertFalse((f.job / "picture-check-current.json").exists())

    async def test_partial_batch_failure_retains_progress_without_pass_or_retry(self):
        await self.capture()
        f = self.fixture
        _, evidence = ai.snapshot(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"])
        rows = ai.batches(evidence)[0]
        calls = []
        def reply(content, **kwargs):
            calls.append(content)
            if len(calls) == 2:
                raise ValueError("second batch failed")
            return {"frames": [{"frame_id": row["frame_id"], "observation": "Concrete mock pixel observation",
                "issues": [], **{flag: True for flag in ai.FLAGS}} for row in rows]}
        with patch.object(ai, "batches", return_value=[rows, rows]), patch.object(ai, "request_json_images", side_effect=reply):
            with self.assertRaisesRegex(ValueError, "second batch"):
                self.run_review()
        state = ai.ai_state(f.job, f.sha)["picture_ai"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(state["completed_batches"], 1)
        self.assertEqual(state["status"], "failed_requires_inspection")
        self.assertFalse((f.job / "picture-check-current.json").exists())

    async def test_provider_socket_timeouts_retain_failure_and_require_explicit_new_request(self):
        from urllib.error import URLError
        await self.capture()
        f = self.fixture
        for error in (TimeoutError("timed out"), URLError(TimeoutError("timed out"))):
            with self.subTest(error=type(error).__name__), patch.object(self, "opener", side_effect=error) as opener:
                with self.assertRaises(ValueError):
                    self.run_review()
                self.assertEqual(opener.call_count, 1)
            state = ai.ai_state(f.job, f.sha)["picture_ai"]
            self.assertEqual(state["status"], "failed_requires_inspection")
            self.assertEqual(state["completed_batches"], 0)
            self.assertFalse((f.job / "picture-check-current.json").exists())
        result = self.run_review()
        self.assertEqual(result["status"], "ready_to_adopt")
        self.assertFalse((f.job / "picture-check-current.json").exists())

    async def test_resume_after_second_batch_timeout_sends_only_unfinished_frames(self):
        await self.capture()
        f = self.fixture
        _, evidence = ai.snapshot(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"])
        groups = [[row] for row in ai.batches(evidence)[0]]
        def fail_second():
            if len(self.requests) == 2:
                raise TimeoutError("timed out")
        self.after_request = fail_second
        with patch.object(ai, "batches", return_value=groups):
            with self.assertRaisesRegex(ValueError, "timed out"):
                self.run_review()
            pending = ai.ai_state(f.job, f.sha)["picture_ai"]
            self.assertEqual(pending["remaining_images"], 2)
            with self.assertRaisesRegex(ValueError, "授权"):
                ai.review_picture(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"],
                    cloud_images_approved=False, opener=self.opener)
            self.assertEqual(len(self.requests), 2)
            self.after_request = None
            result = self.run_review()
            self.assertEqual(result["receipt_path"], pending["receipt_path"])
            self.assertEqual(len(self.reviews(result)), 3)
        requested_ids = [set(json.loads(part["text"])["frame_id"]
            for part in request["messages"][0]["content"][1:] if part["type"] == "text")
            for request in self.requests]
        self.assertEqual(requested_ids, [{"f00001"}, {"f00002"}, {"f00002"}, {"f00003"}])

    async def test_process_exit_after_persisted_provider_reply_restores_without_upload(self):
        await self.capture()
        f = self.fixture
        args = (str(f.workspace), str(f.plan_path), f.sha, self.captured["receipt_path"])
        child = subprocess.run([sys.executable, "-c", """
import json, os, sys
from io import BytesIO
from pathlib import Path
from scripts import deepseek_candidate_supplement as provider
from scripts import openmontage_picture_ai as ai

def opener(request, timeout):
    rows = [{"frame_id": f"f{index:05d}", "observation": "样片观察",
             "issues": [], **dict.fromkeys(ai.FLAGS, True)} for index in range(1, 4)]
    message = {"role": "assistant", "content": json.dumps({"frames": rows})}
    return BytesIO(json.dumps({"object": "chat.completion", "model": ai.MODEL,
         "choices": [{"finish_reason": "stop", "message": message}]}).encode())

provider.decode_image_response = lambda *a, **kw: os._exit(93)
ai.review_picture(Path(sys.argv[1]), *sys.argv[2:], cloud_images_approved=True, token="fixture", opener=opener)
""", *args], capture_output=True, text=True, timeout=20)
        self.assertEqual(child.returncode, 93, child.stderr)
        pending = ai.ai_state(f.job, f.sha)["picture_ai"]
        self.assertEqual(pending["remaining_images"], 0)
        result = ai.review_picture(f.workspace, *args[1:], cloud_images_approved=False,
            opener=lambda *args, **kwargs: self.fail("local recovery made a network request"))
        self.assertEqual(result["receipt_path"], pending["receipt_path"])
        self.assertEqual(len(self.reviews(result)), 3)
        self.assertEqual(ai.review_picture(f.workspace, *args[1:], cloud_images_approved=False,
            opener=lambda *args, **kwargs: self.fail("eligible receipt made a network request")), result)
        self.assertEqual(self.requests, [])

    async def test_running_review_excludes_second_sender(self):
        await self.capture()
        def overlapping():
            with self.assertRaisesRegex(ValueError, "仍在运行"):
                self.run_review()
        self.after_request = overlapping
        self.assertEqual(self.run_review()["status"], "ready_to_adopt")
        self.assertEqual(len(self.requests), 1)

    async def test_late_reference_file_change_during_live_confirmation_is_refused(self):
        await self.capture()
        result = self.run_review()
        f = self.fixture
        reviews = self.reviews(result)
        original = preview.inspect_live
        async def changed(call, receipt):
            value = await original(call, receipt)
            Path(self.captured["frames"][0]["path"]).write_bytes(b"late pixels")
            return value
        with f.runtime(), patch.object(preview, "inspect_live", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "变化"):
                await preview.commit_picture_review(f.workspace, str(f.plan_path), f.sha,
                    reviews, ai_report_path=result["receipt_path"])
        self.assertFalse((f.job / "picture-check-current.json").exists())

    def test_bounded_batches_keep_clips_composites_and_style_comparisons_together(self):
        frames = []
        for cut in range(1, 7):
            frames.extend({"path": f"/{cut}-{i}.png", "cut_index": cut, "record_frame": cut*100+i} for i in range(3))
        frames.extend({"path": f"/blend-{i}.png", "frame_kind": "native_effect", "after_cut": 2,
                       "record_frame": 200+i} for i in range(5))
        evidence = {"capture": {"frames": frames}, "comparisons": []}
        with patch.object(ai, "request_bytes", return_value=100):
            groups = ai.batches(evidence)
            self.assertEqual([len(group) for group in groups], [15, 8])
            evidence["comparisons"] = [{**frame, "before_path": "/before.png", "reference_path": "/ref.png"}
                                        for frame in frames if frame.get("frame_kind") != "native_effect"]
            self.assertEqual([len(group) for group in ai.batches(evidence)], [3, 3, 3, 3, 3, 8])

    async def test_byte_budget_matches_wire_json_and_keeps_complete_ordered_coverage(self):
        await self.capture()
        f = self.fixture
        _, evidence = ai.snapshot(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"])
        rows = ai.batches(evidence)[0]
        actual = len(json.dumps(image_request_payload(ai.request_content(rows, False), 8192, json_mode=True),
                                ensure_ascii=False).encode("utf-8"))
        self.assertEqual(ai.request_bytes(rows, False), actual)
        one = ai.request_bytes(rows[:1], False)
        two = ai.request_bytes(rows[:2], False)
        with patch.object(ai, "MAX_REQUEST_BYTES", two):
            groups = ai.batches(evidence)
            self.assertEqual([len(group) for group in groups], [2, 1])
            self.assertEqual([r["frame_id"] for group in groups for r in group], [r["frame_id"] for r in rows])
            self.assertTrue(all(ai.request_bytes(group, False) <= two for group in groups))
        with patch.object(ai, "MAX_REQUEST_BYTES", one - 1):
            with self.assertRaisesRegex(ValueError, "单帧"):
                self.run_review()
        self.assertEqual(self.requests, [])
        self.assertEqual(list(f.job.glob("picture-ai-*")), [])

    async def test_large_style_group_splits_without_dropping_reference_pairs(self):
        await self.capture()
        f = self.fixture
        _, evidence = ai.snapshot(f.workspace, str(f.plan_path), f.sha, self.captured["receipt_path"])
        evidence["styled"] = True
        evidence["comparisons"] = [{**frame, "before_path": frame["path"], "reference_path": frame["path"]}
                                    for frame in evidence["capture"]["frames"]]
        all_rows = ai.batches(evidence)[0]
        limit = max(ai.request_bytes([row], True) for row in all_rows)
        with patch.object(ai, "MAX_REQUEST_BYTES", limit):
            groups = ai.batches(evidence)
        self.assertEqual([len(group) for group in groups], [1, 1, 1])
        for group in groups:
            content = ai.request_content(group, True)
            self.assertEqual(len([r for r in content if r["type"] == "image"]), 3)
        self.assertEqual([r["frame_id"] for g in groups for r in g], [r["frame_id"] for r in all_rows])

    async def test_style_references_sent_and_color_unknown_is_not_approved(self):
        await self.capture()
        f = self.fixture
        f.receipt["style_variant"] = {"example": True}
        f.write_inputs()
        comparisons = [{**frame, "before_path": frame["path"], "reference_path": frame["path"]}
                       for frame in self.captured["frames"]]
        with patch.object(ai, "comparison_state", return_value={"style_comparison_frames": comparisons}):
            self.mutation = lambda output: output["frames"][0].update(color_acceptable=None)
            result = self.run_review()
            self.assertEqual(result["status"], "needs_manual_review")
            content = self.requests[0]["messages"][0]["content"]
            self.assertEqual(len([row for row in content if row["type"] == "image_url"]), 9)
            with self.assertRaisesRegex(ValueError, "异常"):
                self.reviews(result)

    async def test_bridge_requires_closed_params_and_explicit_consent(self):
        await self.capture()
        f = self.fixture
        params = {"workspace_root": str(f.workspace), "plan_path": str(f.plan_path), "plan_sha256": f.sha,
                  "frame_capture_receipt": self.captured["receipt_path"], "cloud_images_approved": False}
        with self.assertRaisesRegex(ValueError, "允许"):
            bridge._command({"command": "review_openmontage_picture_ai", "params": params})
        params["cloud_images_approved"] = True
        params["endpoint"] = "https://other.invalid"
        with self.assertRaisesRegex(ValueError, "current capture"):
            bridge._command({"command": "review_openmontage_picture_ai", "params": params})

    def test_fixed_transport_rejects_wrong_model_nonjson_truncated_or_extra_blocks(self):
        base = {"type": "message", "model": MODEL, "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "{}"}]}
        for changes in ({"model": "other"}, {"stop_reason": "max_tokens"},
                        {"content": [{"type": "text", "text": "```json\n{}\n```"}]},
                        {"content": [{"type": "text", "text": "{}"}]*2},
                        {"content": [{"type": "text", "text": "[]"}]}):
            answer = {**base, **changes}
            with self.assertRaises(ValueError):
                request_json_images([], token="test-secret",
                    opener=lambda *a, **k: BytesIO(json.dumps(answer).encode()))

    def test_private_credential_never_falls_back_to_other_configured_provider(self):
        f = self.fixture
        folder = f.workspace / ".claude"
        folder.mkdir()
        path = folder / "settings.local.json"
        with patch.dict(os.environ, {}, clear=True):
            path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://other.invalid", "ANTHROPIC_AUTH_TOKEN": "secret"}}))
            with self.assertRaisesRegex(ValueError, "缺少"):
                ai.configured_token(f.workspace)
            for endpoint in ("https://other.invalid", ""):
                with patch.dict(os.environ, {"ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_AUTH_TOKEN": "other-secret"}):
                    with self.assertRaisesRegex(ValueError, "缺少"):
                        ai.configured_token(f.workspace)
                    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "dedicated"}):
                        self.assertEqual(ai.configured_token(f.workspace), "dedicated")
            with patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                                         "ANTHROPIC_AUTH_TOKEN": "existing-official"}):
                self.assertEqual(ai.configured_token(f.workspace), "existing-official")
            path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic", "ANTHROPIC_AUTH_TOKEN": "secret"}}))
            self.assertEqual(ai.configured_token(f.workspace), "secret")

    def test_json_mode_retains_raw_response_and_rejects_incomplete_or_nonobject_results(self):
        base = {"object": "chat.completion", "model": MODEL, "choices": [{"finish_reason": "stop",
                "message": {"role": "assistant", "content": "{}"}}]}
        received = []
        self.assertEqual(request_json_images([], token="test-secret", json_mode=True,
            response_observer=received.append,
            opener=lambda *a, **k: BytesIO(json.dumps(base).encode())), {})
        self.assertEqual(received, [base])
        invalid = [{**base, "model": "other"}, {**base, "choices": base["choices"] * 2}]
        for changes in ({"finish_reason": "length"}, {"message": {"role": "assistant", "content": "[]"}},
                        {"message": {"role": "assistant", "content": "```json\n{}\n```"}},
                        {"message": {"role": "assistant", "content": "{}", "tool_calls": [{"id": "unsafe"}]}},
                        {"message": {"role": "assistant", "content": None, "refusal": "no"}}):
            invalid.append({**base, "choices": [{**base["choices"][0], **changes}]})
        for answer in invalid:
            received = []
            with self.assertRaises(ValueError):
                request_json_images([], token="test-secret", json_mode=True,
                    response_observer=received.append,
                    opener=lambda *a, **k: BytesIO(json.dumps(answer).encode()))
            self.assertEqual(received, [answer])
