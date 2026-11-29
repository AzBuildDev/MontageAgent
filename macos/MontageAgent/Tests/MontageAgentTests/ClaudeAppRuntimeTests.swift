import Foundation
import Combine
import XCTest
@testable import MontageAgent

final class ClaudeAppRuntimeTests: XCTestCase {
    private static let fakeClaude = """
    #!/usr/bin/env python3
    import json, os, sys, time
    record = {"pid": os.getpid(), "args": sys.argv[1:], "auto_memory_disabled": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")}
    with open(os.path.join(os.getcwd(), "starts.log"), "a") as f:
        f.write(json.dumps(record) + "\\n")
    for line in sys.stdin:
        if not line.strip():
            continue
        payload = json.loads(line)
        text = payload["message"]["content"][0]["text"]
        print(json.dumps({"type":"system", "subtype":"init", "session_id":"session-runtime", "tools":["mcp__montage-engine__montage_analyze_reference_video", "mcp__montage-engine__montage_apply_openmontage_music", "mcp__montage-engine__montage_attach_phase17_review", "mcp__montage-engine__montage_build_candidate_review_bootstrap_handoff", "mcp__montage-engine__montage_build_phase18a_bootstrap_handoff", "mcp__montage-engine__montage_build_phase18a_live_handoff", "mcp__montage-engine__montage_capabilities", "mcp__montage-engine__montage_commit_reference_frame_review", "mcp__montage-engine__montage_confirm_windows_evidence", "mcp__montage-engine__montage_create_discover_run", "mcp__montage-engine__montage_create_idea_run", "mcp__montage-engine__montage_create_openmontage_capture_continuation", "mcp__montage-engine__montage_create_reference_run", "mcp__montage-engine__montage_execute_direct_v2_edit", "mcp__montage-engine__montage_execute_openmontage_edit", "mcp__montage-engine__montage_execute_openmontage_source_color", "mcp__montage-engine__montage_execute_openmontage_style", "mcp__montage-engine__montage_import_delivery", "mcp__montage-engine__montage_import_phase18a_live_result", "mcp__montage-engine__montage_import_phase18b1", "mcp__montage-engine__montage_import_phase18b2", "mcp__montage-engine__montage_inspect_openmontage_picture", "mcp__montage-engine__montage_inspect_openmontage_source_color", "mcp__montage-engine__montage_inspect_retrieval_v2_delivery", "mcp__montage-engine__montage_inspect_run", "mcp__montage-engine__montage_list_discover_directions", "mcp__montage-engine__montage_list_music_library", "mcp__montage-engine__montage_list_runs", "mcp__montage-engine__montage_prepare_direct_v2_edit", "mcp__montage-engine__montage_prepare_openmontage_edit", "mcp__montage-engine__montage_prepare_openmontage_music", "mcp__montage-engine__montage_prepare_openmontage_source_color", "mcp__montage-engine__montage_prepare_openmontage_style", "mcp__montage-engine__montage_prepare_phase18a_dry_run", "mcp__montage-engine__montage_prepare_reference_vision_job", "mcp__montage-engine__montage_preview_candidate_review_plan", "mcp__montage-engine__montage_preview_delivery", "mcp__montage-engine__montage_preview_phase17_review", "mcp__montage-engine__montage_preview_phase18b1", "mcp__montage-engine__montage_preview_phase18b2", "mcp__montage-engine__montage_preview_windows_evidence_review", "mcp__montage-engine__montage_read_openmontage_guidance", "mcp__montage-engine__montage_reconcile_openmontage_completed_delivery", "mcp__montage-engine__montage_reconcile_openmontage_delivery_settings", "mcp__montage-engine__montage_reconcile_openmontage_delivery_start", "mcp__montage-engine__montage_reconcile_openmontage_music", "mcp__montage-engine__montage_reinspect_openmontage_final", "mcp__montage-engine__montage_reinspect_openmontage_music", "mcp__montage-engine__montage_render_openmontage_final", "mcp__montage-engine__montage_review_windows_evidence_disputes", "mcp__montage-engine__montage_search_local_semantic_index", "mcp__montage-engine__montage_search_music", "mcp__montage-engine__montage_search_retrieval_v2"], "mcp_servers":[{"name":n,"status":"connected"} for n in ["montage-engine","davinci-resolve-pro","davinci-resolve-advanced"]]}), flush=True)
        print(json.dumps({"type":"stream_event", "event":{"type":"content_block_delta", "index":0, "delta":{"type":"text_delta", "text":"ok:" + text}}}), flush=True)
        if text == "wait":
            time.sleep(5)
        print(json.dumps({"type":"result", "subtype":"success"}), flush=True)
    """

    private func makeWorkspace() throws -> (URL, URL) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-app-runtime-\(UUID().uuidString)")
        try FileManager.default.createDirectory(
            at: root.appendingPathComponent(".claude"),
            withIntermediateDirectories: true
        )
        try "{}".write(
            to: root.appendingPathComponent(".claude/montage-mcp.json"),
            atomically: true,
            encoding: .utf8
        )
        let executable = root.appendingPathComponent("fake-claude")
        try Self.fakeClaude.write(to: executable, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: executable.path)
        return (root, executable)
    }

    private func context(
        workspace: URL,
        idea: String,
        runProjection: MontageRunProjection? = nil
    ) throws -> String {
        let canonicalWorkspace = try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.path))
        let state = MontageOrchestrationState(
            workspaceRoot: canonicalWorkspace,
            mode: .create,
            profile: .storyMontage,
            targetDurationSeconds: 30,
            idea: idea,
            materialSource: .inventory(path: workspace.appendingPathComponent("media").path),
            referenceVideoPath: "",
            runProjection: runProjection,
            engineHealth: .unknown
        )
        return try MontageContextSnapshot(state: state).makeSystemContextJSON()
    }

    private func liveHandoff(runID: String) -> Phase18ALiveHandoff {
        let current: JSONValue = .object([
            "action": .string("get_current"),
            "timeline_id": .string("duplicate-id"),
            "timeline_name": .string("Duplicate"),
        ])
        return Phase18ALiveHandoff(
            schemaVersion: 1,
            kind: "phase18a_live_execution_handoff",
            runID: runID,
            manifestSHA256: String(repeating: "a", count: 64),
            executionContext: "production",
            useContext: "production",
            resolveMediaInventorySHA256: String(repeating: "b", count: 64),
            boundResolveEditPlanSHA256: String(repeating: "c", count: 64),
            resolveExecutionRequestSHA256: String(repeating: "d", count: 64),
            resolveExecutionReceiptSHA256: String(repeating: "e", count: 64),
            originalTimelineID: "original-id",
            originalTimelineName: "Original",
            duplicateTimelineID: "duplicate-id",
            duplicateTimelineName: "Duplicate",
            requestSteps: [
                Phase18ALiveRequestStep(
                    sequence: 1, tool: "timeline", action: "set_current",
                    targetTimelineID: "duplicate-id", params: .object(["index": .number(2)]),
                    expectedReadback: current, readbackRequired: true
                ),
                Phase18ALiveRequestStep(
                    sequence: 2, tool: "timeline", action: "get_current",
                    targetTimelineID: "duplicate-id", params: .object([:]),
                    expectedReadback: current, readbackRequired: true
                ),
                Phase18ALiveRequestStep(
                    sequence: 3, tool: "timeline", action: "get_current",
                    targetTimelineID: "duplicate-id", params: .object([:]),
                    expectedReadback: current, readbackRequired: true
                ),
                Phase18ALiveRequestStep(
                    sequence: 4, tool: "media_pool", action: "append_to_timeline",
                    targetTimelineID: "duplicate-id",
                    params: .object(["clip_infos": .array([.object(["media_pool_item_id": .string("mpi-1")])])]),
                    expectedReadback: nil, readbackRequired: true
                ),
            ],
            approvalPolicy: Phase18AApprovalPolicy(
                humanApprovalRequired: true,
                ephemeralConfirmTokenRequiredAtExecution: true,
                confirmTokenPersisted: false,
                timelineVersioningRequired: true
            ),
            requiresExplicitHumanConfirmation: true,
            ephemeralConfirmTokenRequired: true,
            confirmTokenPersisted: false,
            liveExecutor: "davinci-resolve-pro"
        )
    }

    private func bootstrapHandoff(runID: String) -> Phase18ABootstrapHandoff {
        Phase18ABootstrapHandoff(
            schemaVersion: 1,
            kind: "phase18a_bootstrap_handoff",
            runID: runID,
            manifestSHA256: String(repeating: "f", count: 64),
            executionContext: "production",
            planID: "plan-runtime-bootstrap",
            requestSteps: [
                Phase18ABootstrapRequestStep(
                    sequence: 1,
                    tool: "resolve_control",
                    action: "launch",
                    targetTimelineID: nil,
                    params: .object([:]),
                    readbackRequired: true
                )
            ],
            approvalPolicy: Phase18AApprovalPolicy(
                humanApprovalRequired: true,
                ephemeralConfirmTokenRequiredAtExecution: true,
                confirmTokenPersisted: false,
                timelineVersioningRequired: true
            ),
            requiresExplicitHumanConfirmation: true,
            liveExecutor: "davinci-resolve-pro"
        )
    }

    private func collect(_ handle: ClaudeRunHandle) async throws -> [ClaudeSessionEvent] {
        var events: [ClaudeSessionEvent] = []
        for try await event in handle.events { events.append(event) }
        return events
    }

    private func startRecords(_ workspace: URL) throws -> [[String: Any]] {
        let text = try String(contentsOf: workspace.appendingPathComponent("starts.log"), encoding: .utf8)
        return try text.split(separator: "\n").map { line in
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any])
        }
    }

    func testNativeVisionReadRequiresValidatedOptInAndRetainsScopedArguments() async throws {
        for variant in ["valid", "missing", "wrong-model", "wrong-endpoint", "wrong-root"] {
            let (workspace, executable) = try makeWorkspace()
            defer { try? FileManager.default.removeItem(at: workspace) }
            var env = [
                "MONTAGE_NATIVE_VISION": "deepseek-flash",
                "ANTHROPIC_MODEL": "deepseek-flash",
                "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                "MONTAGE_NATIVE_VISION_ROOT": workspace.path,
            ]
            if variant == "wrong-model" { env["ANTHROPIC_MODEL"] = "other" }
            if variant == "wrong-endpoint" { env["ANTHROPIC_BASE_URL"] = "https://example.invalid" }
            if variant == "wrong-root" { env["MONTAGE_NATIVE_VISION_ROOT"] = "/tmp" }
            if variant != "missing" {
                try JSONSerialization.data(withJSONObject: ["env": env]).write(
                    to: workspace.appendingPathComponent(".claude/settings.local.json"))
            }
            let runtime = ClaudeAppRuntime(configuration: ClaudeSessionConfiguration(
                executablePath: executable.path, workspaceRoot: workspace.path))
            defer { runtime.resetSession() }
            _ = try await collect(runtime.start(
                prompt: "one", montageContextJSON: try context(workspace: workspace, idea: "idea"),
                resumeSessionID: nil))
            let records = try startRecords(workspace)
            let args = try XCTUnwrap(records.first?["args"] as? [String])
            let toolsIndex = try XCTUnwrap(args.firstIndex(of: "--tools"))
            XCTAssertEqual(args[toolsIndex + 1], variant == "valid" ? "Read" : "", variant)
            XCTAssertTrue(args.contains("--strict-mcp-config"), variant)
            XCTAssertTrue(args.contains("--disable-slash-commands"), variant)
            XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--permission-mode")) + 1], "manual")
            XCTAssertNotNil(args.firstIndex(of: "--settings"))
            XCTAssertFalse(args.contains("Bash"))
            XCTAssertFalse(args.contains("Write"))
            let instruction = args[try XCTUnwrap(args.firstIndex(of: "--append-system-prompt")) + 1]
            XCTAssertEqual(instruction.contains("受 App 权限钩子治理的 Read"), variant == "valid")
            XCTAssertEqual(instruction.contains("本轮没有 Read"), variant != "valid")
            if variant == "valid" {
                // Inspect the runtime-issued token without adding a production issuance seam.
                let capability = try XCTUnwrap(Mirror(reflecting: runtime).children.first {
                    $0.label == "nativeVisionReadCapability"
                }?.value as? ClaudeNativeVisionReadCapability)
                var bound = ClaudePersistentSessionConfiguration(
                    executablePath: executable.path, workspaceRoot: workspace.path,
                    settingsPath: capability.settingsPath, nativeVisionReadCapability: capability)
                XCTAssertNoThrow(try ClaudePersistentSessionClient.validate(bound))
                bound.permissionMode = .dontAsk
                XCTAssertThrowsError(try ClaudePersistentSessionClient.validate(bound))
                bound.permissionMode = .manual
                let unrelatedSettings = workspace.appendingPathComponent("other-settings.json")
                try "{}".write(to: unrelatedSettings, atomically: true, encoding: .utf8)
                bound.settingsPath = unrelatedSettings.path
                XCTAssertThrowsError(try ClaudePersistentSessionClient.validate(bound))
                bound.settingsPath = capability.settingsPath
                bound.mcpConfigPath = workspace.appendingPathComponent(".claude/montage-mcp.json").path
                bound.workspaceRoot = "/tmp"
                XCTAssertThrowsError(try ClaudePersistentSessionClient.validate(bound))
                for discussion in [false, true] {
                    let resumed = ClaudePersistentSessionClient.arguments(
                        permissionMode: .manual, mcpConfigPath: "mcp",
                        settingsPath: capability.settingsPath, nativeVisionReadCapability: capability,
                        resumeSessionID: "session-runtime", systemInstruction: "context",
                        conversationOnly: discussion)
                    XCTAssertEqual(resumed[try XCTUnwrap(resumed.firstIndex(of: "--tools")) + 1], discussion ? "" : "Read")
                    XCTAssertEqual(resumed[try XCTUnwrap(resumed.firstIndex(of: "--resume")) + 1], "session-runtime")
                }
                var state = MontageOrchestrationState.default
                state.setWorkspaceRoot(try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.path)))
                let discussionJSON = try MontageConversationContext(state: state).makeSystemContextJSON()
                _ = try await collect(runtime.start(prompt: "discuss", montageContextJSON: discussionJSON, resumeSessionID: "session-runtime"))
                let discussionArgs = try XCTUnwrap(startRecords(workspace).last?["args"] as? [String])
                XCTAssertEqual(discussionArgs[try XCTUnwrap(discussionArgs.firstIndex(of: "--tools")) + 1], "")
                let discussionInstruction = discussionArgs[try XCTUnwrap(discussionArgs.firstIndex(of: "--append-system-prompt")) + 1]
                XCTAssertFalse(discussionInstruction.contains("受 App 权限钩子治理的 Read"))
                runtime.resetSession()
                try FileManager.default.removeItem(at: workspace.appendingPathComponent(".claude/settings.local.json"))
                _ = try await collect(runtime.start(prompt: "reset", montageContextJSON: try context(workspace: workspace, idea: "reset"), resumeSessionID: nil))
                let resetArgs = try XCTUnwrap(startRecords(workspace).last?["args"] as? [String])
                XCTAssertEqual(resetArgs[try XCTUnwrap(resetArgs.firstIndex(of: "--tools")) + 1], "")
            }
        }
    }

    func testProductionAdapterReusesProcessAndRestartsWithResumeWhenContextChanges() async throws {
        let (workspace, executable) = try makeWorkspace()
        defer { try? FileManager.default.removeItem(at: workspace) }
        let configuration = ClaudeSessionConfiguration(
            executablePath: executable.path,
            workspaceRoot: workspace.path
        )
        let runtime = ClaudeAppRuntime(configuration: configuration)
        defer { runtime.resetSession() }

        let first = try runtime.start(
            prompt: "one",
            montageContextJSON: try context(workspace: workspace, idea: "idea-a"),
            resumeSessionID: nil
        )
        let firstEvents = try await collect(first)
        XCTAssertTrue(firstEvents.contains(.textDelta("ok:one")))

        let second = try runtime.start(
            prompt: "two",
            montageContextJSON: try context(workspace: workspace, idea: "idea-a"),
            resumeSessionID: "session-runtime"
        )
        let secondEvents = try await collect(second)
        XCTAssertTrue(secondEvents.contains(.textDelta("ok:two")))
        XCTAssertEqual(try startRecords(workspace).count, 1, "相同上下文必须复用同一个进程")

        let third = try runtime.start(
            prompt: "three",
            montageContextJSON: try context(workspace: workspace, idea: "idea-b"),
            resumeSessionID: "session-runtime"
        )
        let thirdEvents = try await collect(third)
        XCTAssertTrue(thirdEvents.contains(.textDelta("ok:three")))
        let records = try startRecords(workspace)
        XCTAssertEqual(records.count, 2, "上下文变化必须重启进程")
        let secondArgs = try XCTUnwrap(records[1]["args"] as? [String])
        XCTAssertEqual(secondArgs[secondArgs.firstIndex(of: "--resume")! + 1], "session-runtime")
        XCTAssertNotNil(secondArgs.firstIndex(of: "--settings"), "重启后仍必须使用 PreToolUse 临时设置")
        XCTAssertFalse(secondArgs.contains(where: { $0.contains("Bearer ") }), "bearer 不进入进程参数")
    }

    func testStopThenImmediateSendRetiresOldClientBeforeResume() async throws {
        let (workspace, executable) = try makeWorkspace()
        defer { try? FileManager.default.removeItem(at: workspace) }
        let runtime = ClaudeAppRuntime(configuration: .init(executablePath: executable.path, workspaceRoot: workspace.path))
        defer { runtime.resetSession() }
        let json = try context(workspace: workspace, idea: "same-context")
        let first = try runtime.start(prompt: "wait", montageContextJSON: json, resumeSessionID: nil)
        var iterator = first.events.makeAsyncIterator()
        while let event = try await iterator.next() {
            if event == .textDelta("ok:wait") { break }
        }
        first.cancel()
        let resumed = try runtime.start(prompt: "after-stop", montageContextJSON: json, resumeSessionID: "session-runtime")
        let events = try await collect(resumed)
        XCTAssertTrue(events.contains(.textDelta("ok:after-stop")))
        let records = try startRecords(workspace)
        XCTAssertEqual(records.count, 2, "Stop must not reuse the closing process")
        XCTAssertNotEqual(records[0]["pid"] as? Int, records[1]["pid"] as? Int)
        let arguments = try XCTUnwrap(records[1]["args"] as? [String])
        XCTAssertEqual(arguments[try XCTUnwrap(arguments.firstIndex(of: "--resume")) + 1], "session-runtime")
        first.cancel() // A late old handle cannot close the new persistent client.
        let third = try runtime.start(prompt: "still-alive", montageContextJSON: json, resumeSessionID: "session-runtime")
        let thirdEvents = try await collect(third)
        XCTAssertTrue(thirdEvents.contains(.textDelta("ok:still-alive")))
        XCTAssertEqual(try startRecords(workspace).count, 2)
    }

    @MainActor
    func testSelectedTaskAdmissionWaitsAndOldApprovalCannotSurviveSwitchBack() async throws {
        let (workspace, executable) = try makeWorkspace()
        defer { try? FileManager.default.removeItem(at: workspace) }
        let root = try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.path))
        let plan = root + "/work/task/assembly-plan.json"
        try FileManager.default.createDirectory(atPath: root + "/work/task", withIntermediateDirectories: true)
        try Data("{}".utf8).write(to: URL(fileURLWithPath: plan))
        func selection(_ hash: String, jobID: String = "task") throws -> MontageSelectedOpenMontageContext {
            let selectedPlan = root + "/work/" + jobID + "/assembly-plan.json"
            try FileManager.default.createDirectory(atPath: root + "/work/" + jobID, withIntermediateDirectories: true)
            if !FileManager.default.fileExists(atPath: selectedPlan) {
                try Data("{}".utf8).write(to: URL(fileURLWithPath: selectedPlan))
            }
            let row: [String: Any] = ["job_id": jobID, "plan_path": selectedPlan, "plan_sha256": hash,
                "status": "assembly_plan_ready", "shot_count": 2, "duration_seconds": 30,
                "deferred_components": [], "semantic_confirmation_required": false]
            let job = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
            XCTAssertTrue(MontageContextSnapshot.isValidSHA256(job.planSHA256))
            return try MontageSelectedOpenMontageContext(job: job, workspaceRoot: root)
        }
        let selected = try selection(String(repeating: "a", count: 64))
        // The request targets the new selection before canonical readback publishes it.
        // This must not retire the bridge request that caused that readback.
        let subject = CurrentValueSubject<MontageSelectedOpenMontageContext?, Never>(
            try selection(String(repeating: "c", count: 64), jobID: "parent-task"))
        let readiness = CurrentValueSubject<Bool, Never>(true)
        let runtime = ClaudeAppRuntime(configuration: .init(executablePath: executable.path, workspaceRoot: root))
        defer { runtime.resetSession() }
        runtime.bindSelectedOpenMontageContext(subject.eraseToAnyPublisher())
        runtime.bindSelectedOpenMontageReadiness(readiness.eraseToAnyPublisher())
        var readbacks = 0
        runtime.onSelectedOpenMontageReadback {
            readbacks += 1
            readiness.send(false)
            try? await Task.sleep(nanoseconds: 200_000_000)
            subject.send(selected)
            readiness.send(true)
            return true
        }
        let handle = try runtime.start(prompt: "ready", montageContextJSON: context(workspace: workspace, idea: "resume"), resumeSessionID: nil)
        _ = try await collect(handle)
        let record = try XCTUnwrap(startRecords(workspace).first)
        let arguments = try XCTUnwrap(record["args"] as? [String])
        let settingsPath = arguments[try XCTUnwrap(arguments.firstIndex(of: "--settings")) + 1]
        let settings = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: settingsPath))) as? [String: Any])
        let hooks = try XCTUnwrap(settings["hooks"] as? [String: Any])
        let group = try XCTUnwrap((hooks["PreToolUse"] as? [[String: Any]])?.first)
        let hook = try XCTUnwrap((group["hooks"] as? [[String: Any]])?.first)
        var request = URLRequest(url: try XCTUnwrap(URL(string: try XCTUnwrap(hook["url"] as? String))))
        request.httpMethod = "POST"
        request.timeoutInterval = 8
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        for (key, value) in try XCTUnwrap(hook["headers"] as? [String: String]) { request.setValue(value, forHTTPHeaderField: key) }
        request.httpBody = try JSONSerialization.data(withJSONObject: [
            "session_id": "session-runtime", "cwd": root, "hook_event_name": "PreToolUse",
            "tool_name": "mcp__montage-engine__montage_execute_openmontage_edit",
            "tool_input": ["plan_path": plan, "plan_sha256": selected.planSHA256]])
        let response = Task { try await URLSession.shared.data(for: request) }
        let concurrentResponse = Task { try await URLSession.shared.data(for: request) }
        for _ in 0..<150 where runtime.pendingApprovals.count < 2 { try await Task.sleep(nanoseconds: 20_000_000) }
        guard let approval = runtime.pendingApprovals.first else {
            let (data, _) = try await response.value
            XCTFail("No approval; readbacks=\(readbacks) response=\(String(decoding: data, as: UTF8.self).prefix(500))")
            return
        }
        XCTAssertEqual(readbacks, 1, "concurrent permissions share one canonical readback")
        XCTAssertEqual(runtime.pendingApprovals.count, 2)
        readiness.send(false)
        runtime.allowOnce(approval.id)
        XCTAssertEqual(runtime.pendingApprovals.first?.id, approval.id, "loading must suspend, not allow or discard")
        readiness.send(true)
        subject.send(try selection(String(repeating: "b", count: 64)))
        subject.send(selected)
        runtime.allowOnce(approval.id)
        let (data, _) = try await response.value
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        let output = try XCTUnwrap(object["hookSpecificOutput"] as? [String: Any])
        XCTAssertEqual(output["permissionDecision"] as? String, "deny")
        let (concurrentData, _) = try await concurrentResponse.value
        let concurrentObject = try XCTUnwrap(JSONSerialization.jsonObject(with: concurrentData) as? [String: Any])
        XCTAssertEqual((concurrentObject["hookSpecificOutput"] as? [String: Any])?["permissionDecision"] as? String, "deny")
        XCTAssertTrue(runtime.pendingApprovals.isEmpty)
        runtime.onSelectedOpenMontageReadback { false }
        let (failedData, _) = try await URLSession.shared.data(for: request)
        let failedObject = try XCTUnwrap(JSONSerialization.jsonObject(with: failedData) as? [String: Any])
        let failedOutput = try XCTUnwrap(failedObject["hookSpecificOutput"] as? [String: Any])
        XCTAssertEqual(failedOutput["permissionDecision"] as? String, "deny")
        XCTAssertTrue((failedOutput["permissionDecisionReason"] as? String)?.contains("读回失败") == true)
        XCTAssertTrue(runtime.pendingApprovals.isEmpty)
        var heldReadbackStarted = false
        runtime.onSelectedOpenMontageReadback {
            heldReadbackStarted = true
            do { try await Task.sleep(nanoseconds: 5_000_000_000) } catch { return false }
            return false
        }
        let retiredResponse = Task { try await URLSession.shared.data(for: request) }
        for _ in 0..<100 where !heldReadbackStarted { try await Task.sleep(nanoseconds: 20_000_000) }
        XCTAssertTrue(heldReadbackStarted)
        runtime.resetSession()
        runtime.onSelectedOpenMontageReadback { true }
        let restarted = try runtime.start(prompt: "after-reset", montageContextJSON: context(workspace: workspace, idea: "resume"), resumeSessionID: nil)
        _ = try await collect(restarted)
        let newRecord = try XCTUnwrap(startRecords(workspace).last)
        let newArguments = try XCTUnwrap(newRecord["args"] as? [String])
        let newSettingsPath = newArguments[try XCTUnwrap(newArguments.firstIndex(of: "--settings")) + 1]
        let newSettings = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: newSettingsPath))) as? [String: Any])
        let newHooks = try XCTUnwrap(newSettings["hooks"] as? [String: Any])
        let newGroup = try XCTUnwrap((newHooks["PreToolUse"] as? [[String: Any]])?.first)
        let newHook = try XCTUnwrap((newGroup["hooks"] as? [[String: Any]])?.first)
        var newRequest = request
        newRequest.url = try XCTUnwrap(URL(string: try XCTUnwrap(newHook["url"] as? String)))
        for (key, value) in try XCTUnwrap(newHook["headers"] as? [String: String]) { newRequest.setValue(value, forHTTPHeaderField: key) }
        let newResponse = Task { try await URLSession.shared.data(for: newRequest) }
        for _ in 0..<150 where runtime.pendingApprovals.isEmpty { try await Task.sleep(nanoseconds: 20_000_000) }
        let newApproval = try XCTUnwrap(runtime.pendingApprovals.first)
        runtime.allowOnce(newApproval.id)
        let (newData, _) = try await newResponse.value
        let newObject = try XCTUnwrap(JSONSerialization.jsonObject(with: newData) as? [String: Any])
        XCTAssertEqual((newObject["hookSpecificOutput"] as? [String: Any])?["permissionDecision"] as? String, "allow")
        _ = try? await retiredResponse.value
    }

    @MainActor
    func testStopResetAndTimeoutDenyVisibleApprovalWhileChildIgnoresTermination() async throws {
        for mode in ["stop", "reset", "timeout"] {
            let (workspace, executable) = try makeWorkspace()
            defer { try? FileManager.default.removeItem(at: workspace) }
            // A real child acknowledges TERM but stays alive until KILL. The
            // acknowledgement proves the click occurs inside cleanup, not after it.
            let script = Self.fakeClaude
                .replacingOccurrences(of: "import json, os, sys, time", with: "import json, os, sys, time, signal\nsignal.signal(signal.SIGTERM, lambda *_: open('term-seen', 'w').close())")
                .replacingOccurrences(of: "time.sleep(5)", with: "\n        while True: time.sleep(0.01)")
            try script.write(to: executable, atomically: true, encoding: .utf8)
            let root = try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.path))
            let plan = root + "/work/task/assembly-plan.json"
            try FileManager.default.createDirectory(atPath: root + "/work/task", withIntermediateDirectories: true)
            try Data("{}".utf8).write(to: URL(fileURLWithPath: plan))
            let row: [String: Any] = ["job_id": "task", "plan_path": plan,
                "plan_sha256": String(repeating: "a", count: 64), "status": "assembly_plan_ready",
                "shot_count": 2, "duration_seconds": 30, "deferred_components": [], "semantic_confirmation_required": false]
            let job = try JSONDecoder().decode(OpenMontageJob.self, from: JSONSerialization.data(withJSONObject: row))
            let selected = try MontageSelectedOpenMontageContext(job: job, workspaceRoot: root)
            let runtime = ClaudeAppRuntime(configuration: .init(executablePath: executable.path, workspaceRoot: root),
                requestTimeoutPolicy: mode == "timeout" ? .init(response: 1, tool: 1, completion: 1) : .production)
            defer { runtime.resetSession() }
            runtime.bindSelectedOpenMontageContext(Just(selected).eraseToAnyPublisher())
            runtime.bindSelectedOpenMontageReadiness(Just(true).eraseToAnyPublisher())
            runtime.onSelectedOpenMontageReadback { true }
            let handle = try runtime.start(prompt: "wait", montageContextJSON: context(workspace: workspace, idea: "cancel"), resumeSessionID: nil)
            var iterator = handle.events.makeAsyncIterator()
            while let event = try await iterator.next() { if event == .textDelta("ok:wait") { break } }
            let arguments = try XCTUnwrap(startRecords(workspace).first?["args"] as? [String])
            let settingsPath = arguments[try XCTUnwrap(arguments.firstIndex(of: "--settings")) + 1]
            let settings = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: settingsPath))) as? [String: Any])
            let hooks = try XCTUnwrap(settings["hooks"] as? [String: Any])
            let group = try XCTUnwrap((hooks["PreToolUse"] as? [[String: Any]])?.first)
            let hook = try XCTUnwrap((group["hooks"] as? [[String: Any]])?.first)
            var request = URLRequest(url: try XCTUnwrap(URL(string: try XCTUnwrap(hook["url"] as? String))))
            request.httpMethod = "POST"
            request.timeoutInterval = 8
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            for (key, value) in try XCTUnwrap(hook["headers"] as? [String: String]) { request.setValue(value, forHTTPHeaderField: key) }
            request.httpBody = try JSONSerialization.data(withJSONObject: ["session_id": "session-runtime", "cwd": root,
                "hook_event_name": "PreToolUse", "tool_name": "mcp__montage-engine__montage_execute_openmontage_edit",
                "tool_input": ["plan_path": plan, "plan_sha256": selected.planSHA256]])
            let response = Task { try await URLSession.shared.data(for: request) }
            for _ in 0..<150 where runtime.pendingApprovals.isEmpty { try await Task.sleep(nanoseconds: 20_000_000) }
            let approval = try XCTUnwrap(runtime.pendingApprovals.first)
            if mode == "reset" { runtime.resetSession() }
            else if mode == "stop" { handle.cancel() }
            else {
                // Hold the MainActor after the visible approval was captured.
                // Its removal cannot run, and no consumer advances public events.
                // The deadline worker must revoke authority independently.
                let until = Date().addingTimeInterval(1.3)
                while Date() < until { usleep(10_000) }
                XCTAssertTrue(runtime.pendingApprovals.contains { $0.id == approval.id },
                    "Exercise an approval that is still visibly present")
                XCTAssertFalse(FileManager.default.fileExists(atPath: root + "/term-seen"),
                    "Authority must be gone before TERM cleanup")
            }
            // Exercise the immediate click before published approval removal.
            runtime.allowOnce(approval.id)
            let (data, _) = try await response.value
            let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
            XCTAssertEqual((object["hookSpecificOutput"] as? [String: Any])?["permissionDecision"] as? String, "deny")
            for _ in 0..<450 where !FileManager.default.fileExists(atPath: root + "/term-seen") { try await Task.sleep(nanoseconds: 10_000_000) }
            XCTAssertTrue(FileManager.default.fileExists(atPath: root + "/term-seen"), "Child must actually enter the TERM cleanup window")
            let pid = Int32(try XCTUnwrap(startRecords(workspace).first?["pid"] as? Int))
            XCTAssertEqual(kill(pid, 0), 0, "Child must still be alive during the stale approval click")
            runtime.allowOnce(approval.id)
        }
    }

    func testExecutionApprovalBindsRunAndGateWithoutExtraHashing() {
        let workspace = "/Users/test/montage-workspace"
        let input: [String: Any] = ["run_id": "run-current", "bundle_path": "\(workspace)/bundle.json"]
        let decision = ClaudeToolRiskPolicy.classify(
            toolName: "mcp__montage-engine__montage_import_delivery",
            toolInput: input,
            workspaceRoot: workspace
        )
        XCTAssertEqual(decision.classification, .requireApproval)
        XCTAssertTrue(decision.requiresRunBinding)
        XCTAssertTrue(decision.requiresGateBinding)
        XCTAssertTrue(ClaudeAppRuntime.executionBindingMatches(
            decision: decision,
            toolInput: input,
            currentRunID: "run-current",
            currentApprovalGate: "delivery"
        ))
        XCTAssertFalse(ClaudeAppRuntime.executionBindingMatches(
            decision: decision,
            toolInput: input,
            currentRunID: "run-other",
            currentApprovalGate: "delivery"
        ))
        XCTAssertFalse(ClaudeAppRuntime.executionBindingMatches(
            decision: decision,
            toolInput: input,
            currentRunID: "run-current",
            currentApprovalGate: nil
        ))
    }

    func testConversationRuntimeKeepsBuiltinToolsDisabledAndNoStaleHandoff() async throws {
        let (workspace, executable) = try makeWorkspace()
        defer { try? FileManager.default.removeItem(at: workspace) }
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.path)))
        let discussion = try MontageConversationContext(state: state).makeSystemContextJSON()
        let attached = try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(
            discussion, handoff: liveHandoff(runID: "run-old")
        )
        XCTAssertEqual(attached, discussion)
        let runtime = ClaudeAppRuntime(configuration: .init(executablePath: executable.path, workspaceRoot: workspace.path))
        defer { runtime.resetSession() }
        let handle = try runtime.start(prompt: "仅讨论", montageContextJSON: discussion, resumeSessionID: nil)
        let events = try await collect(handle)
        XCTAssertTrue(events.contains(.textDelta("ok:仅讨论")))
        let record = try XCTUnwrap(startRecords(workspace).first)
        XCTAssertEqual(record["auto_memory_disabled"] as? String, "1")
        let args = try XCTUnwrap(record["args"] as? [String])
        XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--tools")) + 1], "")
        XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--mcp-config")) + 1],
                       try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.appendingPathComponent(".claude/montage-mcp.json").path)))
        XCTAssertTrue(args.contains("--disable-slash-commands"))
        let prompt = args[try XCTUnwrap(args.firstIndex(of: "--append-system-prompt")) + 1]
        XCTAssertFalse(prompt.contains("phase18a_execution"))
        XCTAssertTrue(prompt.contains("montage_list_music_library() 和 montage_search_music()"))
        XCTAssertTrue(prompt.contains("其他工具均禁止"))
        XCTAssertTrue(prompt.contains("默认接受已有素材语义分析"))
        XCTAssertTrue(prompt.contains("字幕和片尾是可选项"))
        XCTAssertTrue(prompt.contains("不能断言实际分析一定使用某个本地模型"))
        XCTAssertTrue(runtime.pendingApprovals.isEmpty)
    }

    func testDiscussionOnlyAllowsExactEmptyMusicDiscovery() {
        let tool = "mcp__montage-engine__montage_list_music_library"
        XCTAssertTrue(ClaudeAppRuntime.discussionToolAllowed(toolName: tool, canonicalJSON: "{}"))
        for name in ["montage_list_music_library", tool + ".evil",
                     "mcp__other__montage_list_music_library", "Bash",
                     "mcp__montage-engine__montage_create_idea_run",
                     "mcp__davinci-resolve-pro__resolve_control",
                     "mcp__montage-engine__montage_list_runs"] {
            XCTAssertFalse(ClaudeAppRuntime.discussionToolAllowed(toolName: name, canonicalJSON: "{}"))
        }
        for json in ["[]", "null", "broken", "{\"library_dir\":\"/tmp\"}", "{\"download\":true}"] {
            XCTAssertFalse(ClaudeAppRuntime.discussionToolAllowed(toolName: tool, canonicalJSON: json))
        }
    }

    func testDiscussionOnlineMusicIsTypedProposalOnly() throws {
        let name = "mcp__montage-engine__montage_search_music"
        let valid: [String: Any] = ["query": "quiet piano", "min_duration": 30, "max_duration": 120]
        func json(_ value: [String: Any]) throws -> String {
            String(decoding: try JSONSerialization.data(withJSONObject: value), as: UTF8.self)
        }
        XCTAssertTrue(ClaudeAppRuntime.discussionToolAllowed(toolName: name, canonicalJSON: try json(valid)))
        XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: name, action: nil, params: valid,
            workspaceRoot: "/workspace").classification, .autoAllow)
        for (key, value) in [("query", "" as Any), ("query", String(repeating: "x", count: 301)),
                             ("min_duration", true), ("min_duration", 0), ("min_duration", 121),
                             ("max_duration", 601), ("url", "https://example.test/a.mp3"), ("output_path", "/tmp/a") ] {
            var invalid = valid; invalid[key] = value
            XCTAssertFalse(ClaudeAppRuntime.discussionToolAllowed(toolName: name, canonicalJSON: try json(invalid)))
            XCTAssertEqual(ClaudeToolRiskPolicy.classify(toolName: name, action: nil, params: invalid,
                workspaceRoot: "/workspace").classification, .deny)
        }
        for duration in [Double.nan, Double.infinity, -Double.infinity] {
            var invalid = valid; invalid["max_duration"] = duration
            XCTAssertFalse(ClaudeToolRiskPolicy.onlineMusicSearchAllowed(invalid))
        }
        XCTAssertFalse(ClaudeAppRuntime.discussionToolAllowed(toolName: name, canonicalJSON: "{}"))
        XCTAssertFalse(ClaudeAppRuntime.discussionToolAllowed(toolName: "mcp__montage-engine__download_openmontage_music", canonicalJSON: "{}"))
    }

    func testProductionRuntimeKeepsScopedMCPWithoutBuiltinTools() async throws {
        let (workspace, executable) = try makeWorkspace()
        defer { try? FileManager.default.removeItem(at: workspace) }
        let runtime = ClaudeAppRuntime(configuration: .init(executablePath: executable.path, workspaceRoot: workspace.path))
        defer { runtime.resetSession() }
        let json = try context(workspace: workspace, idea: "港口到海岸")
        let events = try await collect(runtime.start(prompt: "只准备计划", montageContextJSON: json, resumeSessionID: nil))
        XCTAssertTrue(events.contains(.textDelta("ok:只准备计划")))
        let record = try XCTUnwrap(startRecords(workspace).first)
        XCTAssertEqual(record["auto_memory_disabled"] as? String, "1")
        let args = try XCTUnwrap(record["args"] as? [String])
        XCTAssertEqual(args.filter { $0 == "--tools" }.count, 1)
        XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--tools")) + 1], "")
        XCTAssertEqual(args.filter { $0 == "--disable-slash-commands" }.count, 1)
        XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--mcp-config")) + 1],
                       try XCTUnwrap(ClaudeSessionClient.canonicalPath(workspace.appendingPathComponent(".claude/montage-mcp.json").path)))
        XCTAssertTrue(args.contains("--strict-mcp-config"))
        XCTAssertFalse(args.contains("--dangerously-skip-permissions"))
    }

    func testBothEntryPointsRestrictToolsForProductionDiscussionAndResume() throws {
        for conversationOnly in [false, true] {
            for resume in [nil, "session-123"] as [String?] {
                let mcp = "/workspace/.claude/montage-mcp.json"
                for args in [
                    ClaudeSessionClient.arguments(prompt: "p", systemInstruction: "binding", resumeSessionID: resume, mcpConfigPath: mcp, conversationOnly: conversationOnly),
                    ClaudePersistentSessionClient.arguments(permissionMode: .manual, mcpConfigPath: mcp, settingsPath: "/tmp/private-settings.json", resumeSessionID: resume, systemInstruction: "binding", conversationOnly: conversationOnly),
                ] {
                    XCTAssertEqual(args.filter { $0 == "--tools" }.count, 1)
                    XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--tools")) + 1], "")
                    XCTAssertEqual(args.filter { $0 == "--disable-slash-commands" }.count, 1)
                    XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--mcp-config")) + 1], mcp)
                    XCTAssertTrue(args.contains("--strict-mcp-config"))
                    XCTAssertEqual(args.contains("--resume"), resume != nil)
                    if let resume { XCTAssertEqual(args[try XCTUnwrap(args.firstIndex(of: "--resume")) + 1], resume) }
                }
            }
        }
    }

    func testConversationValidatorRejectsInjectedExecutionAndWrongWorkspace() throws {
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot("/tmp/conversation-workspace")
        let context = try MontageConversationContext(state: state).makeSystemContextJSON()
        var root = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(context.utf8)) as? [String: Any])
        root["phase18a_execution"] = ["handoff": ["run_id": "run-old"]]
        let forged = String(decoding: try JSONSerialization.data(withJSONObject: root), as: UTF8.self)
        XCTAssertThrowsError(try ClaudeSessionClient.validateMontageContextJSON(forged, expectedWorkspaceRoot: state.workspaceRoot)) {
            XCTAssertEqual($0 as? MontageContextJSONValidationError, .invalidConversationContext)
        }
        XCTAssertThrowsError(try ClaudeSessionClient.validateMontageContextJSON(context, expectedWorkspaceRoot: "/tmp/other")) {
            XCTAssertEqual($0 as? MontageContextJSONValidationError, .workspaceRootMismatch)
        }
        for makeArgs in [
            ClaudeSessionClient.arguments(prompt: "hi", systemInstruction: "discussion", resumeSessionID: nil, mcpConfigPath: "/tmp/mcp.json", conversationOnly: true),
            ClaudePersistentSessionClient.arguments(permissionMode: .manual, mcpConfigPath: "/tmp/mcp.json", systemInstruction: "discussion", conversationOnly: true),
        ] {
            XCTAssertEqual(makeArgs[try XCTUnwrap(makeArgs.firstIndex(of: "--tools")) + 1], "")
            XCTAssertEqual(makeArgs[try XCTUnwrap(makeArgs.firstIndex(of: "--mcp-config")) + 1], "/tmp/mcp.json")
        }
    }

    func testRuntimeContextInjectsCanonicalHandoffOnlyAtExactRunBoundary() throws {
        let workspace = URL(fileURLWithPath: "/tmp")
        let runID = "run-context-handoff"
        let base = try context(
            workspace: workspace,
            idea: "idea",
            runProjection: MontageRunProjection(
                runID: runID,
                nextAction: Phase18AExecutionGuard.boundaryNextAction,
                approvalGate: nil
            )
        )
        let handoff = liveHandoff(runID: runID)
        let attached = try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(base, handoff: handoff)
        let attachedData = try XCTUnwrap(attached.data(using: .utf8))
        let attachedObject = try XCTUnwrap(
            JSONSerialization.jsonObject(with: attachedData) as? [String: Any]
        )
        let execution = try XCTUnwrap(attachedObject["phase18a_execution"] as? [String: Any])
        let injectedHandoff = try XCTUnwrap(execution["handoff"] as? [String: Any])
        XCTAssertEqual(injectedHandoff["run_id"] as? String, runID)
        XCTAssertEqual(injectedHandoff["resolve_execution_request_sha256"] as? String, handoff.resolveExecutionRequestSHA256)
        XCTAssertNil(injectedHandoff["confirm_token"], "context 不能生成或持久化 confirm token")

        let other = liveHandoff(runID: "run-other")
        XCTAssertEqual(
            try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(base, handoff: other),
            base,
            "跨 run handoff 不得进入 Agent system context"
        )
    }

    func testRuntimeContextInjectsBootstrapOnlyAtExactBoundaryAndNeverBesideAssembly() throws {
        let workspace = URL(fileURLWithPath: "/tmp")
        let runID = "run-context-bootstrap"
        let base = try context(
            workspace: workspace,
            idea: "idea",
            runProjection: MontageRunProjection(
                runID: runID,
                nextAction: Phase18AExecutionGuard.boundaryNextAction,
                approvalGate: nil
            )
        )
        let bootstrap = bootstrapHandoff(runID: runID)
        let attached = try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(
            base,
            handoff: nil,
            bootstrapDirective: .bootstrap(bootstrap)
        )
        let data = try XCTUnwrap(attached.data(using: .utf8))
        let root = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertNil(root["phase18a_execution"])
        let execution = try XCTUnwrap(root["phase18a_bootstrap_execution"] as? [String: Any])
        let injected = try XCTUnwrap(execution["handoff"] as? [String: Any])
        XCTAssertEqual(injected["run_id"] as? String, runID)
        let steps = try XCTUnwrap(injected["request_steps"] as? [[String: Any]])
        XCTAssertNil(steps[0]["target_timeline_id"], "nil target must be omitted, not encoded as null")

        let wrongRun = bootstrapHandoff(runID: "run-other")
        XCTAssertEqual(
            try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(
                base,
                handoff: nil,
                bootstrapDirective: .bootstrap(wrongRun)
            ),
            base
        )
        XCTAssertEqual(
            try ClaudeAppRuntime.contextByAttachingPhase18AHandoff(
                base,
                handoff: liveHandoff(runID: runID),
                bootstrapDirective: .bootstrap(bootstrap)
            ),
            base,
            "assembly and bootstrap handoffs are mutually exclusive"
        )
    }

    func testRuntimeRedactsDirectBootstrapReadbackBeforeChatEvent() {
        let secretPath = "/private/material/source.mov"
        let event = ClaudeSessionEvent.toolFinished(ClaudeToolActivity(
            id: "toolu-media-snapshot",
            name: Phase18ABootstrapExecutionGuard.serverPrefix + "media_pool",
            detail: #"{"media_pool_id":"pool","clips":[{"file_path":"/private/material/source.mov"}]}"#,
            state: .succeeded,
            directMCPResult: .object([
                "media_pool_id": .string("pool"),
                "clips": .array([.object(["file_path": .string(secretPath)])]),
            ])
        ))

        guard case .toolFinished(let activity) = runtimeForRedaction().handlePhase18AToolEvent(event) else {
            return XCTFail("expected toolFinished")
        }
        XCTAssertNil(activity.directMCPResult)
        XCTAssertFalse(activity.detail.contains(secretPath))
        XCTAssertEqual(
            activity.detail,
            "Resolve readback 已由 App 执行守卫消费；详细结果未保留"
        )
    }

    func testRuntimePublishesBootstrapCompletionAndCallsHandler() async {
        let runtime = runtimeForRedaction()
        let handoff = bootstrapHandoff(runID: "run-completion")
        let execution = Phase18ABootstrapExecutionResult(
            schemaVersion: 1,
            handoff: handoff,
            results: [
                Phase18ABootstrapStepResult(
                    sequence: 1,
                    tool: "resolve_control",
                    action: "launch",
                    result: .object(["success": .bool(true)])
                )
            ]
        )
        let completion = Phase18ABootstrapCompletion.preflight(execution)
        let called = expectation(description: "bootstrap completion callback")
        runtime.onPhase18ABootstrapCompletion { received in
            XCTAssertEqual(received, completion)
            called.fulfill()
        }

        runtime.publishPhase18ABootstrapCompletion(completion)

        await fulfillment(of: [called], timeout: 2)
        XCTAssertEqual(runtime.phase18ABootstrapCompletion, completion)
    }

    private func runtimeForRedaction() -> ClaudeAppRuntime {
        ClaudeAppRuntime(configuration: ClaudeSessionConfiguration(
            executablePath: "/usr/bin/false",
            workspaceRoot: "/tmp",
            mcpConfigPath: "/tmp/unused-mcp.json"
        ))
    }
}
