from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
CSHARP = ROOT / "launcher" / "NativeVideoSemanticApp.cs"
MANIFEST = ROOT / "launcher" / "native-video-semantic-app.manifest"
BUILD_SCRIPT = ROOT / "scripts" / "build_native_video_semantic_app.ps1"
INSTALL_SCRIPT = ROOT / "scripts" / "install_native_video_semantic_app.ps1"
MODEL_BUNDLE_VERIFIER = ROOT / "scripts" / "verify_retrieval_model_bundle.py"
BRIDGE = ROOT / "scripts" / "native_video_desktop_bridge.py"
DIST = ROOT / "dist" / "Native Video Semantic"
EXECUTABLE = DIST / "Native Video Semantic.exe"
CONFIG = DIST / "native-video-semantic.ini"


class NativeVideoNativeAppTests(unittest.TestCase):
    def test_native_application_sources_are_complete(self) -> None:
        for path in (
            CSHARP,
            MANIFEST,
            BUILD_SCRIPT,
            INSTALL_SCRIPT,
            MODEL_BUNDLE_VERIFIER,
            BRIDGE,
        ):
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"missing native application source: {path}")
                self.assertGreater(path.stat().st_size, 0, f"empty native application source: {path}")

    def test_launcher_is_a_native_winforms_app_and_not_a_web_shell(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        build = BUILD_SCRIPT.read_text(encoding="utf-8")
        install = INSTALL_SCRIPT.read_text(encoding="utf-8")
        bridge = BRIDGE.read_text(encoding="utf-8")
        combined = "\n".join((source, build, install, bridge)).casefold()

        self.assertIn("system.windows.forms", source.casefold())
        self.assertIn("form", source.casefold())
        self.assertIn("application.run", source.casefold())
        self.assertIn('AssemblyVersion("1.1.0.0")', source)
        self.assertIn('AssemblyInformationalVersion("1.1.0")', source)
        self.assertIn('"candidate_description"', source)
        self.assertIn('"semantic_status"', source)
        self.assertIn('"editing_status"', source)
        self.assertIn("system.windows.forms.dll", build.casefold())
        self.assertIn("system.drawing.dll", build.casefold())
        self.assertIn("0x8664", build.casefold())
        self.assertIn("native_video_desktop_bridge.py", combined)
        self.assertIn("verify_retrieval_model_bundle.py", install)
        self.assertIn("expected-bundle-sha256", install)
        verifier = MODEL_BUNDLE_VERIFIER.read_text(encoding="utf-8")
        self.assertIn("load_retrieval_v2_contract", verifier)
        self.assertIn("load_retrieval_contract_document", verifier)

        forbidden = (
            "msedge",
            "--app=",
            "http://",
            "https://",
            "localhost",
            "httplistener",
            "webview",
            "native_video_workbench",
            "workbench",
        )
        for token in forbidden:
            with self.subTest(token=token):
                self.assertNotIn(token, combined)

    def test_ui_protocol_exposes_only_local_analysis_and_retrieval_workflow(self) -> None:
        source = CSHARP.read_text(encoding="utf-8").casefold()
        for method in (
            "system.hello",
            "analysis.start",
            "analysis.cancel",
            "retrieval.search",
            "media.inspect_folder",
            "media.resolve",
            "shutdown",
        ):
            with self.subTest(method=method):
                self.assertIn(method, source)

        # The superseded workbench exposed operational review and delivery
        # surfaces.  They are deliberately not part of this focused product.
        for forbidden_surface in (
            "/api/",
            "queue/start",
            "jobs/enqueue",
            "jobs/retry",
            "验收",
            "交付",
        ):
            with self.subTest(surface=forbidden_surface):
                self.assertNotIn(forbidden_surface, source)

    def test_analysis_progress_stage_text_matches_selected_review_mode(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")

        self.assertIn('private string analysisReviewMode = "standard"', source)
        self.assertIn("analysisReviewMode = reviewMode", source)
        self.assertIn("stageLabel.Text = StageText(stage, analysisReviewMode)", source)
        self.assertIn("private static string StageText(string stage, string reviewMode)", source)
        self.assertIn('if (reviewMode == "fast") return "Qwen 快速识别（未审核）"', source)
        self.assertIn(
            'return "Qwen 语义生成 → Gemma 盲审 → 仅真实分歧调用裁决"',
            source,
        )

    def test_result_cards_expose_bounded_accessible_conflict_details(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")

        self.assertIn('new FlatButton("查看分歧"', source)
        self.assertIn('AccessibleName = "查看冲突和分歧详情 "', source)
        self.assertIn("private string ConflictDetailsText", source)
        self.assertIn('BridgeClient.StringValue(conflict, "kind")', source)
        self.assertIn('BridgeClient.StringValue(conflict, "field")', source)
        self.assertIn('BridgeClient.StringValue(conflict, "detail")', source)
        self.assertIn("Math.Min(conflicts.Length, 20)", source)
        self.assertIn("detail.Length > 400", source)
        self.assertIn("ShowConflictDetails(result);", source)
        self.assertIn("details.Text = ConflictDetailsText(result);", source)
        self.assertIn('details.AccessibleName = "kind、field、detail 原始分歧字段"', source)
        self.assertIn("details.ReadOnly = true;", source)
        self.assertIn("dialog.ShowDialog(this);", source)
        self.assertIn('"模型候选描述：" + candidateText', source)

    def test_bridge_response_limit_covers_the_bounded_ten_thousand_video_inventory(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        self.assertIn("MaxBridgeJsonChars = 64 * 1024 * 1024", source)
        self.assertIn("serializer.MaxJsonLength = MaxBridgeJsonChars", source)
        self.assertNotIn("json.MaxJsonLength = 16 * 1024 * 1024", source)

    def test_folder_inspection_and_video_selection_are_native_and_explicit(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")

        self.assertIn("internal sealed class VideoSelectionDialog : Form", source)
        self.assertIn("internal sealed class MediaGridView : DataGridView", source)
        self.assertIn("AutoScaleMode = AutoScaleMode.Dpi", source)
        self.assertIn('AccessibleName = "文件夹中的全部视频及参数"', source)
        for title in (
            "选择",
            "文件名",
            "相对路径",
            "时长",
            "分辨率",
            "帧率",
            "编码",
            "像素格式",
            "码率",
            "大小",
            "读取状态",
        ):
            with self.subTest(column=title):
                self.assertIn('"' + title + '"', source)

        inspection_start = source.index("private async Task InspectSelectedFolderAsync")
        inspection_end = source.index("private void ShowVideoSelectionDialog", inspection_start)
        inspection = source[inspection_start:inspection_end]
        self.assertIn('SendAsync(\n                    "media.inspect_folder"', inspection)
        self.assertIn('parameters["media_root"] = requestedRoot', inspection)
        self.assertIn('ArrayValue(response, "videos")', inspection)
        self.assertIn("selectedVideoIds.Add(item.SelectionId)", inspection)

        dialog_start = source.index("internal sealed class VideoSelectionDialog")
        dialog_end = source.index("internal sealed class MainForm", dialog_start)
        dialog = source[dialog_start:dialog_end]
        self.assertIn('new FlatButton("全选"', dialog)
        self.assertIn('new FlatButton("全不选"', dialog)
        self.assertIn('new FlatButton("确认所选"', dialog)
        self.assertIn("confirmButton.Enabled = selectedCount > 0", dialog)
        self.assertIn("SetAllChecks(true)", dialog)
        self.assertIn("SetAllChecks(false)", dialog)
        self.assertIn("row.AccessibilityObject.Name = description", dialog)
        self.assertNotIn("Timer", dialog)

        start = source[source.index("private async Task StartAnalysisAsync"):]
        start = start[:start.index("private async Task CancelAnalysisAsync")]
        self.assertIn('parameters["selected_video_ids"] = OrderedSelectedVideoIds()', start)
        self.assertIn("SelectedVideoCount() == 0", start)
        send_index = start.index('await bridge.SendAsync("analysis.start", parameters)')
        terminal_guard_index = start.index("if (!analysisRunning) return;", send_index)
        running_text_index = start.index('statusLabel.Text = "正在分析 "', send_index)
        self.assertLess(send_index, terminal_guard_index)
        self.assertLess(terminal_guard_index, running_text_index)
        self.assertIn('analyzeButton.Text = "开始分析（"', source)
        self.assertIn('new FlatButton("查看与修改"', source)

    def test_conflict_dialog_labels_kind_field_and_detail_explicitly(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        details_start = source.index("private string ConflictDetailsText")
        details_end = source.index("private async Task ResolveAndPlayAsync", details_start)
        details = source[details_start:details_end]

        # Keep the three persisted conflict fields independently visible to
        # reviewers.  The labels are UI-only and do not alter the v1/v9
        # conflict schema or its stored values.
        for label in ('". kind: " + kind', '"field: " + field', '"detail: " + detail'):
            with self.subTest(label=label):
                self.assertIn(label, details)

    def test_footer_shows_folder_and_analysis_video_count_progress(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")

        self.assertIn('progressTextLabel.AccessibleName = "任务数量进度"', source)
        self.assertIn('eventName == "media.inspection_progress"', source)
        self.assertIn("private void ApplyMediaInspectionProgress", source)
        self.assertIn('OptionalNumber(data, "video_completed")', source)
        self.assertIn('OptionalNumber(data, "video_total")', source)
        self.assertIn('OptionalNumber(data, "video_remaining")', source)
        self.assertNotIn('if (!completed.HasValue) completed = OptionalNumber(data, "completed")', source)
        self.assertNotIn('if (!total.HasValue) total = OptionalNumber(data, "total")', source)
        self.assertIn('OptionalNumber(data, "completed")', source)
        self.assertIn('OptionalNumber(data, "total")', source)
        self.assertIn('OptionalNumber(data, "remaining")', source)
        self.assertIn('" 个 · 剩余 "', source)
        self.assertIn(
            'ApplyCountProgress(null, 0.0, SelectedVideoCount(), SelectedVideoCount(), "已识别")',
            source,
        )

    def test_runtime_details_are_collapsible_accessible_and_telemetry_driven(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")

        self.assertIn("private const float RuntimeDetailsHeight = 158F", source)
        self.assertIn("rootLayout.RowCount = 4", source)
        self.assertIn("new RowStyle(SizeType.Absolute, 0F)", source)
        self.assertIn("runtimeDetailsPanel.Visible = false", source)
        self.assertIn('new FlatButton("运行详情"', source)
        self.assertIn('detailsToggleButton.Text = expanded ? "收起详情" : "运行详情"', source)
        self.assertIn('detailsToggleButton.AccessibleName = expanded ? "收起运行详情" : "展开运行详情"', source)
        self.assertIn('? "实时快照" : "最后快照"', source)
        self.assertIn('runtimeSystemTitleLabel.Text = systemTitle', source)

        start = source[source.index("private async Task StartAnalysisAsync"):]
        start = start[:start.index("private async Task CancelAnalysisAsync")]
        self.assertIn("ResetRuntimeDetailsForNewAnalysis()", start)
        self.assertIn("SetDetailsExpanded(true)", start)

        handler = source[source.index("private void OnBridgeEvent"):]
        handler = handler[:handler.index("private void OnBridgeClosed")]
        self.assertIn('eventName == "analysis.progress"', handler)
        self.assertIn('eventName == "analysis.telemetry"', handler)
        self.assertIn('runtimeDetails.State = "completed"', handler)
        self.assertIn('runtimeDetails.State = "cancelled"', handler)
        self.assertIn('runtimeDetails.State = "failed"', handler)
        self.assertGreaterEqual(handler.count("ApplyRuntimeDetails(data, true)"), 2)
        progress_handler = handler[handler.index("private void ApplyAnalysisProgress"):]
        telemetry_handler = progress_handler[progress_handler.index("private void ApplyAnalysisTelemetry"):]
        progress_handler = progress_handler[:progress_handler.index("private void ApplyAnalysisTelemetry")]
        telemetry_handler = telemetry_handler[:telemetry_handler.index("private bool ApplyRuntimeProgressBar")]
        self.assertNotIn("SetDetailsExpanded(true)", progress_handler)
        self.assertNotIn("SetDetailsExpanded(true)", telemetry_handler)

        hello = source[source.index("private bool RestoreAnalysisDetails"):]
        hello = hello[:hello.index("private void ApplyLibrary")]
        self.assertIn('ObjectValue(response, "analysis")', hello)
        self.assertIn('ObjectValue(analysis, "telemetry")', hello)
        self.assertIn("ApplyRuntimeDetails(telemetry)", hello)

        protocol_fields = (
            "stage",
            "current_file",
            "role",
            "completed",
            "total",
            "progress",
            "elapsed_seconds",
            "units_per_minute",
            "average_unit_seconds",
            "eta_seconds",
            "utilization_percent",
            "memory_used_mb",
            "memory_total_mb",
            "temperature_c",
            "power_watts",
            "cpu_percent",
            "memory_percent",
            "disk_read_mb_s",
            "disk_write_mb_s",
        )
        for field in protocol_fields:
            with self.subTest(field=field):
                self.assertIn('"' + field + '"', source)

        accessible_fields = (
            "当前阶段",
            "当前文件",
            "当前角色",
            "已完成与总数",
            "完成百分比",
            "已用时间",
            "每分钟处理量",
            "平均单项耗时",
            "预计剩余时间",
            "GPU 利用率",
            "GPU 显存",
            "GPU 温度",
            "GPU 功耗",
            "CPU 利用率",
            "内存使用量",
            "磁盘读取速度",
            "磁盘写入速度",
        )
        for field in accessible_fields:
            with self.subTest(accessible_field=field):
                self.assertIn('MakeRuntimeValueLabel("运行详情 ' + field + '")', source)

        details_start = source.index("private Control BuildRuntimeDetails")
        details_end = source.index("private async Task LoadLibraryAsync", details_start)
        details_source = source[details_start:details_end]
        self.assertNotIn("Timer", details_source)
        self.assertNotIn("Thread.Sleep", details_source)
        self.assertIn("rootLayout.RowStyles[2].Height = expanded ? RuntimeDetailsHeight : 0F", details_source)

    def test_windows_argv_quote_implements_command_line_to_argvw_rules(self) -> None:
        self.assertTrue(EXECUTABLE.is_file(), f"native build artifact missing: {EXECUTABLE}")
        values = (
            r"C:\plain\folder\video.mp4",
            "before" + "\\" + '"' + "after",
            "before" + "\\" * 2 + '"' + "after",
            "C:\\trailing\\",
        )
        script = r"""
$ErrorActionPreference = 'Stop'
$assembly = [Reflection.Assembly]::LoadFrom($env:NATIVE_QUOTE_ASSEMBLY)
$type = $assembly.GetType('NativeVideoSemantic.BridgeClient', $true)
$flags = [Reflection.BindingFlags]::Static -bor [Reflection.BindingFlags]::NonPublic
$method = $type.GetMethod('Quote', $flags)
$values = ConvertFrom-Json $env:NATIVE_QUOTE_CASES
foreach ($value in @($values)) {
    $parameters = New-Object 'object[]' 1
    $parameters[0] = [string]$value
    $quoted = [string]$method.Invoke($null, $parameters)
    [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($quoted))
}
"""
        environment = os.environ.copy()
        environment["NATIVE_QUOTE_ASSEMBLY"] = str(EXECUTABLE)
        environment["NATIVE_QUOTE_CASES"] = json.dumps(values)
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=20,
        )
        self.assertEqual(
            completed.returncode,
            0,
            completed.stderr.decode(errors="replace"),
        )
        actual = [
            base64.b64decode(line).decode("utf-8")
            for line in completed.stdout.splitlines()
            if line.strip()
        ]
        expected = [
            '"' + values[0] + '"',
            '"before' + "\\" * 3 + '"after"',
            '"before' + "\\" * 5 + '"after"',
            '"C:\\trailing' + "\\" * 2 + '"',
        ]
        self.assertEqual(actual, expected)

    def test_bridge_request_lines_are_strict_utf8_without_a_bom(self) -> None:
        self.assertTrue(EXECUTABLE.is_file(), f"native build artifact missing: {EXECUTABLE}")
        values = ("航拍积雪农田，一座小屋坐落在蜿蜒河流旁", "plain ASCII")
        script = r"""
$ErrorActionPreference = 'Stop'
$assembly = [Reflection.Assembly]::LoadFrom($env:NATIVE_UTF8_ASSEMBLY)
$type = $assembly.GetType('NativeVideoSemantic.BridgeClient', $true)
$flags = [Reflection.BindingFlags]::Static -bor [Reflection.BindingFlags]::NonPublic
$method = $type.GetMethod('EncodeLineUtf8', $flags)
$values = ConvertFrom-Json $env:NATIVE_UTF8_CASES
foreach ($value in @($values)) {
    $parameters = New-Object 'object[]' 1
    $parameters[0] = [string]$value
    $bytes = [byte[]]$method.Invoke($null, $parameters)
    [Convert]::ToBase64String($bytes)
}
"""
        environment = os.environ.copy()
        environment["NATIVE_UTF8_ASSEMBLY"] = str(EXECUTABLE)
        environment["NATIVE_UTF8_CASES"] = json.dumps(values, ensure_ascii=False)
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=20,
        )
        self.assertEqual(
            completed.returncode,
            0,
            completed.stderr.decode(errors="replace"),
        )
        actual = [
            base64.b64decode(line)
            for line in completed.stdout.splitlines()
            if line.strip()
        ]
        expected = [(value + "\n").encode("utf-8") for value in values]
        self.assertEqual(actual, expected)
        for payload in actual:
            self.assertFalse(payload.startswith(b"\xef\xbb\xbf"))

    def test_job_object_and_bridge_startup_have_fail_closed_cleanup(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        job_start = source.index("internal sealed class ProcessJob")
        bridge_start = source.index("internal sealed class BridgeClient", job_start)
        job_source = source[job_start:bridge_start]
        job_constructor_start = job_source.index("internal ProcessJob()")
        job_add_start = job_source.index("internal void Add", job_constructor_start)
        job_constructor = job_source[job_constructor_start:job_add_start]
        send_start = source.index("internal Task<", bridge_start)
        constructor = source[bridge_start:send_start]

        self.assertIn("LimitFlags = 0x00002000", job_source)
        self.assertIn("SetInformationJobObject(handle, 9", job_source)
        self.assertIn("AssignProcessToJobObject", job_source)
        self.assertIn("CloseHandle(handle)", job_source)
        self.assertIn("catch", job_constructor)
        self.assertIn("CloseHandle(handle)", job_constructor)
        self.assertIn("handle = IntPtr.Zero", job_constructor)
        self.assertLess(
            job_constructor.index("try"),
            job_constructor.index("Marshal.AllocHGlobal"),
            "unmanaged allocation must be inside the constructor cleanup boundary",
        )
        self.assertRegex(
            job_constructor,
            r"if\s*\(pointer\s*!=\s*IntPtr\.Zero\)[\s\S]*Marshal\.FreeHGlobal",
        )

        self.assertIn("process.Start()", constructor)
        self.assertIn("new ProcessJob()", constructor)
        self.assertIn(".Add(", constructor)
        self.assertIn("StandardOutputEncoding = new UTF8Encoding(false, true)", constructor)
        self.assertIn("standardInput = process.StandardInput.BaseStream", constructor)
        self.assertIn("WriteLineUtf8(line)", source)
        self.assertIn("new UTF8Encoding(false, true).GetBytes", source)
        self.assertIn("catch", constructor)
        self.assertRegex(constructor, r"\.Kill\s*\(")
        self.assertRegex(constructor, r"\.Dispose\s*\(")

    def test_playback_uses_verified_media_identity_and_bounded_time_range(self) -> None:
        source = CSHARP.read_text(encoding="utf-8")
        start = source.index("private async Task ResolveAndPlayAsync")
        end = source.index("private static void RevealFile", start)
        playback = source[start:end]
        self.assertIn('SendAsync("media.resolve"', playback)
        self.assertIn('"-hide_banner -loglevel error -autoexit -ss "', playback)
        self.assertIn('" -t "', playback)
        self.assertIn("Math.Max(0.001, end - start)", playback)
        self.assertIn("CultureInfo.InvariantCulture", playback)
        self.assertIn("BridgeClient.Quote(path)", playback)
        self.assertIn("UseShellExecute = false", playback)

    def test_manifest_is_non_elevated_and_dpi_aware(self) -> None:
        manifest = MANIFEST.read_text(encoding="utf-8").casefold()
        self.assertIn('level="asinvoker"', manifest)
        self.assertTrue("permonitorv2" in manifest or "dpiAware".casefold() in manifest)

    def test_native_distribution_contains_a_real_windows_executable(self) -> None:
        self.assertTrue(EXECUTABLE.is_file(), f"native build artifact missing: {EXECUTABLE}")
        self.assertGreater(EXECUTABLE.stat().st_size, 4096)
        self.assertEqual(EXECUTABLE.read_bytes()[:2], b"MZ")
        self.assertTrue(CONFIG.is_file(), f"runtime configuration missing: {CONFIG}")
        config = CONFIG.read_text(encoding="utf-8").casefold()
        self.assertNotIn("http", config)
        self.assertNotIn("workbench", config)


if __name__ == "__main__":
    unittest.main()
