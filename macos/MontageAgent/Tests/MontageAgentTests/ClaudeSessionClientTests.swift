import XCTest
import Foundation
import Darwin
@testable import MontageAgent

/// ClaudeSessionClient 进程内核回归：全部使用临时 fake executable（shebang
/// 脚本，由 Process.run 直接 exec，不经 shell），禁止真实 Claude/MCP。覆盖：
/// argv/cwd、resume 校验、fail-closed 校验、流式 NDJSON（UTF-8 跨块、末行无
/// 换行）、tool/retry/unknown diagnostic、退出码错误 + 大 stderr 有界、取消
/// 终止子进程无孤儿、退出码 0 补发 completed，以及静态 NDJSON 解析器映射。
/// 另有真实失败回归（result/subtype=success + is_error=true，exit 1 且 stderr
/// 为空必须报真实错误）与 allowlist 环境 resolver：纯函数注入假值、zsh 脚本
/// argv 固定（不含任何 secret 值/用户 prompt）、并发排空超限 fail-closed
/// （> pipe buffer 有界返回 nil、无死锁、无孤儿）；全程不执行真实 ~/.zshrc。
final class ClaudeSessionClientTests: XCTestCase {

    // MARK: - 工具

    private func makeFakeExecutable(script: String) throws -> (url: URL, workspace: URL) {
        let workspace = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-claude-client-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
        // 主代理新增的 workspace MCP 配置（本测试只创建文件，不修改其内容约定）。
        let claudeDir = workspace.appendingPathComponent(".claude")
        try FileManager.default.createDirectory(at: claudeDir, withIntermediateDirectories: true)
        try "{}".write(to: claudeDir.appendingPathComponent("montage-mcp.json"), atomically: true, encoding: .utf8)
        let url = workspace.appendingPathComponent("fake_claude.sh")
        try script.write(to: url, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
        return (url, workspace)
    }

    private func mcpConfigPath(workspace: URL) -> String {
        workspace.appendingPathComponent(".claude/montage-mcp.json").path
    }

    private func makeClient(fake: URL, workspace: URL) -> ClaudeSessionClient {
        var client = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path,
            workspaceRoot: workspace.path
        ))
        // 测试 stub：恒等环境构建器，绝不执行真实 launchctl / ~/.zshrc。
        client.environmentBuilder = { $0 }
        return client
    }

    private func canonical(_ path: String) -> String {
        path.withCString { realpath($0, nil) }.map { String(cString: $0) } ?? path
    }

    /// 用 B1 快照编码器生成真实合法的 montage context JSON（workspace 用
    /// canonical 路径，与客户端 realpath 后校验一致）。
    private func makeValidContextJSON(workspaceRoot: String) throws -> String {
        let state = MontageOrchestrationState(
            workspaceRoot: canonical(workspaceRoot),
            mode: .create,
            profile: .storyMontage,
            targetDurationSeconds: 30,
            idea: "测试剪辑",
            materialSource: .inventory(path: "/tmp/montage-media"),
            referenceVideoPath: "",
            runProjection: nil,
            engineHealth: .unknown
        )
        return try MontageContextSnapshot(state: state).makeSystemContextJSON()
    }

    /// 非 throwing 便捷版（用于已预期先失败或仅需启动成功的调用点）。
    private func validContext(_ workspace: URL) -> String {
        (try? makeValidContextJSON(workspaceRoot: workspace.path)) ?? "{}"
    }

    /// 用 JSONSerialization 构造带 tool_result 的 user 完整消息行，
    /// content 原样嵌入（转义由序列化器保证，与真实 stream 输出一致）。
    private func makeUserLine(toolUseID: String, content: String) throws -> String {
        let payload: [String: Any] = [
            "type": "user",
            "message": [
                "role": "user",
                "content": [
                    ["type": "tool_result", "tool_use_id": toolUseID, "is_error": false, "content": content]
                ],
            ],
        ]
        let data = try JSONSerialization.data(withJSONObject: payload)
        return String(decoding: data, as: UTF8.self)
    }

    /// 同 makeUserLine，但显式携带 is_error（失败结果不投影）。
    private func makeUserLine(toolUseID: String, content: String, isError: Bool) throws -> String {
        let payload: [String: Any] = [
            "type": "user",
            "message": [
                "role": "user",
                "content": [
                    ["type": "tool_result", "tool_use_id": toolUseID, "is_error": isError, "content": content]
                ],
            ],
        ]
        let data = try JSONSerialization.data(withJSONObject: payload)
        return String(decoding: data, as: UTF8.self)
    }

    /// result/tool_use 兼容路径的行（result 字段携带完整 tool_result 原文）。
    private func makeResultToolUseLine(toolUseID: String, content: String, isError: Bool) throws -> String {
        let payload: [String: Any] = [
            "type": "result",
            "subtype": "tool_use",
            "tool_use_id": toolUseID,
            "is_error": isError,
            "result": content,
        ]
        let data = try JSONSerialization.data(withJSONObject: payload)
        return String(decoding: data, as: UTF8.self)
    }

    private func makeToolUseStartLine(toolUseID: String, name: String) -> String {
        "{\"type\":\"stream_event\",\"event\":{\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"\(toolUseID)\",\"name\":\"\(name)\",\"input\":{}}}}"
    }

    // MARK: - reference review 收据 fixture（与 scripts/reference_frame_review_commit.py _receipt 对齐）

    private let referenceReviewSHA1 = String(repeating: "a", count: 64)
    private let referenceReviewSHA2 = String(repeating: "b", count: 64)
    private let referenceReviewSHA3 = String(repeating: "c", count: 64)
    private let referenceReviewSHA4 = String(repeating: "d", count: 64)
    private let referenceReviewMechanicalPath = "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json"
    private let referenceReviewFrameReviewPath = "/w/runs/.reference-analysis/analysis-1/reference_frame_review.json"
    private let referenceReviewSidecarPath = "/w/runs/.reference-analysis/analysis-1/reference_quality_sidecar.json"

    private var referenceReviewStandardFields: [(key: String, value: Any)] {
        [
            ("mechanical_analysis_path", referenceReviewMechanicalPath),
            ("mechanical_analysis_sha256", referenceReviewSHA2),
            ("reference_file_sha256", referenceReviewSHA1),
            ("quality_sidecar_path", referenceReviewSidecarPath),
            ("quality_sidecar_sha256", referenceReviewSHA4),
            ("reference_frame_review_path", referenceReviewFrameReviewPath),
            ("reference_frame_review_sha256", referenceReviewSHA3),
            ("status", "verified"),
            ("understanding_status", "visual_reviewed_strict"),
            ("next_action", "reference_run_ready"),
            ("audio_status", "audio_not_reviewed"),
            ("reviewer", "agent_visual_review"),
            ("shot_count", 2),
            ("frame_count", 5),
        ]
    }

    private func referenceReviewJSON(
        ok: Bool = true,
        resultJSON: String? = nil,
        errorJSON: String = "null",
        prefix: [(key: String, value: Any)] = [],
        fields: [(key: String, value: Any)]? = nil,
        extra: [(key: String, value: Any)] = [],
        removed: Set<String> = []
    ) -> String {
        var merged = fields ?? referenceReviewStandardFields
        for (key, value) in extra { merged.append((key, value)) }
        if !removed.isEmpty { merged.removeAll { removed.contains($0.key) } }
        let body = (prefix + merged)
            .map { "\"\($0.key)\":" + Self.referenceJSONValue($0.value) }
            .joined(separator: ",")
        let result = resultJSON ?? "{" + body + "}"
        return "{\"ok\":\(ok),\"result\":" + result + ",\"error\":" + errorJSON + "}"
    }

    private static func referenceJSONValue(_ value: Any) -> String {
        if let string = value as? String {
            let escaped = string
                .replacingOccurrences(of: "\\", with: "\\\\")
                .replacingOccurrences(of: "\"", with: "\\\"")
                .replacingOccurrences(of: "\0", with: "\\u0000")
            return "\"" + escaped + "\""
        }
        if value is NSNull { return "null" }
        return "\(value)"
    }

    private func expectedReferenceReviewProjection(
        mechanicalPath: String = "/w/runs/.reference-analysis/analysis-1/reference_mechanical_analysis.json"
    ) -> ReferenceReviewProjection {
        ReferenceReviewProjection(
            mechanicalAnalysisPath: mechanicalPath,
            mechanicalAnalysisSHA256: referenceReviewSHA2,
            referenceFrameReviewPath: referenceReviewFrameReviewPath,
            referenceFrameReviewSHA256: referenceReviewSHA3,
            qualitySidecarPath: referenceReviewSidecarPath,
            qualitySidecarSHA256: referenceReviewSHA4,
            referenceFileSHA256: referenceReviewSHA1,
            status: "verified",
            understandingStatus: "visual_reviewed_strict",
            nextAction: "reference_run_ready",
            audioStatus: "audio_not_reviewed",
            reviewer: "agent_visual_review",
            shotCount: 2,
            frameCount: 5
        )
    }

    private func referenceAnalysisJSON(
        sourcePath: String = "/w/reference.mov",
        nextAction: String = "agent_frame_review_required"
    ) throws -> String {
        let result: [String: Any] = [
            "analysis_id": "analysis-chat-1",
            "analysis_container_path": "/w/runs/.reference-analysis/analysis-chat-1",
            "mechanical_analysis_path": "/w/runs/.reference-analysis/analysis-chat-1/reference_mechanical_analysis.json",
            "analyzer_receipt_path": "/w/runs/.reference-analysis/analysis-chat-1/reference_video_analyzer_receipt.json",
            "reference_source_path": sourcePath,
            "reference_file_sha256": referenceReviewSHA1,
            "mechanical_analysis_sha256": referenceReviewSHA2,
            "shots": [[
                "id": "shot-1",
                "in_seconds": 0.0,
                "out_seconds": 2.0,
                "frames": [[
                    "index": 0,
                    "time_seconds": 1.0,
                    "absolute_path": "/w/runs/.reference-analysis/analysis-chat-1/frames/frame-0.png",
                    "sha256": referenceReviewSHA3,
                ]],
            ]],
            "audio_status": "audio_not_reviewed",
            "understanding_status": "mechanical_only",
            "next_action": nextAction,
        ]
        let envelope: [String: Any] = ["ok": true, "result": result, "error": NSNull()]
        return String(decoding: try JSONSerialization.data(withJSONObject: envelope), as: UTF8.self)
    }

    private func collect(_ stream: AsyncThrowingStream<ClaudeSessionEvent, Error>) async throws -> [ClaudeSessionEvent] {
        var events: [ClaudeSessionEvent] = []
        for try await event in stream { events.append(event) }
        return events
    }

    private func waitForFile(_ url: URL, timeout: TimeInterval) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: url.path) { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return FileManager.default.fileExists(atPath: url.path)
    }

    private func waitForChildExit(pid: pid_t, timeout: TimeInterval) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if kill(pid, 0) != 0 { return true }
            try? await Task.sleep(for: .milliseconds(50))
        }
        return kill(pid, 0) != 0
    }

    /// 输出 argv/cwd 后立即成功退出的 fake。
    private static let probeAndSuccessScript = """
    #!/bin/sh
    printf '%s' "$CLAUDE_CODE_DISABLE_AUTO_MEMORY" > "$PWD/auto-memory.txt"
    {
      printf 'cwd=%s' "$PWD"
      i=0
      for a in "$@"; do
        printf '\\0arg%s=%s' "$i" "$a"
        i=$((i + 1))
      done
      printf '\\0'
    } > "$PWD/probe.txt"
    printf '%s\\n' '{"type":"system","subtype":"init","session_id":"sess-abc-123"}'
    printf '%s' '{"type":"result","subtype":"success"}'
    """

    /// 读取 NUL 分隔的 argv 探针（argv 值可含换行，按行切分会错位）。
    private func readProbeArgs(_ workspace: URL) throws -> [String] {
        let data = try Data(contentsOf: workspace.appendingPathComponent("probe.txt"))
        let parts = data.split(separator: 0x00).compactMap { String(data: $0, encoding: .utf8) }
        XCTAssertGreaterThanOrEqual(parts.count, 2, "probe 至少包含 cwd 与一个 arg：\(parts)")
        return parts
    }

    // MARK: - argv / cwd / system prompt

    func testStartUsesExactArgvAndWorkspaceCwdAndAppendsSystemInstruction() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeAndSuccessScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        let handle = try client.start(prompt: "你好", montageContextJSON: validContext(workspace), resumeSessionID: nil)
        let events = try await collect(handle.events)
        XCTAssertEqual(events, [.sessionStarted(sessionID: "sess-abc-123"), .completed])

        let parts = try readProbeArgs(workspace)
        XCTAssertEqual(try String(contentsOf: workspace.appendingPathComponent("auto-memory.txt"), encoding: .utf8), "1")
        let cwdValue = String(parts[0].dropFirst("cwd=".count))
        let realWorkspace = workspace.path.withCString { realpath($0, nil) }
            .map { String(cString: $0) } ?? workspace.path
        let realMCP = mcpConfigPath(workspace: workspace).withCString { realpath($0, nil) }
            .map { String(cString: $0) } ?? mcpConfigPath(workspace: workspace)
        XCTAssertTrue(cwdValue == workspace.path || cwdValue == realWorkspace,
                      "cwd 必须等于工作区（或其真实路径）：\(cwdValue)，realpath=\(realWorkspace)")
        XCTAssertEqual(Array(parts[1...16]), [
            "arg0=-p",
            "arg1=--output-format",
            "arg2=stream-json",
            "arg3=--verbose",
            "arg4=--include-partial-messages",
            "arg5=--permission-mode",
            "arg6=dontAsk",
            "arg7=--setting-sources",
            "arg8=project,local",
            "arg9=--mcp-config",
            "arg10=\(realMCP)",
            "arg11=--strict-mcp-config",
            "arg12=--tools",
            "arg13=",
            "arg14=--disable-slash-commands",
            "arg15=--append-system-prompt",
        ])
        XCTAssertTrue(parts[17].hasPrefix("arg16="), "系统指令必须是独立 argv（第 17 个参数）")
        let instruction = String(parts[17].dropFirst("arg16=".count))
        XCTAssertTrue(instruction.contains(".agents/skills/resolve-agent-editor/SKILL.md"))
        XCTAssertTrue(instruction.contains("resolve-safety"))
        XCTAssertTrue(instruction.lowercased().contains("never bypass"))
        XCTAssertTrue(instruction.contains(realWorkspace), "系统指令必须引用 canonical 工作区路径：\(realWorkspace)")
        let contextJSON = try makeValidContextJSON(workspaceRoot: workspace.path)
        XCTAssertTrue(instruction.contains(ClaudeSessionClient.montageContextDelimiterStart), "系统指令必须以明确 delimiter 嵌入 context")
        XCTAssertTrue(instruction.contains(ClaudeSessionClient.montageContextDelimiterEnd), "系统指令必须以明确 delimiter 嵌入 context")
        XCTAssertTrue(instruction.contains(contextJSON), "系统指令必须包含当轮完整 context JSON")

        XCTAssertEqual(parts.count, 19, "无 resume 时共 18 个参数 + cwd")
        XCTAssertTrue(parts[18].hasPrefix("arg17="), "用户 prompt 必须是最后一个参数")
        let prompt = String(parts[18].dropFirst("arg17=".count))
        XCTAssertTrue(prompt.hasPrefix("你好"))
        XCTAssertFalse(prompt.contains("System instruction"), "系统指令不得拼进用户 prompt")
        XCTAssertFalse(prompt.contains("montage_orchestration_context"), "context JSON 不得拼进用户 prompt")
        XCTAssertFalse(prompt.contains(contextJSON), "用户 prompt 不得包含上下文内容")
    }

    // MARK: - resume

    func testResumeSessionIDAppendedAndInvalidIDsFailClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeAndSuccessScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        let handle = try client.start(prompt: "继续", montageContextJSON: validContext(workspace), resumeSessionID: "sess-abc-123")
        _ = try await collect(handle.events)
        let parts = try readProbeArgs(workspace)
        XCTAssertEqual(try String(contentsOf: workspace.appendingPathComponent("auto-memory.txt"), encoding: .utf8), "1")
        let realMCP = mcpConfigPath(workspace: workspace).withCString { realpath($0, nil) }
            .map { String(cString: $0) } ?? mcpConfigPath(workspace: workspace)
        XCTAssertEqual(parts[10], "arg9=--mcp-config")
        XCTAssertEqual(parts[11], "arg10=\(realMCP)")
        XCTAssertEqual(parts[12], "arg11=--strict-mcp-config")
        XCTAssertEqual(parts[13], "arg12=--tools")
        XCTAssertEqual(parts[14], "arg13=")
        XCTAssertEqual(parts[15], "arg14=--disable-slash-commands")
        XCTAssertEqual(parts[16], "arg15=--resume")
        XCTAssertEqual(parts[17], "arg16=sess-abc-123")
        XCTAssertEqual(parts[18], "arg17=--append-system-prompt")
        XCTAssertTrue(parts[19].hasPrefix("arg18="), "系统指令必须跟在 --resume 之后")
        XCTAssertTrue(parts[20].hasPrefix("arg19="), "用户 prompt 必须跟在 --append-system-prompt 之后")
        XCTAssertEqual(parts.count, 21, "resume 时共 20 个参数 + cwd")
        let prompt = String(parts[20].dropFirst("arg19=".count))
        XCTAssertEqual(prompt, "继续", "用户 prompt 必须是原始文本，不得拼接系统指令")

        for badID in ["bad id", "sess;rm -rf /", "", "a/b", "sess\ninject"] {
            XCTAssertThrowsError(try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: badID), "非法 resume ID 必须 fail-closed：\(badID)") { error in
                XCTAssertEqual(error as? ClaudeSessionError, .invalidSessionID)
            }
        }
    }

    // MARK: - fail-closed 校验

    func testFailClosedValidationEmptyPromptRelativeWorkspaceNonexecutableMaliciousPrompt() throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeAndSuccessScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        XCTAssertThrowsError(try client.start(prompt: "   \n\t", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            XCTAssertEqual(error as? ClaudeSessionError, .emptyPrompt)
        }
        XCTAssertThrowsError(try client.start(prompt: "正常\u{0};rm -rf /", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            XCTAssertEqual(error as? ClaudeSessionError, .invalidPrompt)
        }

        let relative = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: "relative/dir"
        ))
        XCTAssertThrowsError(try relative.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            XCTAssertEqual(error as? ClaudeSessionError, .invalidWorkspaceRoot("relative/dir"))
        }

        let missingWorkspace = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path + "/does-not-exist"
        ))
        XCTAssertThrowsError(try missingWorkspace.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidWorkspaceRoot? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidWorkspaceRoot，得到 \(error)")
            }
        }

        let missingCLI = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: workspace.appendingPathComponent("missing_claude").path,
            workspaceRoot: workspace.path
        ))
        XCTAssertThrowsError(try missingCLI.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidExecutable? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidExecutable，得到 \(error)")
            }
        }

        let nonExecutable = workspace.appendingPathComponent("not_executable.sh")
        try "#!/bin/sh\nexit 0\n".write(to: nonExecutable, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: nonExecutable.path)
        let notExecCLI = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: nonExecutable.path, workspaceRoot: workspace.path
        ))
        XCTAssertThrowsError(try notExecCLI.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidExecutable? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidExecutable，得到 \(error)")
            }
        }
    }

    // MARK: - montage context JSON 边界校验

    func testValidateMontageContextJSONBoundaries() throws {
        let workspace = "/tmp/montage-ws"
        let valid = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp/montage-ws","mode":"create"}"#
        XCTAssertEqual(try ClaudeSessionClient.validateMontageContextJSON(valid, expectedWorkspaceRoot: workspace), valid)
        // 前后空白裁剪后仍合法
        XCTAssertEqual(try ClaudeSessionClient.validateMontageContextJSON(" \n" + valid + "\n", expectedWorkspaceRoot: workspace), valid)

        assertContextError("   \n\t", expected: .empty, workspace: workspace)
        assertContextError("{\"kind\":\"montage_orchestration_context\",\"workspace_root\":\"\u{0}/tmp\"}", expected: .containsNUL, workspace: workspace)
        assertContextError(
            String(repeating: "x", count: ClaudeSessionClient.maxContextJSONBytes + 1),
            expected: .exceedsByteLimit(ClaudeSessionClient.maxContextJSONBytes),
            workspace: workspace
        )
        assertContextError("garbage", expected: .notJSONObject, workspace: workspace)
        assertContextError("[1,2,3]", expected: .notJSONObject, workspace: workspace)
        assertContextError(#"{"kind":"wrong_kind","schema_version":1,"workspace_root":"/tmp/montage-ws"}"#, expected: .invalidKind, workspace: workspace)
        assertContextError(#"{"kind":"montage_orchestration_context","schema_version":2,"workspace_root":"/tmp/montage-ws"}"#, expected: .invalidSchemaVersion, workspace: workspace)
        assertContextError(#"{"kind":"montage_orchestration_context","schema_version":1}"#, expected: .missingWorkspaceRoot, workspace: workspace)
        assertContextError(#"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/other/ws"}"#, expected: .workspaceRootMismatch, workspace: workspace)
    }

    private func assertContextError(
        _ json: String,
        expected: MontageContextJSONValidationError,
        workspace: String,
        file: StaticString = #filePath,
        line: UInt = #line
    ) {
        XCTAssertThrowsError(try ClaudeSessionClient.validateMontageContextJSON(json, expectedWorkspaceRoot: workspace), file: file, line: line) { error in
            XCTAssertEqual(error as? MontageContextJSONValidationError, expected, file: file, line: line)
        }
    }

    /// context.workspace_root 与客户端实际 canonical workspace 不一致时，
    /// 启动前 fail closed，且绝不拉起子进程（probe 文件不得出现）。
    func testStartRejectsContextWorkspaceMismatchWithoutChildLaunch() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeAndSuccessScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let otherContext = try makeValidContextJSON(workspaceRoot: workspace.path)
            .replacingOccurrences(of: canonical(workspace.path), with: "/other/montage-ws")

        XCTAssertThrowsError(try client.start(
            prompt: "x",
            montageContextJSON: otherContext,
            resumeSessionID: nil
        )) { error in
            XCTAssertEqual(error as? MontageContextJSONValidationError, .workspaceRootMismatch)
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: workspace.appendingPathComponent("probe.txt").path),
                       "workspace 不匹配必须在启动子进程前拒绝")
    }

    // MARK: - montage-engine tool_result 投影提取（截断前）

    func testMontageEngineToolResultExtractsProjectionBeforeTruncation() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }

        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_m1","name":"mcp__montage-engine__run","input":{}}}}"#)
        // 合法信封放在最前，后接 >300 字符的 padding（含“机密”）验证截断前提取
        let raw = "{\"ok\":true,\"result\":{\"run_id\":\"run-abc123def\",\"next_action\":\"await_approval:export_confirm\"},\"padding\":\"" + String(repeating: "x", count: 300) + "SUPER_SECRET_TOKEN_789\"}"
        let line = try makeUserLine(toolUseID: "toolu_m1", content: raw)
        let parsed = parse(line)
        guard case .event(.toolFinished(let activity)) = parsed else {
            return XCTFail("期望 toolFinished，得到 \(parsed)")
        }
        XCTAssertEqual(activity.name, "mcp__montage-engine__run")
        XCTAssertEqual(activity.state, .succeeded)
        XCTAssertEqual(activity.runProjection, MontageRunProjection(
            runID: "run-abc123def",
            nextAction: "await_approval:export_confirm",
            approvalGate: "export_confirm"
        ), "必须在 UI detail 截断前从完整 content 提取合法 run 投影")
        XCTAssertTrue(activity.detail.hasSuffix("…"), "detail 必须被截断")
        XCTAssertLessThanOrEqual(activity.detail.count, 301)
        XCTAssertFalse(activity.detail.contains("SUPER_SECRET_TOKEN_789"), "截断后的 UI detail 不得保留超出 300 字符的 raw 内容")
        XCTAssertEqual(activity.detail.count, 301, "detail 必须是 300 字符 + 省略号")
    }

    /// Invalid projections remain nil; an engine failure envelope is not success.
    func testMontageEngineToolResultInvalidShapesHaveNoProjection() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        let cases: [(String, String)] = [
            ("ok=false", #"{"ok":false,"result":{"run_id":"run-x","next_action":"await_approval:g"}}"#),
            ("缺 result", #"{"ok":true}"#),
            ("缺 run_id", #"{"ok":true,"result":{"next_action":"await_approval:g"}}"#),
            ("缺 next_action", #"{"ok":true,"result":{"run_id":"run-x"}}"#),
            ("非法 run_id", #"{"ok":true,"result":{"run_id":"run-..","next_action":"await_approval:g"}}"#),
            ("空 next_action", #"{"ok":true,"result":{"run_id":"run-x","next_action":""}}"#),
            ("await 无 gate", #"{"ok":true,"result":{"run_id":"run-x","next_action":"await_approval:"}}"#),
            ("gate 与 next_action 不一致", #"{"ok":true,"result":{"run_id":"run-x","next_action":"await_approval:gate_a","approval_gate":"gate_b"}}"#),
            ("非 JSON", "boom"),
        ]
        for (label, content) in cases {
            _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_bad","name":"mcp__montage-engine__run","input":{}}}}"#)
            let line = try makeUserLine(toolUseID: "toolu_bad", content: content)
            guard case .event(.toolFinished(let activity)) = parse(line) else {
                return XCTFail("\(label)：期望 toolFinished")
            }
            XCTAssertEqual(activity.state, label == "ok=false" ? .failed : .succeeded, label)
            XCTAssertNil(activity.runProjection, "\(label)：无法完整验证必须无投影")
        }
    }

    func testReferenceAnalysisProjectionIsExtractedOnlyForExactAnalyzeTool() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        let content = try referenceAnalysisJSON()

        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu_analysis",
            name: "mcp__montage-engine__montage_analyze_reference_video"
        ))
        guard case .event(.toolFinished(let activity)) = parse(
            try makeUserLine(toolUseID: "toolu_analysis", content: content)
        ) else { return XCTFail("期望 analyze toolFinished") }
        XCTAssertTrue(activity.referenceAnalysisProjection?.passesProjectionValidation == true)
        XCTAssertEqual(activity.referenceAnalysisProjection?.referenceSourcePath, "/w/reference.mov")
        XCTAssertNil(activity.runProjection)

        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu_other",
            name: "mcp__montage-engine__montage_prepare_reference_vision_job"
        ))
        guard case .event(.toolFinished(let other)) = parse(
            try makeUserLine(toolUseID: "toolu_other", content: content)
        ) else { return XCTFail("期望 prepare toolFinished") }
        XCTAssertNil(other.referenceAnalysisProjection, "相同 JSON 不得由非 analyze 工具投影")
    }

    func testReferenceAnalysisProjectionRejectsInvalidSourceAndTrustLabels() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        let cases = [
            try referenceAnalysisJSON(sourcePath: "relative/reference.mov"),
            try referenceAnalysisJSON(nextAction: "reference_run_ready"),
        ]
        for (index, content) in cases.enumerated() {
            let id = "toolu_bad_analysis_\(index)"
            _ = parse(makeToolUseStartLine(
                toolUseID: id,
                name: "mcp__montage-engine__montage_analyze_reference_video"
            ))
            guard case .event(.toolFinished(let activity)) = parse(
                try makeUserLine(toolUseID: id, content: content)
            ) else { return XCTFail("期望 analyze toolFinished") }
            XCTAssertNil(activity.referenceAnalysisProjection)
        }
    }

    // MARK: - reference frame review 收据投影提取（截断前 / untrusted）

    /// 合法长收据：~400 字符的绝对路径置于对象最前，关键信任字段全部位于
    /// 300 字符之后，仍必须在 UI detail 截断前完整解析出投影。
    func testReferenceReviewProjectionExtractedBeforeTruncation() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu_rev",
            name: "mcp__montage-engine__montage_commit_reference_frame_review"
        ))

        let longPath = "/w/runs/" + String(repeating: "d", count: 380) + "/reference_mechanical_analysis.json"
        let content = referenceReviewJSON(prefix: [("mechanical_analysis_path", longPath)])
        let line = try makeUserLine(toolUseID: "toolu_rev", content: content)
        guard case .event(.toolFinished(let activity)) = parse(line) else {
            return XCTFail("期望 toolFinished，得到 \(parse(line))")
        }
        XCTAssertEqual(activity.state, .succeeded)
        XCTAssertEqual(activity.referenceReviewProjection, expectedReferenceReviewProjection(mechanicalPath: longPath),
                       "必须在 UI detail 截断前从完整 content 提取合法 reference review 投影")
        XCTAssertNil(activity.runProjection, "artifact 收据投影绝不充当 run 投影")
        XCTAssertTrue(activity.detail.hasSuffix("…"), "detail 必须被截断")
        XCTAssertEqual(activity.detail.count, 301, "detail 必须是 300 字符 + 省略号")
    }

    /// 收据后附加长 padding（含“机密”）：完整 raw 不保留——detail 仅 300 字符
    /// 预览，投影只含 13 个契约字段（通过 Equatable 精确比对验证）。
    func testReferenceReviewProjectionRawNotRetained() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        _ = parse(makeToolUseStartLine(toolUseID: "toolu_raw", name: "mcp__montage-engine__montage_commit_reference_frame_review"))

        let secret = "SUPER_SECRET_REFERENCE_OBSERVATION_7f3a"
        let padding = String(repeating: "p", count: 400)
        let content = referenceReviewJSON(extra: [
            ("schema_version", 1),
            ("commit_version", "local-test"),
            ("padding", padding),
            ("padding_secret", secret),
        ])
        let line = try makeUserLine(toolUseID: "toolu_raw", content: content)
        guard case .event(.toolFinished(let activity)) = parse(line) else {
            return XCTFail("期望 toolFinished，得到 \(parse(line))")
        }
        XCTAssertEqual(activity.referenceReviewProjection, expectedReferenceReviewProjection(),
                       "未知键（schema_version/commit_version/padding）与 idempotent 一样不得进入投影")
        XCTAssertFalse(activity.detail.contains(secret), "截断后的 UI detail 不得保留超出 300 字符的 raw 内容")
        XCTAssertFalse(activity.detail.contains(padding))
        XCTAssertEqual(activity.detail.count, 301, "detail 必须是 300 字符 + 省略号")
    }

    /// 任何错误/类型混淆/越界/额外信任冲突一律不投影（fail closed）。
    func testReferenceReviewProjectionInvalidShapesHaveNoProjection() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        let uppercaseSHA = referenceReviewSHA1.uppercased()
        let shortSHA = String(repeating: "a", count: 32)
        let badHexSHA = String(repeating: "g", count: 64)
        let cases: [(String, String)] = [
            ("ok=false", #"{"ok":false,"result":null,"error":{"code":"bridge_error","message":"boom"}}"#),
            ("result 非对象（数组）", referenceReviewJSON(resultJSON: "[1,2,3]")),
            ("result 缺失", #"{"ok":true,"error":null}"#),
            ("ok=true 但 error 非空", referenceReviewJSON(errorJSON: #"{"code":"bridge_error","message":"boom"}"#)),
            ("缺 mechanical_analysis_path", referenceReviewJSON(removed: ["mechanical_analysis_path"])),
            ("缺 status", referenceReviewJSON(removed: ["status"])),
            ("缺 shot_count", referenceReviewJSON(removed: ["shot_count"])),
            ("缺 frame_count", referenceReviewJSON(removed: ["frame_count"])),
            ("缺 reference_file_sha256", referenceReviewJSON(removed: ["reference_file_sha256"])),
            ("status 为数字", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "status" ? ("status", 7) : $0 })),
            ("path 为数字", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "mechanical_analysis_path" ? ("mechanical_analysis_path", 42) : $0 })),
            ("path 为 bool", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "quality_sidecar_path" ? ("quality_sidecar_path", true) : $0 })),
            ("shot_count 为字符串", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "shot_count" ? ("shot_count", "5") : $0 })),
            ("frame_count 为小数", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "frame_count" ? ("frame_count", 5.5) : $0 })),
            ("shot_count 为 bool", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "shot_count" ? ("shot_count", true) : $0 })),
            ("uppercase SHA", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "mechanical_analysis_sha256" ? ("mechanical_analysis_sha256", uppercaseSHA) : $0 })),
            ("短 SHA", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "reference_file_sha256" ? ("reference_file_sha256", shortSHA) : $0 })),
            ("SHA 含非 hex", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "quality_sidecar_sha256" ? ("quality_sidecar_sha256", badHexSHA) : $0 })),
            ("relative path", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "mechanical_analysis_path" ? ("mechanical_analysis_path", "relative/mechanical.json") : $0 })),
            ("NUL path", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "reference_frame_review_path" ? ("reference_frame_review_path", "/w/review\u{0}.json") : $0 })),
            ("negative shot_count", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "shot_count" ? ("shot_count", -1) : $0 })),
            ("zero shot_count", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "shot_count" ? ("shot_count", 0) : $0 })),
            ("negative frame_count", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "frame_count" ? ("frame_count", -5) : $0 })),
            ("frame_count < shot_count", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "frame_count" ? ("frame_count", 1) : $0 })),
            ("huge shot_count", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "shot_count" ? ("shot_count", 10_001) : $0 })),
            ("huge frame_count", referenceReviewJSON(fields: referenceReviewStandardFields.map { $0.key == "frame_count" ? ("frame_count", 100_001) : $0 })),
            ("run_id 信任冲突", referenceReviewJSON(extra: [("run_id", "run-forged")])),
            ("approval_gate 信任冲突", referenceReviewJSON(extra: [("approval_gate", "gate_x")])),
            ("analysis_id 信任冲突", referenceReviewJSON(extra: [("analysis_id", "analysis-forged")])),
            ("非 JSON", "boom"),
            ("raw 含字面 NUL", "{\"ok\":true,\"result\":{\"a\u{0}b\":1},\"error\":null}"),
            ("超大 raw", String(repeating: "x", count: 1024 * 1024 + 1)),
        ]
        for (label, content) in cases {
            _ = parse(makeToolUseStartLine(toolUseID: "toolu_bad", name: "mcp__montage-engine__montage_commit_reference_frame_review"))
            let line = try makeUserLine(toolUseID: "toolu_bad", content: content)
            guard case .event(.toolFinished(let activity)) = parse(line) else {
                return XCTFail("\(label)：期望 toolFinished，得到 \(parse(line))")
            }
            XCTAssertEqual(activity.state, label == "ok=false" ? .failed : .succeeded, label)
            XCTAssertNil(activity.referenceReviewProjection, "\(label)：任何错误/信任冲突必须无投影")
        }
    }

    /// is_error=true 的失败结果绝不投影（user 完整消息与 result/tool_use 两条路径）。
    func testReferenceReviewProjectionNotProjectedOnIsError() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        let content = referenceReviewJSON()

        _ = parse(makeToolUseStartLine(toolUseID: "toolu_err", name: "mcp__montage-engine__montage_commit_reference_frame_review"))
        let userLine = try makeUserLine(toolUseID: "toolu_err", content: content, isError: true)
        guard case .event(.toolFinished(let userActivity)) = parse(userLine) else {
            return XCTFail("期望 toolFinished，得到 \(parse(userLine))")
        }
        XCTAssertEqual(userActivity.state, .failed)
        XCTAssertNil(userActivity.referenceReviewProjection, "user 路径 is_error=true 不得投影")

        _ = parse(makeToolUseStartLine(toolUseID: "toolu_err2", name: "mcp__montage-engine__montage_commit_reference_frame_review"))
        let resultLine = try makeResultToolUseLine(toolUseID: "toolu_err2", content: content, isError: true)
        guard case .event(.toolFinished(let resultActivity)) = parse(resultLine) else {
            return XCTFail("期望 toolFinished，得到 \(parse(resultLine))")
        }
        XCTAssertEqual(resultActivity.state, .failed)
        XCTAssertNil(resultActivity.referenceReviewProjection, "result/tool_use 路径 is_error=true 不得投影")
    }

    /// result/tool_use 兼容路径同样从完整 result 原文（截断前）提取投影。
    func testReferenceReviewProjectionViaResultToolUsePath() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        _ = parse(makeToolUseStartLine(toolUseID: "toolu_res", name: "mcp__montage-engine__montage_commit_reference_frame_review"))

        let line = try makeResultToolUseLine(toolUseID: "toolu_res", content: referenceReviewJSON(), isError: false)
        guard case .event(.toolFinished(let activity)) = parse(line) else {
            return XCTFail("期望 toolFinished，得到 \(parse(line))")
        }
        XCTAssertEqual(activity.name, "mcp__montage-engine__montage_commit_reference_frame_review")
        XCTAssertEqual(activity.state, .succeeded)
        XCTAssertEqual(activity.referenceReviewProjection, expectedReferenceReviewProjection())
        XCTAssertNil(activity.runProjection)
    }

    /// runProjection 与 referenceReviewProjection 相互独立：run 信封只投影 run、
    /// 收据信封只投影收据、垃圾两者皆 nil、携带 run_id 的收据按信任冲突拒绝。
    func testReferenceReviewProjectionIndependentOfRunProjection() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }

        _ = parse(makeToolUseStartLine(toolUseID: "toolu_mix", name: "mcp__montage-engine__montage_commit_reference_frame_review"))
        let runContent = #"{"ok":true,"result":{"run_id":"run-abc123def","next_action":"await_approval:export_confirm"}}"#
        guard case .event(.toolFinished(let runActivity)) = parse(try makeUserLine(toolUseID: "toolu_mix", content: runContent)) else {
            return XCTFail("期望 toolFinished")
        }
        XCTAssertNotNil(runActivity.runProjection, "run 信封仍投影 run（不回归）")
        XCTAssertNil(runActivity.referenceReviewProjection, "run 信封不投影收据")

        guard case .event(.toolFinished(let receiptActivity)) = parse(try makeUserLine(toolUseID: "toolu_mix", content: referenceReviewJSON())) else {
            return XCTFail("期望 toolFinished")
        }
        XCTAssertNil(receiptActivity.runProjection, "收据信封不投影 run")
        XCTAssertNotNil(receiptActivity.referenceReviewProjection)

        guard case .event(.toolFinished(let garbageActivity)) = parse(try makeUserLine(toolUseID: "toolu_mix", content: "garbage")) else {
            return XCTFail("期望 toolFinished")
        }
        XCTAssertNil(garbageActivity.runProjection)
        XCTAssertNil(garbageActivity.referenceReviewProjection)

        guard case .event(.toolFinished(let conflictActivity)) = parse(try makeUserLine(toolUseID: "toolu_mix", content: referenceReviewJSON(extra: [("run_id", "run-forged")]))) else {
            return XCTFail("期望 toolFinished")
        }
        XCTAssertNil(conflictActivity.referenceReviewProjection, "携带 run_id 的收据是额外信任冲突，必须拒绝")
    }

    /// idempotent 不是信任状态：无论 true/false 都不影响投影接受。
    func testReferenceReviewProjectionIgnoresIdempotent() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        _ = parse(makeToolUseStartLine(toolUseID: "toolu_idem", name: "mcp__montage-engine__montage_commit_reference_frame_review"))

        for value in [true, false] {
            let line = try makeUserLine(toolUseID: "toolu_idem", content: referenceReviewJSON(extra: [("idempotent", value)]))
            guard case .event(.toolFinished(let activity)) = parse(line) else {
                return XCTFail("期望 toolFinished，得到 \(parse(line))")
            }
            XCTAssertEqual(activity.referenceReviewProjection, expectedReferenceReviewProjection(),
                           "idempotent=\(value) 不得影响投影（它不是信任状态）")
        }
    }

    /// 投影校验纯规则：SHA/路径边界直接断言。
    func testReferenceReviewProjectionValidationRules() {
        XCTAssertTrue(ReferenceReviewProjection.isValidSHA256(referenceReviewSHA1))
        XCTAssertFalse(ReferenceReviewProjection.isValidSHA256(referenceReviewSHA1.uppercased()), "uppercase SHA 拒绝")
        XCTAssertFalse(ReferenceReviewProjection.isValidSHA256(String(referenceReviewSHA1.dropLast())), "短 SHA 拒绝")
        XCTAssertTrue(ReferenceReviewProjection.isValidPath("/a/b.json"))
        XCTAssertFalse(ReferenceReviewProjection.isValidPath("relative.json"), "relative path 拒绝")
        XCTAssertFalse(ReferenceReviewProjection.isValidPath("/a/\u{0}b.json"), "NUL path 拒绝")
        XCTAssertFalse(ReferenceReviewProjection.isValidPath("/" + String(repeating: "x", count: ReferenceReviewProjection.maxPathLength + 1)), "超长 path 拒绝")
        XCTAssertTrue(expectedReferenceReviewProjection().passesValidation)
    }

    // MARK: - MCP 配置 fail-closed

    func testMCPConfigFailClosedMissingEscapingRelativeOrDirectory() throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeAndSuccessScript)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let missing = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: workspace.appendingPathComponent(".claude/missing.json").path
        ))
        XCTAssertThrowsError(try missing.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（缺失），得到 \(error)")
            }
        }

        let escaping = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: "/etc/passwd"
        ))
        XCTAssertThrowsError(try escaping.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（逃逸），得到 \(error)")
            }
        }

        let escapingMissing = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: "/tmp/outside-montage-mcp.json"
        ))
        XCTAssertThrowsError(try escapingMissing.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（逃逸且缺失），得到 \(error)")
            }
        }

        let relative = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: ".claude/montage-mcp.json"
        ))
        XCTAssertThrowsError(try relative.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（相对路径），得到 \(error)")
            }
        }

        let directory = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: workspace.appendingPathComponent(".claude").path
        ))
        XCTAssertThrowsError(try directory.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（目录），得到 \(error)")
            }
        }

        let workspaceItself = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: workspace.path
        ))
        XCTAssertThrowsError(try workspaceItself.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（workspace 自身），得到 \(error)")
            }
        }

        // workspace 内存在的普通文件 → 通过
        XCTAssertNoThrow(try makeClient(fake: fake, workspace: workspace).start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil))
    }

    func testMCPConfigRejectsEscapingSymlinkAndNonRegularFiles() throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeAndSuccessScript)
        defer { try? FileManager.default.removeItem(at: workspace) }

        // symlink 解析到 workspace 外 → 拒绝（realpath 后逃逸）
        let escapingLink = workspace.appendingPathComponent(".claude/escape.json")
        try FileManager.default.createSymbolicLink(at: escapingLink, withDestinationURL: URL(fileURLWithPath: "/etc/passwd"))
        let escaping = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: escapingLink.path
        ))
        XCTAssertThrowsError(try escaping.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（symlink 逃逸），得到 \(error)")
            }
        }

        // symlink 解析到 workspace 内常规文件 → 通过（canonical 后仍在 workspace 内）
        let realConfig = workspace.appendingPathComponent(".claude/real.json")
        try "{}".write(to: realConfig, atomically: true, encoding: .utf8)
        let insideLink = workspace.appendingPathComponent(".claude/inside.json")
        try FileManager.default.createSymbolicLink(at: insideLink, withDestinationURL: realConfig)
        var inside = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: insideLink.path
        ))
        inside.environmentBuilder = { $0 }
        XCTAssertNoThrow(try inside.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil))

        // 非常规文件（FIFO）→ 拒绝
        let fifoPath = workspace.appendingPathComponent(".claude/fifo.json").path
        XCTAssertEqual(mkfifo(fifoPath, 0o644), 0)
        let fifo = ClaudeSessionClient(configuration: ClaudeSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path,
            mcpConfigPath: fifoPath
        ))
        XCTAssertThrowsError(try fifo.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)) { error in
            guard case .invalidMCPConfig? = error as? ClaudeSessionError else {
                return XCTFail("期望 invalidMCPConfig（FIFO 非常规文件），得到 \(error)")
            }
        }
    }

    // MARK: - 流式：init / text delta / UTF-8 跨块 / 末行无换行

    func testStreamsInitTextDeltasUTF8SplitAcrossChunksAndCompletionWithoutTrailingNewline() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf '%s\\n' '{"type":"system","subtype":"init","session_id":"sess-u1"}'
        printf '%s' '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"中'
        sleep 0.05
        printf '%s' '文"}}}'
        printf '\\n'
        printf '%s' '{"type":"result","subtype":"success"}'
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        let events = try await collect((try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events)
        XCTAssertEqual(events, [
            .sessionStarted(sessionID: "sess-u1"),
            .textDelta("中文"),
            .completed,
        ])
    }

    // MARK: - tool / retry / unknown diagnostic

    func testParsesToolStartFinishRetryAndUnknownDiagnostics() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf '%s\\n' '{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_1","name":"Bash","input":{"command":"ls"}}}}'
        printf '%s\\n' '{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_1","is_error":false,"content":"ok"}]}}'
        printf '%s\\n' '{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_2","name":"Read","input":{}}}}'
        printf '%s\\n' '{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_2","is_error":true,"content":"boom"}]}}'
        printf '%s\\n' '{"type":"system","subtype":"api_retry","attempt":2,"max_retries":5,"message":"rate limited"}'
        printf '%s\\n' '{"type":"totally_unknown_type","x":1}'
        printf '%s\\n' 'not a json line'
        printf '%s\\n' '{"type":"stream_event","event":{"type":"content_block_stop","index":1}}'
        printf '%s' '{"type":"result","subtype":"success"}'
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        let events = try await collect((try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events)
        XCTAssertTrue(events.contains(.toolStarted(ClaudeToolActivity(id: "toolu_1", name: "Bash", detail: "", state: .running))))
        XCTAssertTrue(events.contains(.toolFinished(ClaudeToolActivity(id: "toolu_1", name: "Bash", detail: "ok", state: .succeeded))))
        XCTAssertTrue(events.contains(.toolStarted(ClaudeToolActivity(id: "toolu_2", name: "Read", detail: "", state: .running))))
        XCTAssertTrue(events.contains(.toolFinished(ClaudeToolActivity(id: "toolu_2", name: "Read", detail: "boom", state: .failed))))
        XCTAssertTrue(events.contains(.retry(attempt: 2, maxAttempts: 5)))
        let diagnostics = events.compactMap { event -> String? in
            if case .diagnostic(let text) = event { return text }
            return nil
        }
        XCTAssertTrue(diagnostics.contains { $0.contains("totally_unknown_type") }, "未知类型必须产生 diagnostic：\(diagnostics)")
        XCTAssertTrue(diagnostics.contains { $0.contains("无法解析") }, "非 JSON 行必须产生 diagnostic：\(diagnostics)")
        XCTAssertEqual(events.last, .completed)
        // content_block_stop 等良性事件不产生事件
        XCTAssertEqual(events.filter { $0 == .toolStarted(ClaudeToolActivity(id: "toolu_1", name: "Bash", detail: "", state: .running)) }.count, 1)
    }

    // MARK: - 退出码错误 + 大 stderr 有界

    func testNonzeroExitFailsWithBoundedStderrDetail() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf '%s\\n' '{"type":"result","subtype":"success"}'
        i=0
        while [ $i -lt 5000 ]; do
          echo "stderr line $i 中文填充 padding padding padding padding padding padding padding padding padding padding"
          i=$((i + 1))
        done >&2
        exit 3
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        do {
            _ = try await collect((try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events)
            XCTFail("退出码非 0 必须失败")
        } catch let error as ClaudeSessionError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 processFailed，得到 \(error)")
            }
            XCTAssertTrue(message.contains("退出码 3"), "消息必须包含退出码：\(message)")
            XCTAssertTrue(message.contains("stderr 已截断"), "大 stderr 必须截断：\(message)")
            XCTAssertLessThan(message.count, 4500, "错误消息必须是有界截断后的 stderr 尾部")
        } catch {
            XCTFail("期望 ClaudeSessionError，得到 \(error)")
        }
    }

    func testLargeStderrDoesNotBlockSuccessPath() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        i=0
        while [ $i -lt 5000 ]; do
          echo "stderr line $i padding padding padding padding padding padding padding padding padding padding"
          i=$((i + 1))
        done >&2
        printf '%s\\n' '{"type":"system","subtype":"init","session_id":"sess-big"}'
        printf '%s' '{"type":"result","subtype":"success"}'
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        let start = Date()
        let events = try await collect((try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events)
        XCTAssertEqual(events, [.sessionStarted(sessionID: "sess-big"), .completed])
        XCTAssertLessThan(Date().timeIntervalSince(start), 10, "大 stderr 并行有界排空，请求必须有界完成")
    }

    // MARK: - 退出码 0 未收到 result 时补发 completed

    func testExitZeroWithoutResultEmitsSynthesizedCompletion() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf '%s\\n' '{"type":"system","subtype":"init","session_id":"sess-noresult"}'
        exit 0
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        let events = try await collect((try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events)
        XCTAssertEqual(events, [.sessionStarted(sessionID: "sess-noresult"), .completed])
    }

    func testTerminalErrorResultNeverSynthesizesCompletionEvenWithExitZero() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf '%s\\n' '{"type":"system","subtype":"init","session_id":"sess-terr"}'
        printf '%s\\n' '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"部分"}}}'
        printf '%s' '{"type":"result","subtype":"error_during_execution","result":"工具执行失败","is_error":true}'
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        var events: [ClaudeSessionEvent] = []
        do {
            for try await event in (try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events {
                events.append(event)
            }
            XCTFail("终态错误（即使退出码 0）必须让事件流以错误结束，而不是正常结束")
        } catch let error as ClaudeSessionError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 processFailed，得到 \(error)")
            }
            XCTAssertTrue(message.contains("工具执行失败"), "错误消息必须携带终态错误内容：\(message)")
        } catch {
            XCTFail("期望 ClaudeSessionError，得到 \(error)")
        }

        XCTAssertTrue(events.contains(.sessionStarted(sessionID: "sess-terr")), "init 事件不得丢失：\(events)")
        XCTAssertTrue(events.contains(.textDelta("部分")), "终态错误前的流式文本不得丢失：\(events)")
        XCTAssertTrue(events.contains(.terminalError("工具执行失败")), "terminalError 必须作为事件投递：\(events)")
        XCTAssertFalse(events.contains(.completed), "终态错误绝不得补发 completed（不可冒充成功）：\(events)")
    }

    // MARK: - 取消：终止子进程、无孤儿、事件流 cancelled

    func testCancelTerminatesChildAndReportsCancelled() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/usr/bin/env python3
        import os, signal, sys, time
        with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
            f.write(str(os.getpid()))
        sys.stdout.write('{"type":"system","subtype":"init","session_id":"sess-c"}\\n')
        sys.stdout.write('{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"部分"}}}\\n')
        sys.stdout.flush()
        with open(os.path.join(os.getcwd(), "flushed.marker"), "w") as f:
            f.write("1")
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        while True:
            time.sleep(0.1)
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let start = Date()

        let handle = try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)
        var events: [ClaudeSessionEvent] = []
        let markerTask = Task {
            let marker = workspace.appendingPathComponent("flushed.marker")
            let deadline = Date().addingTimeInterval(3)
            while Date() < deadline, !FileManager.default.fileExists(atPath: marker.path) {
                try? await Task.sleep(for: .milliseconds(20))
            }
        }
        // 看门狗兜底：异常场景（子进程未输出）下也能在 10s 内结束，不依赖固定取消时机。
        let watchdog = Task {
            try? await Task.sleep(for: .seconds(10))
            handle.cancel()
        }
        // 测试自身消费事件流（与 collect 模式一致）；收到流式文本后立即取消——
        // 此时 pid 文件必然已写出，取消时机与子进程启动速度无关（确定性）。
        do {
            for try await event in handle.events {
                events.append(event)
                if case .textDelta = event {
                    handle.cancel()
                }
            }
            XCTFail("取消后事件流必须以 cancelled 结束，而不是正常结束")
        } catch let error as ClaudeSessionError {
            XCTAssertEqual(error, .cancelled, "取消后事件流必须以 cancelled 结束，得到 \(error)")
        } catch {
            XCTFail("期望 ClaudeSessionError.cancelled，得到 \(error)")
        }
        watchdog.cancel()
        await watchdog.value
        await markerTask.value

        XCTAssertTrue(events.contains(.sessionStarted(sessionID: "sess-c")), "取消前已收到的 init 事件不得丢失：\(events)")
        XCTAssertTrue(events.contains(.textDelta("部分")), "取消前已收到的流式文本不得丢失：\(events)")
        XCTAssertFalse(events.contains(.completed), "取消路径不得补发 completed")

        let pidURL = workspace.appendingPathComponent("child.pid")
        let pidText = (try? String(contentsOf: pidURL, encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0)
        let reaped = await waitForChildExit(pid: pid, timeout: 10)
        XCTAssertTrue(reaped, "取消后子进程必须被终止并 reap，无孤儿")
        XCTAssertLessThan(Date().timeIntervalSince(start), 20, "取消回归必须有总预算")
    }


    // MARK: - 静态 NDJSON 解析器映射

    func testParserUnitMappings() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }

        // 真实 stream-json 结构 fixture：system/init
        XCTAssertEqual(parse(#"{"type":"system","subtype":"init","session_id":"s1"}"#),
                       .event(.sessionStarted(sessionID: "s1")))
        XCTAssertEqual(parse(#"{"type":"system","subtype":"connection_status"}"#), .ignored)
        // 真实结构：api_retry 是 system 子类型，官方字段为 max_retries
        XCTAssertEqual(parse(#"{"type":"system","subtype":"api_retry","attempt":3,"max_retries":6,"message":"busy"}"#),
                       .event(.retry(attempt: 3, maxAttempts: 6)))
        // 兼容旧字段 max_attempts 与旧式顶层 api_retry
        XCTAssertEqual(parse(#"{"type":"system","subtype":"api_retry","attempt":2,"max_attempts":4,"message":"old"}"#),
                       .event(.retry(attempt: 2, maxAttempts: 4)))
        XCTAssertEqual(parse(#"{"type":"api_retry","attempt":1,"max_retries":4}"#),
                       .event(.retry(attempt: 1, maxAttempts: 4)))
        // 真实结构：stream_event.event 是嵌套对象（带 index/顶层 session_id）
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"hi"}}}"#),
                       .event(.textDelta("hi")))
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"中"}},"session_id":"s1"}"#),
                       .event(.textDelta("中")))
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"x"}}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"cmd\":\"ls\"}"}}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_stop","index":0}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"message_start","message":{"id":"m1"}}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"message_stop"}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"Bash","input":{}}},"session_id":"s1"}"#),
                       .event(.toolStarted(ClaudeToolActivity(id: "t1", name: "Bash", detail: "", state: .running))))
        // 负向：旧的扁平假结构（event 为字符串、content_block/delta 在顶层）
        // 不得产生 textDelta/toolStarted——解码失败为 malformed，防回退。
        let flatDelta = parse(#"{"type":"stream_event","event":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}"#)
        XCTAssertEqual(flatDelta, .malformed, "扁平 event 字符串不得被当作 textDelta")
        XCTAssertNotEqual(flatDelta, .event(.textDelta("hi")))
        let flatStart = parse(#"{"type":"stream_event","event":"content_block_start","content_block":{"type":"tool_use","id":"t1","name":"Bash","input":{}}}"#)
        XCTAssertEqual(flatStart, .malformed, "扁平 event 字符串不得被当作 toolStarted")
        XCTAssertNotEqual(flatStart, .event(.toolStarted(ClaudeToolActivity(id: "t1", name: "Bash", detail: "", state: .running))))
        XCTAssertEqual(parse(#"{"type":"stream_event","event":"content_block_stop","index":0}"#), .malformed, "扁平 content_block_stop 同样不可解析")

        // 兼容保留：result/tool_use 结束（is_error 区分工具成败），但不依赖它
        XCTAssertEqual(parse(#"{"type":"result","subtype":"tool_use","tool_use_id":"t1","result":"done","is_error":false}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "t1", name: "Bash", detail: "done", state: .succeeded))))
        XCTAssertEqual(parse(#"{"type":"result","subtype":"tool_use","tool_use_id":"t2","result":{"error":"bad"},"is_error":true}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "t2", name: "tool", detail: #"{"error":"bad"}"#, state: .failed))))
        // 真实结构：type=user 完整消息的 message.content 含 tool_result → toolFinished
        XCTAssertEqual(parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","is_error":false,"content":"done"}]}}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "t1", name: "Bash", detail: "done", state: .succeeded))))
        XCTAssertEqual(parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t2","is_error":true,"content":"boom"}]}}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "t2", name: "tool", detail: "boom", state: .failed))))
        // 未登记 tool id 回退名 "tool"
        XCTAssertEqual(parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"unseen","is_error":false,"content":""}]}}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "unseen", name: "tool", detail: "", state: .succeeded))))
        // 终态 result：成功与错误不可混淆
        XCTAssertEqual(parse(#"{"type":"result","subtype":"success","result":"ok"}"#), .event(.completed))
        XCTAssertEqual(parse(#"{"type":"result","subtype":"error_during_execution","result":"工具执行失败","is_error":true}"#),
                       .event(.terminalError("工具执行失败")))
        XCTAssertEqual(parse(#"{"type":"result","subtype":"system_error","result":"boom","is_error":true}"#),
                       .event(.terminalError("boom")))
        XCTAssertEqual(parse(#"{"type":"result","subtype":"error_modal","result":"需要用户确认","is_error":true}"#),
                       .event(.terminalError("需要用户确认")))
        XCTAssertEqual(parse(#"{"type":"result","subtype":"error_during_execution","is_error":true,"terminal_reason":"aborted_streaming","errors":["request interrupted","network unavailable"]}"#),
                       .event(.terminalError("request interrupted；network unavailable")),
                       "真实 CLI 错误应优先显示 errors[]，不能退化成泛化文案")
        XCTAssertEqual(parse(#"{"type":"result","subtype":"unknown_sub","result":"x","is_error":true}"#),
                       .event(.terminalError("x")), "未知子类型但 is_error=true 必须按终态错误处理")
        XCTAssertEqual(parse(#"{"type":"result","subtype":"unknown_sub","result":"x"}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"result","subtype":"notifications"}"#), .ignored)
        // stream-json 完整消息快照是良性行
        XCTAssertEqual(parse(#"{"type":"assistant","message":{"id":"m1"}}"#), .ignored)
        XCTAssertEqual(parse(#"{"type":"user","message":{"role":"user","content":[]}}"#), .ignored, "无 tool_result 的 user 快照良性忽略")
        XCTAssertEqual(parse(#"{"type":"weird_new_type","x":1}"#), .event(.diagnostic("未知输出类型：weird_new_type")))
        XCTAssertEqual(parse("garbage"), .malformed)
        XCTAssertEqual(parse(#"{"type":"error","message":"权限不足"}"#), .event(.diagnostic("权限不足")))
        XCTAssertEqual(parse(#"{"type":"api_error","message":"API 错误"}"#), .event(.diagnostic("API 错误")))
    }

    func testUserMessageToolResultParsedAsToolFinished() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }

        // 真实 agent loop：tool_use start（嵌套 event）→ user 完整消息（tool_result）
        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_a","name":"Read","input":{}}}}"#)
        XCTAssertEqual(parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_a","is_error":false,"content":"文件内容"}]}}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "toolu_a", name: "Read", detail: "文件内容", state: .succeeded))))

        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_b","name":"Bash","input":{}}}}"#)
        XCTAssertEqual(parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_b","is_error":true,"content":"exit 1"}]}}"#),
                       .event(.toolFinished(ClaudeToolActivity(id: "toolu_b", name: "Bash", detail: "exit 1", state: .failed))))

        // 一条 user 消息含多个 tool_result → 多个 toolFinished 事件
        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_c","name":"Read","input":{}}}}"#)
        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_d","name":"Bash","input":{}}}}"#)
        XCTAssertEqual(
            parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_c","is_error":false,"content":"ok"},{"type":"tool_result","tool_use_id":"toolu_d","is_error":true,"content":"bad"}]}}"#),
            .events([
                .toolFinished(ClaudeToolActivity(id: "toolu_c", name: "Read", detail: "ok", state: .succeeded)),
                .toolFinished(ClaudeToolActivity(id: "toolu_d", name: "Bash", detail: "bad", state: .failed)),
            ])
        )
    }

    // MARK: - 静态 argv 构造

    func testArgumentsBuilderIsFixedShape() {
        let mcp = "/tmp/w/.claude/montage-mcp.json"
        let instruction = "系统指令"
        let base = ClaudeSessionClient.arguments(prompt: "p", systemInstruction: instruction, resumeSessionID: nil, mcpConfigPath: mcp)
        XCTAssertEqual(base, ClaudeSessionClient.baseArguments
            + ["--mcp-config", mcp, "--strict-mcp-config", "--tools", "", "--disable-slash-commands", "--append-system-prompt", instruction, "p"])

        let resumed = ClaudeSessionClient.arguments(prompt: "p", systemInstruction: instruction, resumeSessionID: "sid-1", mcpConfigPath: mcp)
        XCTAssertEqual(resumed, ClaudeSessionClient.baseArguments
            + ["--mcp-config", mcp, "--strict-mcp-config", "--tools", "", "--disable-slash-commands", "--resume", "sid-1", "--append-system-prompt", instruction, "p"])

        let contextJSON = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp/w"}"#
        let composed = ClaudeSessionClient.systemInstruction(workspaceRoot: "/tmp/w", contextJSON: contextJSON)
        XCTAssertTrue(composed.contains("/tmp/w/.agents/skills/resolve-agent-editor/SKILL.md"))
        XCTAssertTrue(composed.contains("resolve-safety"))
        XCTAssertTrue(composed.contains(ClaudeSessionClient.montageContextDelimiterStart))
        XCTAssertTrue(composed.contains(ClaudeSessionClient.montageContextDelimiterEnd))
        XCTAssertTrue(composed.contains(contextJSON), "系统指令必须内嵌 context JSON")
    }

    func testMusicInstructionsUseActualTaskPanelAndNoImplicitBeatSync() throws {
        var state = MontageOrchestrationState.default
        state.workspaceRoot = "/tmp/w"
        state.idea = "User-selected music and exact starting point"
        let discussion = try MontageConversationContext(state: state).makeSystemContextJSON()
        let production = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp/w"}"#
        for context in [discussion, production] {
            let instruction = ClaudeSessionClient.systemInstruction(workspaceRoot: "/tmp/w", contextJSON: context)
            XCTAssertTrue(instruction.contains(ClaudeSessionClient.musicWorkflowInstruction))
            XCTAssertTrue(instruction.contains("也可在 OpenMontage 工作台当前任务"))
            XCTAssertTrue(instruction.contains("侧栏名称是「制作工作台」"))
            XCTAssertTrue(instruction.contains("只切页并保留所选任务"))
            XCTAssertTrue(instruction.contains("不代表当前对话已经新建项目"))
            XCTAssertTrue(instruction.contains("选择配乐与节奏"))
            XCTAssertTrue(instruction.contains("准备配乐并返回试听"))
            XCTAssertTrue(instruction.contains("不检测自带音乐的时长、不写入制作设置"))
            XCTAssertTrue(instruction.contains("不因选择原音轨自动重新卡点"))
            XCTAssertTrue(instruction.contains("本地拍点估计"))
            XCTAssertTrue(instruction.contains("不能承诺精确逐拍卡点"))
            XCTAssertTrue(instruction.contains("讨论或基础组装不代表后半程已完成"))
            XCTAssertTrue(instruction.contains("montage_apply_openmontage_music"))
            XCTAssertTrue(instruction.contains("montage_render_openmontage_final"))
            XCTAssertTrue(instruction.contains("不能凭工具成功声称看过画面、听过声音或完整播放"))
            XCTAssertTrue(instruction.contains("方案卡的 idea 也保留这些确切输入"))
            XCTAssertTrue(instruction.contains("不保存配乐选择或授权"))
        }
    }

    func testReferenceFramingInstructionsSeparateDraftPreparationAndNewVersion() throws {
        var state = MontageOrchestrationState.default
        state.workspaceRoot = "/tmp/w"
        let discussion = try MontageConversationContext(state: state).makeSystemContextJSON()
        let production = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp/w"}"#
        for context in [discussion, production] {
            let instruction = ClaudeSessionClient.systemInstruction(workspaceRoot: "/tmp/w", contextJSON: context)
            XCTAssertTrue(instruction.contains(ClaudeSessionClient.referenceFramingInstruction))
            XCTAssertTrue(instruction.contains("默认「统一 16:9」"))
            XCTAssertTrue(instruction.contains("明确选择「跟随参考画幅」"))
            XCTAssertTrue(instruction.contains("执行以已准备回执为准"))
            XCTAssertTrue(instruction.contains("旧版不覆盖"))
            XCTAssertTrue(instruction.contains("不直接删除用户的合成或裁切"))
            XCTAssertTrue(instruction.contains("基础组装不自动调色"))
            XCTAssertTrue(instruction.contains("有限 SDR 参考配色由后续独立风格版本"))
            XCTAssertTrue(instruction.contains("不能承诺 HDR 或完整特效还原"))
        }
    }

    func testMusicGuidanceSeparatesSearchSeparationAndBeatEstimatesFromApproval() {
        let instruction = ClaudeSessionClient.musicWorkflowInstruction
        XCTAssertTrue(instruction.contains("montage_search_music"))
        XCTAssertTrue(instruction.contains("不发送私有素材路径"))
        XCTAssertTrue(instruction.contains("下载由 App 单独确认，不自动下载首个结果"))
        XCTAssertTrue(instruction.contains("可另选本地伴奏分离"))
        XCTAssertTrue(instruction.contains("需要独立环境和使用授权"))
        XCTAssertTrue(instruction.contains("不保证彻底去除人声或环境声"))
        XCTAssertTrue(instruction.contains("拍点是估计"))
        XCTAssertTrue(instruction.contains("试听、导入时间线、导出和完整播放确认分别进行"))
        XCTAssertFalse(instruction.contains("不是逐拍检测"))
    }

    func testProductionGuidanceUsesCompactInputsWithoutEvidenceCopying() {
        let context = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp/w"}"#
        let instruction = ClaudeSessionClient.systemInstruction(workspaceRoot: "/tmp/w", contextJSON: context)
        XCTAssertTrue(instruction.contains("紧凑选片不要求你生成或重抄 asset_manifest、edit_decisions"))
        XCTAssertTrue(instruction.contains("idea、scene 的版本化 Mac 指导和原项目完整 schema"))
        XCTAssertTrue(instruction.contains("candidate_evidence_preserved 是返回标记，不是输入参数"))
        XCTAssertTrue(instruction.contains("capabilities.openmontage.local_retrieval"))
        XCTAssertTrue(instruction.contains("只接受 database_path、contract_path、query、model_bundle_lock、top_k"))
        XCTAssertTrue(instruction.contains("不要读取或更新 CLI 自动记忆文件"))
        XCTAssertTrue(instruction.contains("每项 transition_in、transition_out 都必须是 \"cut\""))
        XCTAssertTrue(instruction.contains("保持场景顺序、时长比例及 brief.metadata.mac_reference 原样"))
        XCTAssertTrue(instruction.contains("montage_execute_openmontage_edit 的执行权限"))
        XCTAssertFalse(instruction.contains("生成 brief、scene_plan、asset_manifest、edit_decisions"))
    }

    func testProductionGuidanceUsesVersionedMacViewWithoutDuplicateDocumentReads() {
        let context = #"{"kind":"montage_orchestration_context","schema_version":1,"workspace_root":"/tmp/w"}"#
        for readEnabled in [false, true] {
            let instruction = ClaudeSessionClient.systemInstruction(
                workspaceRoot: "/tmp/w", contextJSON: context, nativeVisionReadEnabled: readEnabled)
            XCTAssertTrue(instruction.contains("response_view=mac_compact_view、view_version=1"))
            XCTAssertTrue(instruction.contains("artifact_schemas 保留原项目完整 schema"))
            XCTAssertTrue(instruction.contains("每段指导本任务只读取一次，不重复 Read 已由工具提供的指导"))
            XCTAssertTrue(instruction.contains("以下路径标明工作区指导来源，不要求重复 Read"))
            XCTAssertTrue(instruction.contains("/tmp/w/.agents/skills/resolve-agent-editor/SKILL.md"))
            XCTAssertTrue(instruction.contains("/tmp/w/.agents/skills/resolve-agent-editor/references/resolve-safety.md"))
            XCTAssertFalse(instruction.contains("在采取任何操作之前，必须先读取以下工作区文档"))
            XCTAssertFalse(instruction.contains("完整固定文档通过"))
            XCTAssertTrue(instruction.contains("reference、asset、edit、compose 保持原完整输出"))
            XCTAssertTrue(instruction.contains("不能截断必填 schema、源视觉描述或参考镜头行"))
            XCTAssertTrue(instruction.contains("先启动 Resolve 并识别项目和时间线"))
            XCTAssertTrue(instruction.contains("在清楚命名的工作副本操作"))
            XCTAssertTrue(instruction.contains("编辑决策前先在副本检查方向元数据和真实本地渲染帧"))
            XCTAssertTrue(instruction.contains("回读修复后画面并留修复标记"))
            XCTAssertTrue(instruction.contains("不使用 Blackmagic 在线服务、云项目或云媒体"))
            XCTAssertTrue(instruction.contains("不生成替代素材、不上传媒体"))
            XCTAssertTrue(instruction.contains("工具回执不构成人工画面、听音或最终验收"))
            XCTAssertTrue(instruction.contains("失败原生操作不得盲目重试"))
            XCTAssertTrue(instruction.contains("从 reference_start=0 开始"))
            XCTAssertTrue(instruction.contains("每次按 reference_page.next_start 取下一页，直到 null"))
            XCTAssertTrue(instruction.contains("不能将第一页当作完整参考"))
            if readEnabled {
                XCTAssertTrue(instruction.contains("仅在固定 MCP 未提供所需白名单流程文档时读取该文档"))
                XCTAssertTrue(instruction.contains("图片读取必须先取得 App 同意"))
            } else {
                XCTAssertTrue(instruction.contains("本轮没有 Read；通过固定 MCP 工具读取工作区指导"))
            }
        }
    }

    func testAppSessionDisablesAutoMemoryWithoutChangingProviderEnvironment() {
        let base = ["CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0", "ANTHROPIC_AUTH_TOKEN": "fake-test-token", "PATH": "/fake/bin"]
        let environment = ClaudeSessionClient.appSessionEnvironment(base)
        XCTAssertEqual(environment, ["CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_TOOL_SEARCH": "false", "ANTHROPIC_AUTH_TOKEN": "fake-test-token", "PATH": "/fake/bin"])
        XCTAssertEqual(base["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "0")
        XCTAssertEqual(ClaudeSessionClient.appSessionEnvironment([:]), ["CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_TOOL_SEARCH": "false"])
    }

    // MARK: - 默认 workspace 解析（不依赖 Finder cwd，全部注入测试）

    func testDefaultExecutablePrefersOverrideThenPathThenNativeInstaller() {
        XCTAssertEqual(ClaudeSessionConfiguration.defaultExecutable(
            environment: ["MONTAGE_AGENT_CLAUDE_PATH": "/custom/claude", "PATH": "/bin"],
            homeDirectory: "/fake/home",
            isExecutable: { _ in false }
        ), "/custom/claude")
        XCTAssertEqual(ClaudeSessionConfiguration.defaultExecutable(
            environment: ["PATH": "/first:/second"],
            homeDirectory: "/fake/home",
            isExecutable: { $0 == "/second/claude" }
        ), "/second/claude")
        XCTAssertEqual(ClaudeSessionConfiguration.defaultExecutable(
            environment: [:],
            homeDirectory: "/fake/home",
            isExecutable: { $0 == "/fake/home/.local/bin/claude" }
        ), "/fake/home/.local/bin/claude")
    }

    func testDefaultWorkspacePrefersEnvironmentVariable() {
        XCTAssertEqual(ClaudeSessionConfiguration.defaultWorkspace(
            environment: ["MONTAGE_AGENT_WORKSPACE": "/injected/ws"],
            homeDirectory: "/fake/home",
            fileExists: { $0 == "/injected/ws" }
        ), "/injected/ws")

        // 环境变量为空白时忽略，继续走 marker/fallback
        XCTAssertEqual(ClaudeSessionConfiguration.defaultWorkspace(
            environment: ["MONTAGE_AGENT_WORKSPACE": "   "],
            homeDirectory: "/fake/home",
            fileExists: { _ in false }
        ), "/fake/home")
    }

    func testDefaultWorkspaceFallsBackToProjectMarkerThenSafeHome() {
        // 项目标记：候选目录存在 .claude/montage-mcp.json
        let marker = "/fake/home/Documents/MontageAgent/.claude/montage-mcp.json"
        let bridge = "/fake/home/Documents/MontageAgent/scripts/macos_app_bridge.py"
        XCTAssertEqual(ClaudeSessionConfiguration.defaultWorkspace(
            environment: [:],
            homeDirectory: "/fake/home",
            currentDirectory: "/unrelated",
            fileExists: { $0 == marker || $0 == bridge }
        ), "/fake/home/Documents/MontageAgent")

        // 无 env、无 marker → 明确安全 fallback = home
        XCTAssertEqual(ClaudeSessionConfiguration.defaultWorkspace(
            environment: [:],
            homeDirectory: "/fake/home",
            currentDirectory: "/unrelated",
            fileExists: { _ in false }
        ), "/fake/home")

        // env 不存在时 marker 优先于 fallback
        XCTAssertEqual(ClaudeSessionConfiguration.defaultWorkspace(
            environment: ["MONTAGE_AGENT_WORKSPACE": "/missing/ws"],
            homeDirectory: "/fake/home",
            currentDirectory: "/unrelated",
            fileExists: { $0 == marker || $0 == bridge }
        ), "/fake/home/Documents/MontageAgent")
    }

    func testConfigurationResolvesDefaultWorkspaceFromEnvironmentWithoutCwd() throws {
        let workspace = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-config-default-ws-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let config = ClaudeSessionConfiguration(
            executablePath: "/opt/homebrew/bin/claude",
            workspaceRoot: nil,
            environment: ["MONTAGE_AGENT_WORKSPACE": workspace.path]
        )
        XCTAssertEqual(config.workspaceRoot, workspace.path, "默认 workspace 必须来自环境变量而非 Finder cwd")
        XCTAssertEqual(config.mcpConfigPath, workspace.path + "/.claude/montage-mcp.json")
    }

    func testSessionIDValidation() {
        XCTAssertTrue(ClaudeSessionClient.isValidSessionID("sess-abc-123"))
        XCTAssertTrue(ClaudeSessionClient.isValidSessionID("01234567-89ab-cdef-0123-456789abcdef"))
        XCTAssertFalse(ClaudeSessionClient.isValidSessionID(""))
        XCTAssertFalse(ClaudeSessionClient.isValidSessionID("bad id"))
        XCTAssertFalse(ClaudeSessionClient.isValidSessionID("x;rm -rf /"))
        XCTAssertFalse(ClaudeSessionClient.isValidSessionID(String(repeating: "a", count: 65)))
    }

    // MARK: - result/subtype=success 但 is_error=true：真实失败回归

    /// build30 Finder 真实失败形态：旧 parser 把 subtype=success 优先当
    /// completed，随后只报 exit1/no stderr。is_error=true 必须映射为终态错误。
    func testResultSuccessWithIsErrorTrueMapsToTerminalErrorNotCompleted() throws {
        var toolNames: [String: String] = [:]
        let failureLine = #"{"type":"result","subtype":"success","is_error":true,"result":"Not logged in · Please run /login","terminal_reason":"api_error"}"#
        XCTAssertEqual(
            ClaudeNDJSONStreamParser.parseLine(failureLine, runningToolNames: &toolNames),
            .event(.terminalError("Not logged in · Please run /login"))
        )
        // 无 is_error（或 is_error=false）的 subtype=success 仍是合法 completed
        XCTAssertEqual(
            ClaudeNDJSONStreamParser.parseLine(#"{"type":"result","subtype":"success"}"#, runningToolNames: &toolNames),
            .event(.completed)
        )
        XCTAssertEqual(
            ClaudeNDJSONStreamParser.parseLine(#"{"type":"result","subtype":"success","is_error":false,"result":"ok"}"#, runningToolNames: &toolNames),
            .event(.completed)
        )
    }

    func testParserRecordsTerminalErrorForIsErrorSuccessWithoutCompletion() {
        let parser = ClaudeNDJSONStreamParser()
        var events: [ClaudeSessionEvent] = []
        parser.append(
            Data(#"{"type":"result","subtype":"success","is_error":true,"result":"Not logged in · Please run /login","terminal_reason":"api_error"}"#.utf8),
            emit: { events.append($0) }
        )
        // 末行无换行：EOF 时 finish 才会 flush 该行（与真实流一致）。
        parser.finish(emit: { events.append($0) })
        XCTAssertEqual(events, [.terminalError("Not logged in · Please run /login")])
        XCTAssertEqual(parser.terminalErrorMessage, "Not logged in · Please run /login")
        XCTAssertFalse(parser.sawCompletion, "is_error=true 的 success 不得记为合法 completed")
    }

    /// fake child 输出真实失败 result 后 exit 1、stderr 为空：最终错误必须
    /// 携带真实错误内容，不得退化为“退出码 1，无错误输出”，不得补发 completed。
    func testIsErrorSuccessResultThenExitOneReportsRealError() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf '%s\\n' '{"type":"system","subtype":"init","session_id":"sess-nli"}'
        printf '%s\\n' '{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"Not logged in · Please run /login"}]}}'
        printf '%s' '{"type":"result","subtype":"success","is_error":true,"result":"Not logged in · Please run /login","terminal_reason":"api_error"}'
        exit 1
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        var events: [ClaudeSessionEvent] = []
        do {
            for try await event in (try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events {
                events.append(event)
            }
            XCTFail("真实失败（is_error=true）必须让事件流以错误结束，而不是正常结束")
        } catch let error as ClaudeSessionError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 processFailed，得到 \(error)")
            }
            XCTAssertTrue(message.contains("Not logged in"), "最终错误必须携带真实错误内容：\(message)")
            XCTAssertFalse(message.contains("无错误输出"), "不得退化为无错误输出：\(message)")
            XCTAssertFalse(message.contains("退出码"), "不得退化为退出码解读：\(message)")
        } catch {
            XCTFail("期望 ClaudeSessionError，得到 \(error)")
        }

        XCTAssertTrue(events.contains(.sessionStarted(sessionID: "sess-nli")), "init 事件不得丢失：\(events)")
        XCTAssertTrue(events.contains(.terminalError("Not logged in · Please run /login")), "terminalError 必须作为事件投递：\(events)")
        XCTAssertFalse(events.contains(.completed), "真实失败绝不得补发 completed：\(events)")
    }

    // MARK: - Claude child allowlist 环境（纯函数注入测试，只用假值）

    func testEnvironmentResolverBaseWinsLaunchctlFillsShellCompletes() {
        let base: [String: String] = [
            "ANTHROPIC_MODEL": "base-model",
            "ANTHROPIC_AUTH_TOKEN": "   ",
            "ANTHROPIC_BASE_URL": "",
            "HOME": "/Users/fake",
            "USER": "fakeuser",
            "PATH": "/usr/bin:/bin",
            "MONTAGE_UNRELATED": "keep",
        ]
        let launchctl: (String) -> String? = { name in
            switch name {
            case "ANTHROPIC_MODEL": return "launchctl-model"
            case "ANTHROPIC_AUTH_TOKEN": return "   "
            case "ANTHROPIC_BASE_URL": return "https://launchctl.fake.invalid"
            case "CLAUDE_CODE_EFFORT_LEVEL": return "launchctl-effort"
            default: return nil
            }
        }
        let shell: ([String: String]) -> [String: String] = { env in
            XCTAssertEqual(env["HOME"], "/Users/fake", "shell 必须继承 App base 的 HOME")
            XCTAssertEqual(env["USER"], "fakeuser", "shell 必须继承 App base 的 USER")
            XCTAssertEqual(env["PATH"], "/usr/bin:/bin", "shell 必须继承 App base 的 PATH")
            return [
                "ANTHROPIC_AUTH_TOKEN": "fake-anthropic-shell-token",
                "ANTHROPIC_BASE_URL": "https://shell.fake.invalid",
                "CLAUDE_CODE_SUBAGENT_MODEL": "fake-subagent",
                "HOME": "/shell/home",
                "SECRET_LEAK_VAR": "do-not-import",
            ]
        }

        let resolved = ClaudeChildEnvironment.resolve(base: base, launchctlLookup: launchctl, shellSnapshot: shell)
        XCTAssertEqual(resolved["ANTHROPIC_MODEL"], "base-model", "base 非空值优先，launchctl 不得覆盖")
        XCTAssertEqual(resolved["ANTHROPIC_BASE_URL"], "https://launchctl.fake.invalid", "空值由 launchctl 补入")
        XCTAssertEqual(resolved["CLAUDE_CODE_EFFORT_LEVEL"], "launchctl-effort")
        XCTAssertEqual(resolved["ANTHROPIC_AUTH_TOKEN"], "fake-anthropic-shell-token", "空白值由 shell 补入")
        XCTAssertEqual(resolved["CLAUDE_CODE_SUBAGENT_MODEL"], "fake-subagent")
        XCTAssertEqual(resolved["HOME"], "/Users/fake", "shell 的非 allowlist 值不得导入")
        XCTAssertEqual(resolved["MONTAGE_UNRELATED"], "keep", "base 非 allowlist 变量完整保留")
        XCTAssertNil(resolved["SECRET_LEAK_VAR"], "shell 非 allowlist 变量绝不导入")
    }

    func testEnvironmentResolverSkipsEmptyFailedLookups() {
        let base: [String: String] = ["HOME": "/fake/home"]
        let launchctl: (String) -> String? = { _ in nil }
        let shell: ([String: String]) -> [String: String] = { _ in [
            "ANTHROPIC_MODEL": "fake-model",
            "CLAUDE_CODE_EFFORT_LEVEL": "",
            "CLAUDE_CODE_SUBAGENT_MODEL": "  ",
            "NOT_IN_ALLOWLIST": "nope",
        ]}

        let resolved = ClaudeChildEnvironment.resolve(base: base, launchctlLookup: launchctl, shellSnapshot: shell)
        XCTAssertEqual(resolved["ANTHROPIC_MODEL"], "fake-model")
        XCTAssertNil(resolved["CLAUDE_CODE_EFFORT_LEVEL"], "空值不写")
        XCTAssertNil(resolved["CLAUDE_CODE_SUBAGENT_MODEL"], "空白值不写")
        XCTAssertNil(resolved["ANTHROPIC_AUTH_TOKEN"], "launchctl 失败且 shell 未提供 → 保持缺失")
        XCTAssertNil(resolved["NOT_IN_ALLOWLIST"], "非 allowlist 绝不导入")
        XCTAssertEqual(resolved["HOME"], "/fake/home")
    }

    func testParseEnvironmentSnapshotExtractsOnlyAllowlistNonEmptyValues() {
        // NUL 分隔快照不含换行；名称必须精确匹配 allowlist 且值非空。
        let entries = [
            "ANTHROPIC_MODEL=fake-model\0",
            "ANTHROPIC_BASE_URL=https://fake.invalid\0",
            "ANTHROPIC_AUTH_TOKEN=fake-anthropic-test-only-000\0",
            "SECRET_NOT_ALLOWLIST=must-not-import\0",
            "ANTHROPIC_FAKE_EXTRA=not-in-allowlist\0",
            "BAD\0",
            "=no-name\0",
            "CLAUDE_CODE_EFFORT_LEVEL=\0",
            "ANTHROPIC.MODEL.DOTTED=fake\0"
        ]
        let data = Data(entries.joined().utf8)
        let parsed = ClaudeChildEnvironment.parseSnapshot(data)
        XCTAssertEqual(parsed, [
            "ANTHROPIC_MODEL": "fake-model",
            "ANTHROPIC_BASE_URL": "https://fake.invalid",
            "ANTHROPIC_AUTH_TOKEN": "fake-anthropic-test-only-000",
        ])
        XCTAssertNil(parsed["SECRET_NOT_ALLOWLIST"])
        XCTAssertNil(parsed["ANTHROPIC_FAKE_EXTRA"])
        XCTAssertNil(parsed["CLAUDE_CODE_EFFORT_LEVEL"], "空值条目拒绝")
        XCTAssertNil(parsed["ANTHROPIC.MODEL.DOTTED"], "非法名字拒绝")
    }

    func testEnvironmentNameValidationRejectsEmptyNULAndIllegalChars() {
        XCTAssertTrue(ClaudeChildEnvironment.isValidEnvironmentName("ANTHROPIC_MODEL"))
        XCTAssertTrue(ClaudeChildEnvironment.isValidEnvironmentName("CLAUDE_CODE_EFFORT_LEVEL"))
        XCTAssertTrue(ClaudeChildEnvironment.isValidEnvironmentName("A1_B2"))
        XCTAssertFalse(ClaudeChildEnvironment.isValidEnvironmentName(""))
        XCTAssertFalse(ClaudeChildEnvironment.isValidEnvironmentName("ANTHROPIC.MODEL"))
        XCTAssertFalse(ClaudeChildEnvironment.isValidEnvironmentName("ANTHROPIC MODEL"))
        XCTAssertFalse(ClaudeChildEnvironment.isValidEnvironmentName("A\u{0}B"))
    }

    // MARK: - 进程内缓存：最多一次 shell 快照（测试 seam 可 reset，只用假值）

    func testCachedShellSnapshotRunsOnceThenReusesWithoutShell() {
        ClaudeChildEnvironment.cache.reset()
        defer { ClaudeChildEnvironment.cache.reset() }
        var liveCalls = 0
        let live: ([String: String]) -> [String: String] = { _ in
            liveCalls += 1
            return ["ANTHROPIC_MODEL": "fake-cached-model"]
        }

        let first = ClaudeChildEnvironment.cachedShellSnapshot(environment: ["HOME": "/fake/home"], live: live)
        XCTAssertEqual(first, ["ANTHROPIC_MODEL": "fake-cached-model"])
        XCTAssertEqual(liveCalls, 1, "首次调用必须跑一次 live 快照")

        let second = ClaudeChildEnvironment.cachedShellSnapshot(environment: ["HOME": "/fake/home"], live: live)
        XCTAssertEqual(second, ["ANTHROPIC_MODEL": "fake-cached-model"])
        XCTAssertEqual(liveCalls, 1, "缓存已填充：第二次不得再启动 shell")
    }

    func testCachedShellSnapshotEmptyNotCachedAndBaseOverridesCache() {
        ClaudeChildEnvironment.cache.reset()
        defer { ClaudeChildEnvironment.cache.reset() }

        // 空结果不缓存：连续两次都会重试 live
        var emptyCalls = 0
        let emptyLive: ([String: String]) -> [String: String] = { _ in
            emptyCalls += 1
            return [:]
        }
        _ = ClaudeChildEnvironment.cachedShellSnapshot(environment: [:], live: emptyLive)
        _ = ClaudeChildEnvironment.cachedShellSnapshot(environment: [:], live: emptyLive)
        XCTAssertEqual(emptyCalls, 2, "空结果不得缓存，允许下次重试")

        // 缓存填充后：base 非空值覆盖缓存；resolve 路径不再启动 shell
        var calls = 0
        let live: ([String: String]) -> [String: String] = { _ in
            calls += 1
            return ["ANTHROPIC_MODEL": "fake-cached-model", "ANTHROPIC_BASE_URL": "https://cache.fake.invalid"]
        }
        _ = ClaudeChildEnvironment.cachedShellSnapshot(environment: [:], live: live)
        let resolved = ClaudeChildEnvironment.resolve(
            base: ["ANTHROPIC_MODEL": "base-model"],
            launchctlLookup: nil,
            shellSnapshot: { ClaudeChildEnvironment.cachedShellSnapshot(environment: $0, live: live) }
        )
        XCTAssertEqual(resolved["ANTHROPIC_MODEL"], "base-model", "base 非空值必须覆盖缓存")
        XCTAssertEqual(resolved["ANTHROPIC_BASE_URL"], "https://cache.fake.invalid", "缺失项由缓存补入")
        XCTAssertEqual(calls, 1, "缓存已填充：resolve 路径不得再启动 shell")
    }

    func testCacheStoresOnlyNonBlankAllowlistItems() {
        ClaudeChildEnvironment.cache.reset()
        defer { ClaudeChildEnvironment.cache.reset() }
        ClaudeChildEnvironment.cache.update([
            "ANTHROPIC_MODEL": "fake-model",
            "ANTHROPIC_BASE_URL": "",
            "CLAUDE_CODE_EFFORT_LEVEL": "   ",
        ])
        XCTAssertEqual(ClaudeChildEnvironment.cache.snapshot, ["ANTHROPIC_MODEL": "fake-model"])
        XCTAssertFalse(ClaudeChildEnvironment.cache.isEmpty)
    }

    /// fake executable 探针：只报告变量是否存在与注入的假模型名，绝不打印
    /// 任何真实值/secret。验证 Process.environment 显式携带 resolver 结果。
    func testChildReceivesResolvedAllowlistEnvironment() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        {
          if [ -n "$ANTHROPIC_MODEL" ]; then printf 'ANTHROPIC_MODEL=present:%s\\n' "$ANTHROPIC_MODEL"; else echo 'ANTHROPIC_MODEL=missing'; fi
          if [ -n "$ANTHROPIC_AUTH_TOKEN" ]; then echo 'ANTHROPIC_AUTH_TOKEN=present'; else echo 'ANTHROPIC_AUTH_TOKEN=missing'; fi
          if [ -n "$CLAUDE_CODE_EFFORT_LEVEL" ]; then echo 'CLAUDE_CODE_EFFORT_LEVEL=present'; else echo 'CLAUDE_CODE_EFFORT_LEVEL=missing'; fi
          if [ -n "$MONTAGE_FAKE_UNSET_VAR_XYZ" ]; then echo 'UNSET_VAR=present'; else echo 'UNSET_VAR=missing'; fi
        } > "$PWD/envprobe.txt"
        printf '%s' '{"type":"result","subtype":"success"}'
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        var client = makeClient(fake: fake, workspace: workspace)
        client.environmentBuilder = { base in
            var env = base
            env["ANTHROPIC_MODEL"] = "fake-model-name"
            env["ANTHROPIC_AUTH_TOKEN"] = "fake-anthropic-test-only-000"
            env["CLAUDE_CODE_EFFORT_LEVEL"] = "fake-effort"
            return env
        }

        _ = try await collect((try client.start(prompt: "x", montageContextJSON: validContext(workspace), resumeSessionID: nil)).events)
        let probe = try String(contentsOf: workspace.appendingPathComponent("envprobe.txt"), encoding: .utf8)
        XCTAssertTrue(probe.contains("ANTHROPIC_MODEL=present:fake-model-name"), "探针只报告假模型名：\(probe)")
        XCTAssertTrue(probe.contains("ANTHROPIC_AUTH_TOKEN=present"), "注入值必须到达 child 环境：\(probe)")
        XCTAssertTrue(probe.contains("CLAUDE_CODE_EFFORT_LEVEL=present"), "注入值必须到达 child 环境：\(probe)")
        XCTAssertTrue(probe.contains("UNSET_VAR=missing"), "未注入的变量必须缺失：\(probe)")
    }

    // MARK: - zsh 快照脚本与有界 resolver 进程回归（不执行真实 ~/.zshrc）

    /// shell argv 必须是固定结构：`-lic <脚本> -- <sorted allowlist 名称>`，
    /// 绝不携带任何 secret 值/用户 prompt/路径。
    func testShellSnapshotArgumentsAreFixedAllowlistOnlyNoSecretsNoPrompt() {
        let args = ClaudeChildEnvironment.shellSnapshotArguments()
        XCTAssertEqual(args.count, 2 + 1 + ClaudeChildEnvironment.allowlist.count)
        XCTAssertEqual(args[0], "-lic")
        XCTAssertEqual(args[1], ClaudeChildEnvironment.shellSnapshotScript)
        XCTAssertEqual(args[2], "--")
        XCTAssertEqual(Array(args[3...]), ClaudeChildEnvironment.allowlist.sorted())
        XCTAssertTrue(args.allSatisfy {
            !$0.contains("sk-ant") && !$0.contains("你好") && !$0.contains("/Users/")
        }, "argv 不得包含任何值/用户 prompt/路径：\(args)")

        let script = ClaudeChildEnvironment.shellSnapshotScript
        XCTAssertTrue(script.contains("${(P)name}"), "必须间接取值，不得输出完整环境")
        XCTAssertTrue(script.contains("$@"), "名称只能来自位置参数")
        XCTAssertFalse(script.contains("env -0"), "不得再使用 env -0 全量导出")
        XCTAssertFalse(script.contains("你好"), "脚本文本不得拼接用户 prompt")
        XCTAssertFalse(script.contains("sk-ant"), "脚本文本不得携带任何值")
    }

    /// 固定脚本端到端（`zsh -c`，不加载启动文件、不触碰真实 ~/.zshrc）：
    /// 只输出 allowlist 键，非 allowlist secrets 绝不进入输出/结果。
    func testShellSnapshotScriptOutputsOnlyAllowlistNames() throws {
        let environment: [String: String] = [
            "ANTHROPIC_MODEL": "fake-model",
            "ANTHROPIC_AUTH_TOKEN": "fake-anthropic-test-only-000",
            "ANTHROPIC_BASE_URL": "https://fake.invalid",
            "HOME": "/Users/fake",
            "PATH": "/usr/bin:/bin",
            "FAKE_SECRET_LEAK": "fake-secret-value",
        ]
        let output = ClaudeChildEnvironment.runBounded(
            executable: "/bin/zsh",
            arguments: ["-c", ClaudeChildEnvironment.shellSnapshotScript, "--"] + ClaudeChildEnvironment.allowlist.sorted(),
            environment: environment,
            timeout: 5,
            outputLimit: ClaudeChildEnvironment.shellOutputLimit
        )
        let snapshot = output.map(ClaudeChildEnvironment.parseSnapshot) ?? [:]
        XCTAssertEqual(snapshot, [
            "ANTHROPIC_MODEL": "fake-model",
            "ANTHROPIC_AUTH_TOKEN": "fake-anthropic-test-only-000",
            "ANTHROPIC_BASE_URL": "https://fake.invalid",
        ])
        XCTAssertNil(snapshot["FAKE_SECRET_LEAK"], "非 allowlist secrets 绝不输出")
        XCTAssertNil(snapshot["HOME"], "非 allowlist 值绝不输出")
    }

    /// fake executable 输出 > pipe buffer 且 > outputLimit：并发排空必须让
    /// 子进程顺利写完并退出，有界返回 nil（fail closed），无死锁、无孤儿。
    func testRunBoundedDrainsOverflowFailClosedNoDeadlockNoOrphan() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        echo $$ > "$1/drainchild.pid"
        i=0
        while [ $i -lt 2048 ]; do
          printf '0123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789\\n'
          i=$((i + 1))
        done
        exit 0
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let start = Date()
        let output = ClaudeChildEnvironment.runBounded(
            executable: fake.path,
            arguments: [workspace.path],
            environment: nil,
            timeout: 5,
            outputLimit: 16 * 1024
        )
        XCTAssertNil(output, "超过 outputLimit 必须 fail closed 返回 nil，而不是截断数据")
        XCTAssertLessThan(Date().timeIntervalSince(start), 4, "并发排空不得因 pipe buffer 写满而等到超时/死锁")

        let pidText = (try? String(contentsOf: workspace.appendingPathComponent("drainchild.pid"), encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0)
        let reaped = await waitForChildExit(pid: pid, timeout: 10)
        XCTAssertTrue(reaped, "有界 resolver 的子进程不得残留为孤儿")
    }

    /// fake 先输出合法 NUL allowlist 快照、随后挂住：超时 TERM→KILL 后必须
    /// fail closed 返回 nil（不得接受部分快照），全程有界、无孤儿。
    func testRunBoundedPartialOutputThenHangTimesOutFailsClosedNoOrphan() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        echo $$ > "$1/drainchild.pid"
        printf 'ANTHROPIC_MODEL=fake-model\\000ANTHROPIC_BASE_URL=https://fake.invalid\\000'
        exec sleep 30
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let start = Date()
        let output = ClaudeChildEnvironment.runBounded(
            executable: fake.path,
            arguments: [workspace.path],
            environment: nil,
            timeout: 1,
            outputLimit: 64 * 1024
        )
        XCTAssertNil(output, "先输出部分快照后挂住：超时被杀必须 fail closed，不得接受部分快照")
        XCTAssertLessThan(Date().timeIntervalSince(start), 6, "超时路径必须有界（timeout + TERM/KILL 宽限）")

        let pidText = (try? String(contentsOf: workspace.appendingPathComponent("drainchild.pid"), encoding: .utf8)) ?? ""
        let pid = pid_t(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        XCTAssertGreaterThan(pid, 0)
        let reaped = await waitForChildExit(pid: pid, timeout: 10)
        XCTAssertTrue(reaped, "超时后子进程必须被终止并回收，无孤儿")
    }

    /// fake 输出合法值后以非 0 退出：即使 stdout 无 overflow 也必须 fail
    /// closed（仅接受正常 exit 0）。
    func testRunBoundedNonzeroExitFailsClosed() throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf 'ANTHROPIC_MODEL=fake-model\\000'
        exit 7
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let output = ClaudeChildEnvironment.runBounded(
            executable: fake.path,
            arguments: [],
            environment: nil,
            timeout: 5,
            outputLimit: 64 * 1024
        )
        XCTAssertNil(output, "非 0 退出（即使输出合法值）必须 fail closed")
    }

    func testRunBoundedStderrOverflowAlsoFailsClosed() throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        i=0
        while [ $i -lt 2048 ]; do
          printf 'stderr-padding-012345678901234567890123456789012345678901234567890123456789012345678901234567890\\n' >&2
          i=$((i + 1))
        done
        printf 'small-stdout'
        exit 0
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let output = ClaudeChildEnvironment.runBounded(
            executable: fake.path,
            arguments: [],
            environment: nil,
            timeout: 5,
            outputLimit: 16 * 1024
        )
        XCTAssertNil(output, "stderr 超限同样 fail closed")
    }

    func testParserExtractsPhase18AMinimalResolveEvidenceBeforeUIPreviewTruncation() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu-p18a","name":"mcp__davinci-resolve-pro__timeline","input":{}}}}"#)
        let line = parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu-p18a","is_error":false,"content":"{\"id\":\"timeline-duplicate\",\"name\":\"Montage Duplicate\",\"start_frame\":0}"}]}}"#)
        guard case .event(.toolFinished(let activity)) = line else {
            return XCTFail("expected toolFinished")
        }
        XCTAssertEqual(activity.phase18AResolveEvidence?.timelineID, "timeline-duplicate")
        XCTAssertEqual(activity.phase18AResolveEvidence?.timelineName, "Montage Duplicate")
        XCTAssertNil(activity.phase18AResolveEvidence?.success)
        XCTAssertLessThanOrEqual(activity.detail.count, 301)

        _ = parse(#"{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu-bash","name":"Bash","input":{}}}}"#)
        let unrelated = parse(#"{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu-bash","is_error":false,"content":"{\"id\":\"must-not-project\",\"name\":\"x\"}"}]}}"#)
        guard case .event(.toolFinished(let unrelatedActivity)) = unrelated else {
            return XCTFail("expected unrelated toolFinished")
        }
        XCTAssertNil(unrelatedActivity.phase18AResolveEvidence)
    }

    func testParserExtractsBootstrapProjectionAndDirectResolveResultOnSeparateBoundaries() throws {
        let manifestSHA = String(repeating: "a", count: 64)
        let policy = Phase18AApprovalPolicy(
            humanApprovalRequired: true,
            ephemeralConfirmTokenRequiredAtExecution: true,
            confirmTokenPersisted: false,
            timelineVersioningRequired: true
        )
        let handoff = Phase18ABootstrapHandoff(
            schemaVersion: 1,
            kind: "phase18a_bootstrap_handoff",
            runID: "run-bootstrap-parser",
            manifestSHA256: manifestSHA,
            executionContext: "production",
            planID: "plan-bootstrap-parser",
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
            approvalPolicy: policy,
            requiresExplicitHumanConfirmation: true,
            liveExecutor: "davinci-resolve-pro"
        )
        let summary = RunSummary(
            runID: handoff.runID,
            mode: "create",
            productionProfile: "story_montage",
            executionContext: "production",
            currentStage: "phase18a",
            nextAction: Phase18AExecutionGuard.boundaryNextAction,
            truthStatus: "local_contract_pending",
            gaps: [],
            stages: [
                "phase18a": StageSummary(
                    status: "pending",
                    evidenceContext: "none",
                    gaps: [],
                    artifactKinds: [],
                    artifactSummaries: []
                )
            ],
            approvalHistory: [],
            checkpointCount: 0,
            manifestPath: nil,
            manifestSHA256: manifestSHA
        )
        func jsonObject<T: Encodable>(_ value: T) throws -> Any {
            try JSONSerialization.jsonObject(with: JSONEncoder().encode(value))
        }
        let envelope: [String: Any] = [
            "ok": true,
            "result": [
                "handoff": try jsonObject(handoff),
                "summary": try jsonObject(summary),
            ],
            "error": NSNull(),
        ]
        let envelopeText = String(
            decoding: try JSONSerialization.data(withJSONObject: envelope),
            as: UTF8.self
        )

        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu-bootstrap-handoff",
            name: ClaudeNDJSONStreamParser.phase18ABuildBootstrapHandoffToolName
        ))
        guard case .event(.toolFinished(let handoffActivity)) = parse(
            try makeUserLine(toolUseID: "toolu-bootstrap-handoff", content: envelopeText)
        ) else {
            return XCTFail("expected bootstrap handoff toolFinished")
        }
        XCTAssertEqual(
            handoffActivity.phase18ABootstrapHandoffProjection,
            Phase18ABootstrapHandoffProjection(
                runID: handoff.runID,
                manifestSHA256: manifestSHA,
                planID: handoff.planID
            )
        )
        XCTAssertNil(handoffActivity.directMCPResult)

        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu-bootstrap-media",
            name: Phase18ABootstrapExecutionGuard.serverPrefix + "media_pool"
        ))
        let longPath = "/media/" + String(repeating: "nested/", count: 60) + "source.mov"
        let directResult = """
        {"media_pool_id":"pool-1","clips":[{"id":"clip-1","name":"source.mov","file_path":"\(longPath)","fps":"30","frames":"600"}]}
        """
        guard case .event(.toolFinished(let directActivity)) = parse(
            try makeUserLine(toolUseID: "toolu-bootstrap-media", content: directResult)
        ) else {
            return XCTFail("expected direct Resolve toolFinished")
        }
        guard case .object(let directObject)? = directActivity.directMCPResult,
              case .array(let clips)? = directObject["clips"],
              case .object(let first)? = clips.first,
              case .string(let capturedPath)? = first["file_path"] else {
            return XCTFail("direct Resolve result must survive UI truncation")
        }
        XCTAssertEqual(capturedPath, longPath)
        XCTAssertTrue(directActivity.detail.hasSuffix("…"))
        XCTAssertLessThanOrEqual(directActivity.detail.count, 301)

        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu-bootstrap-failed",
            name: Phase18ABootstrapExecutionGuard.serverPrefix + "timeline"
        ))
        guard case .event(.toolFinished(let failedActivity)) = parse(
            try makeUserLine(
                toolUseID: "toolu-bootstrap-failed",
                content: #"{"id":"must-not-capture"}"#,
                isError: true
            )
        ) else {
            return XCTFail("expected failed direct Resolve toolFinished")
        }
        XCTAssertNil(failedActivity.directMCPResult)
    }

    func testParserPreservesAdvancedPhase18BResultsBeforeChatTruncation() throws {
        var toolNames: [String: String] = [:]
        let parse = { ClaudeNDJSONStreamParser.parseLine($0, runningToolNames: &toolNames) }
        let cases: [(id: String, name: String, content: String, key: String)] = [
            (
                "toolu-b2-drx",
                "mcp__davinci-resolve-advanced__drx",
                #"{"validated":true,"outputPath":"/tmp/look.drx","bytes":2048,"nodeCount":3,"nodes":[{"role":"technical"},{"role":"creative"},{"role":"hdr"}]}"#,
                "outputPath"
            ),
            (
                "toolu-delivery-qc",
                "mcp__davinci-resolve-advanced__deliverable",
                #"{"pass":true,"file":"/tmp/master-pq.mov","checks":{"transfer":"smpte2084","primaries":"bt2020"}}"#,
                "file"
            ),
        ]
        for fixture in cases {
            _ = parse(makeToolUseStartLine(toolUseID: fixture.id, name: fixture.name))
            guard case .event(.toolFinished(let activity)) = parse(
                try makeUserLine(toolUseID: fixture.id, content: fixture.content)
            ) else {
                return XCTFail("expected advanced Phase18B toolFinished")
            }
            guard case .object(let result)? = activity.directMCPResult,
                  result[fixture.key] != nil else {
                return XCTFail("advanced Phase18B object must reach the in-memory execution guard")
            }
        }

        _ = parse(makeToolUseStartLine(
            toolUseID: "toolu-unsupported-advanced",
            name: "mcp__davinci-resolve-advanced__unknown"
        ))
        guard case .event(.toolFinished(let unsupported)) = parse(
            try makeUserLine(toolUseID: "toolu-unsupported-advanced", content: #"{"pass":true}"#)
        ) else {
            return XCTFail("expected unsupported toolFinished")
        }
        XCTAssertNil(unsupported.directMCPResult)
    }

    func testBootstrapProjectionRejectsSummaryManifestMismatch() throws {
        let raw = """
        {"ok":true,"result":{"handoff":{"schema_version":1,"kind":"phase18a_bootstrap_handoff","run_id":"run-bootstrap-mismatch","manifest_sha256":"\(String(repeating: "a", count: 64))","execution_context":"production","plan_id":"plan-1","request_steps":[],"approval_policy":{"human_approval_required":true,"ephemeral_confirm_token_required_at_execution":true,"confirm_token_persisted":false,"timeline_versioning_required":true},"requires_explicit_human_confirmation":true,"live_executor":"davinci-resolve-pro"},"summary":{"run_id":"run-bootstrap-mismatch","mode":"create","production_profile":"story_montage","execution_context":"production","current_stage":"phase18a","next_action":"attach_phase18a_execution_artifacts","truth_status":"local_contract_pending","gaps":[],"stages":{"phase18a":{"status":"pending","evidence_context":"none","gaps":[],"artifact_kinds":[],"artifact_summaries":[]}},"approval_history":[],"checkpoint_count":0,"manifest_path":null,"manifest_sha256":"\(String(repeating: "b", count: 64))"}},"error":null}
        """
        XCTAssertNil(
            ClaudeNDJSONStreamParser.extractPhase18ABootstrapHandoffProjection(from: raw)
        )
    }

    /// 正常 NUL 快照输出：有界读取成功、解析只取 allowlist 键。
    func testRunBoundedParsesNormalNULSnapshot() throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/bin/sh
        printf 'ANTHROPIC_MODEL=fake-model\\000ANTHROPIC_BASE_URL=https://fake.invalid\\000HOME=/shell/home\\000'
        exit 0
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let output = ClaudeChildEnvironment.runBounded(
            executable: fake.path,
            arguments: [],
            environment: nil,
            timeout: 5,
            outputLimit: 64 * 1024
        )
        XCTAssertNotNil(output, "正常 exit 0 快照必须返回数据")
        let snapshot = output.map(ClaudeChildEnvironment.parseSnapshot) ?? [:]
        XCTAssertEqual(snapshot["ANTHROPIC_MODEL"], "fake-model")
        XCTAssertEqual(snapshot["ANTHROPIC_BASE_URL"], "https://fake.invalid")
        XCTAssertNil(snapshot["HOME"], "非 allowlist 值不得导入")
    }
}
