import XCTest
import Foundation
import Darwin
@testable import MontageAgent

/// ClaudePersistentSessionClient 长驻 streaming-input 会话内核回归：全部使用
/// 临时 fake executable（python3 shebang，由 Process.run 直接 exec，不经
/// shell），禁止真实 Claude/MCP。覆盖：两轮同进程（第一轮 result 后存活、
/// 第二轮事件不串第一轮）、上下文 binding 契约（同 workspace+同 context 复用
/// 同一进程；context/workspace 变化抛 requiresRestart，不静默沿用旧上下文）、
/// 权限模式闭集（默认 manual，无 bypass/acceptEdits/auto/plan 注入）、单
/// in-flight、cancel 明确关闭契约、EOF graceful close、hung child 有界终止
/// 无 orphan、大 stderr 有界/超限 fail-closed、不完整 JSON 半行 EOF、
/// session mismatch（含每轮同 ID init 允许并交付、无 active turn init 的
/// 合法/非法时序、nil↔非空绑定变化 fail closed）、迟到事件、结果缺失/非零
/// 退出、prompt/配置校验、user NDJSON 固定形状（含 parent_tool_use_id:null）。
final class ClaudePersistentSessionClientTests: XCTestCase {

    func testRequiredDirectoryRejectsIncompleteInitAndNeverDeliversCompletion() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: """
        #!/usr/bin/env python3
        import sys,json
        for line in sys.stdin:
            print(json.dumps({"type":"system","subtype":"init","tools":["Read"],"mcp_servers":[]}),flush=True)
            print(json.dumps({"type":"result","subtype":"success"}),flush=True)
        """)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = ClaudePersistentSessionClient(configuration: .init(executablePath:fake.path,
            workspaceRoot:workspace.path, requiresMCPReadiness:true))
        client.environmentBuilder = { $0 }
        defer { client.close() }
        try client.start()
        do {
            _ = try await collect((try client.sendTurn(prompt:"test")).events)
            XCTFail("incomplete directory completed a turn")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("MCP 工具目录尚未就绪"))
        }
        for _ in 0..<30 {
            if client.isClosed { break }
            try await Task.sleep(for:.milliseconds(100))
        }
        XCTAssertTrue(client.isClosed)
    }

    // MARK: - 工具

    private func makeFakeExecutable(script: String) throws -> (url: URL, workspace: URL) {
        let workspace = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-persistent-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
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

    private func makeClient(
        fake: URL,
        workspace: URL,
        permissionMode: ClaudePermissionMode = .manual,
        environment: (([String: String]) -> [String: String])? = nil
    ) -> ClaudePersistentSessionClient {
        let client = ClaudePersistentSessionClient(configuration: ClaudePersistentSessionConfiguration(
            executablePath: fake.path,
            workspaceRoot: workspace.path,
            permissionMode: permissionMode
        ))
        client.environmentBuilder = environment ?? { $0 }
        return client
    }

    private func canonical(_ path: String) -> String {
        path.withCString { realpath($0, nil) }.map { String(cString: $0) } ?? path
    }

    /// 用 B1 快照编码器生成真实合法的 montage context JSON（workspace 用
    /// canonical 路径，与客户端 realpath 后校验一致）。
    private func makeValidContextJSON(workspaceRoot: String, idea: String = "测试剪辑") throws -> String {
        let state = MontageOrchestrationState(
            workspaceRoot: canonical(workspaceRoot),
            mode: .create,
            profile: .storyMontage,
            targetDurationSeconds: 30,
            idea: idea,
            materialSource: .inventory(path: "/tmp/montage-media"),
            referenceVideoPath: "",
            runProjection: nil,
            engineHealth: .unknown
        )
        return try MontageContextSnapshot(state: state).makeSystemContextJSON()
    }

    private func validContext(_ workspace: URL, idea: String = "测试剪辑") -> String {
        (try? makeValidContextJSON(workspaceRoot: workspace.path, idea: idea)) ?? "{}"
    }

    private enum CollectOutcome {
        case events([ClaudeSessionEvent])
        case failure(Error)
        case timeout
    }

    /// 消费事件流（带超时，防死锁回归永久挂起；超时后测试应 close 客户端）。
    private func collect(_ stream: AsyncThrowingStream<ClaudeSessionEvent, Error>, timeout: TimeInterval = 10) async throws -> [ClaudeSessionEvent] {
        switch await raceCollect(stream, timeout: timeout) {
        case .events(let events): return events
        case .failure(let error): throw error
        case .timeout: throw CollectTimeoutError()
        }
    }

    private struct CollectTimeoutError: Error, LocalizedError {
        var errorDescription: String? { "collect 超时（疑似死锁）" }
    }

    private func raceCollect(
        _ stream: AsyncThrowingStream<ClaudeSessionEvent, Error>,
        timeout: TimeInterval
    ) async -> CollectOutcome {
        let consumer = Task {
            do {
                var events: [ClaudeSessionEvent] = []
                for try await event in stream { events.append(event) }
                return CollectOutcome.events(events)
            } catch {
                return .failure(error)
            }
        }
        let outcome = await withTaskGroup(of: CollectOutcome.self) { group in
            group.addTask { await consumer.value }
            group.addTask {
                try? await Task.sleep(for: .seconds(timeout))
                return .timeout
            }
            let first = await group.next() ?? .timeout
            group.cancelAll()
            return first
        }
        return outcome
    }

    private func waitForSessionID(_ client: ClaudePersistentSessionClient, _ expected: String, timeout: TimeInterval = 5) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if client.sessionID == expected { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return client.sessionID == expected
    }

    private func waitForClosed(_ client: ClaudePersistentSessionClient, timeout: TimeInterval = 8) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if client.isClosed { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return client.isClosed
    }


    private func expectSessionID(
        _ client: ClaudePersistentSessionClient,
        _ expected: String,
        timeout: TimeInterval = 5,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async {
        let ok = await waitForSessionID(client, expected, timeout: timeout)
        XCTAssertTrue(ok, "会话 ID 必须在 \(timeout)s 内绑定为 \(expected)", file: file, line: line)
    }

    private func expectClosed(
        _ client: ClaudePersistentSessionClient,
        timeout: TimeInterval = 8,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async {
        let ok = await waitForClosed(client, timeout: timeout)
        XCTAssertTrue(ok, "客户端必须在 \(timeout)s 内关闭", file: file, line: line)
    }

    private func waitForFile(_ url: URL, timeout: TimeInterval = 5) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: url.path) { return true }
            try? await Task.sleep(for: .milliseconds(20))
        }
        return FileManager.default.fileExists(atPath: url.path)
    }

    private func expectFile(
        _ url: URL,
        timeout: TimeInterval = 5,
        file: StaticString = #filePath,
        line: UInt = #line
    ) async {
        let ok = await waitForFile(url, timeout: timeout)
        XCTAssertTrue(ok, "必须出现标记文件 \(url.lastPathComponent)", file: file, line: line)
    }

    private func waitForChildExit(pid: pid_t, timeout: TimeInterval) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if kill(pid, 0) != 0 { return true }
            try? await Task.sleep(for: .milliseconds(50))
        }
        return kill(pid, 0) != 0
    }

    private func readChildPID(_ workspace: URL) -> pid_t {
        let text = (try? String(contentsOf: workspace.appendingPathComponent("child.pid"), encoding: .utf8)) ?? ""
        return pid_t(text.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    }

    private func assertChildAlive(_ workspace: URL, file: StaticString = #filePath, line: UInt = #line) {
        let pid = readChildPID(workspace)
        XCTAssertGreaterThan(pid, 0, "必须已写出 child.pid", file: file, line: line)
        XCTAssertEqual(kill(pid, 0), 0, "子进程必须存活（第一轮 result 后）", file: file, line: line)
    }

    private func assertChildDead(_ workspace: URL, timeout: TimeInterval = 10, file: StaticString = #filePath, line: UInt = #line) async {
        let pid = readChildPID(workspace)
        XCTAssertGreaterThan(pid, 0, "必须已写出 child.pid", file: file, line: line)
        let dead = await waitForChildExit(pid: pid, timeout: timeout)
        XCTAssertTrue(dead, "子进程必须被终止并 reap，无 orphan", file: file, line: line)
    }

    private func asPersistentError(_ error: Error) -> ClaudePersistentSessionError? {
        error as? ClaudePersistentSessionError
    }

    // MARK: - fake child 脚本

    /// 持久 echo：启动即 init；每个 user 行回显 text delta + result；EOF 退出 0。
    private static let echoChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-persist"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            text = json.loads(line)["message"]["content"][0]["text"]
        except Exception:
            continue
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "echo:" + text}}}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 固定标记：prompt "t1" → "turn1-only"，其余 → "turn2-only"。
    private static let markerChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-marker"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        text = json.loads(line)["message"]["content"][0]["text"]
        marker = "turn1-only" if text == "t1" else "turn2-only"
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": marker}}}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 挂起子进程：忽略 SIGTERM，永不退出。
    private static let hungChildScript = """
    #!/usr/bin/env python3
    import json, os, signal, sys, time
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-hung"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "部分"}}}) + "\\n")
        sys.stdout.flush()
        break
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.1)
    """

    /// 迟到事件：init 后等 user 行；result（turn1 终态）后 sleep，在无活动
    /// 轮次时再发 text delta（确定性：result 必在轮内交付后才发迟到事件）。
    private static let lateEventChildScript = """
    #!/usr/bin/env python3
    import json, os, sys, time
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-late"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
        time.sleep(0.8)
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "late"}}}) + "\\n")
        sys.stdout.flush()
        time.sleep(60)
    """

    /// session mismatch：启动 init sess-A；第二轮输入时再发 init sess-B。
    private static let mismatchChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-A"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        text = json.loads(line)["message"]["content"][0]["text"]
        if text == "second":
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-B"}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 每轮重发同 ID init（真实 Claude Code 每个 user 输入轮都会再发
    /// system/init，session_id 保持同一值）：启动 init sess-repeat；每轮先
    /// 同 ID init 再 result。
    private static let perTurnInitChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-repeat"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-repeat"}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 无活动轮次的同 ID init（合法）：t1 的 result 后等 1s（parent 已消化
    /// result、无活动轮）再发同 ID init，随后写 idle-init-sent 标记。
    private static let idleSameIDInitChildScript = """
    #!/usr/bin/env python3
    import json, os, sys, time
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-idle"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        text = json.loads(line)["message"]["content"][0]["text"]
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
        if text == "t1":
            time.sleep(1.0)
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-idle"}) + "\\n")
            sys.stdout.flush()
            with open(os.path.join(os.getcwd(), "idle-init-sent"), "w") as f:
                f.write("1")
    """

    /// 无活动轮次的不同 ID init（非法）：t1 的 result 后等 1s 再发
    /// sess-idleB init，随后写 idle-init-other-sent 标记。
    private static let idleDifferentIDInitChildScript = """
    #!/usr/bin/env python3
    import json, os, sys, time
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-idleA"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        text = json.loads(line)["message"]["content"][0]["text"]
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
        if text == "t1":
            time.sleep(1.0)
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-idleB"}) + "\\n")
            sys.stdout.flush()
            with open(os.path.join(os.getcwd(), "idle-init-other-sent"), "w") as f:
                f.write("1")
    """

    /// nil 会话 ID 绑定语义：首个 user 行（"same"）时发无 session_id 的
    /// init（建立 nil 绑定）；"change" 轮发 sess-X（nil→非空变化）。每轮
    /// init 后跟 result。无启动期 init（避免与 sendTurn 竞态）。
    private static let nilSessionIDChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        text = json.loads(line)["message"]["content"][0]["text"]
        if text == "change":
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-X"}) + "\\n")
        else:
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": None}) + "\\n")
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 半行 EOF：写半个 result 行（不完整 JSON）后退出 0。
    private static let halfLineChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-half"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write('{"type":"result","subtype":"succ')
        sys.stdout.flush()
        break
    """

    /// 结果缺失：delta 后直接退出 0（无 result）。
    private static let resultMissingChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-nor"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "部分"}}}) + "\\n")
        sys.stdout.flush()
        break
    """

    /// 非零退出：delta + stderr 后 exit 3（无 result）。
    private static let nonzeroExitChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-nz"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "部分"}}}) + "\\n")
        sys.stdout.flush()
        sys.stderr.write("boom detail 中文\\n")
        sys.exit(3)
    """

    /// 大 stderr（约 50KB，> macOS pipe 默认容量但 < 64KB 尾箱上限）：init
    /// → 收到 user 行后 stderr 洪泛 → delta → result → 保持存活（验证并发
    /// 排空无死锁且 turn 成功；超过 64KB 上限的 fail-closed 由 overflow
    /// 用例覆盖）。
    private static let largeStderrChildScript = """
    #!/usr/bin/env python3
    import json, os, sys, time
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-err"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        break
    for i in range(600):
        sys.stderr.write("stderr line %d 中文 padding padding padding padding padding padding padding padding padding\\n" % i)
        if i % 100 == 0:
            sys.stderr.flush()
    sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}}) + "\\n")
    sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
    sys.stdout.flush()
    time.sleep(60)
    """

    /// stderr 无限洪泛（无 result）：触发有界尾箱超限 fail closed。
    private static let stderrOverflowChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-of"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        break
    i = 0
    while True:
        sys.stderr.write("flood line %d padding padding padding padding padding padding padding\\n" % i)
        i += 1
        if i % 200 == 0:
            sys.stderr.flush()
    """

    /// argv 探针：cwd/envmark/args 以 NUL 分隔写入 probe.txt；init；每行 user
    /// 后 result（多轮同进程）；EOF 退出 0。
    private static let probeChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    parts = ["cwd=" + os.getcwd(), "envmark=" + os.environ.get("MONTAGE_PERSISTENT_TEST_MARKER", "missing")]
    for i, a in enumerate(sys.argv[1:]):
        parts.append("arg%d=%s" % (i, a))
    with open(os.path.join(os.getcwd(), "probe.txt"), "w") as f:
        f.write("\\0".join(parts))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-probe"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 慢轮次：delta 后 sleep 1.5s 再 result。
    private static let slowChildScript = """
    #!/usr/bin/env python3
    import json, os, sys, time
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-slow"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "slow"}}}) + "\\n")
        sys.stdout.flush()
        time.sleep(1.5)
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
    """

    /// 终态错误：每轮返回 result/subtype=error_during_execution（turn 失败，
    /// 进程协议仍完整）。
    private static let terminalErrorChildScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-terr"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "工具执行失败"}) + "\\n")
        sys.stdout.flush()
    """

    /// 意外退出：init + result（turn1 成功）后 stderr 噪音 + exit 3。
    private static let unexpectedExitAfterResultScript = """
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.path.join(os.getcwd(), "child.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-ue"}) + "\\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(json.dumps({"type": "result", "subtype": "success"}) + "\\n")
        sys.stdout.flush()
        break
    sys.stderr.write("late crash detail\\n")
    sys.exit(3)
    """

    // MARK: - 两轮同进程 / 第一轮 result 后存活

    func testTwoTurnsSameProcessAliveAfterFirstResult() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)

        try client.start(contextJSON: context)
        XCTAssertEqual(client.boundContextJSON, context)
        await expectSessionID(client, "sess-persist")

        let turn1 = try client.sendTurn(prompt: "第一轮", contextJSON: context)
        let events1 = try await collect(turn1.events)
        XCTAssertEqual(events1, [.textDelta("echo:第一轮"), .completed])

        XCTAssertFalse(client.isTurnInFlight, "第一轮 result 后必须无在途轮次")
        XCTAssertFalse(client.isClosed, "第一轮 result 后客户端必须存活")
        XCTAssertEqual(client.sessionID, "sess-persist", "会话 ID 必须稳定绑定")
        assertChildAlive(workspace)

        let turn2 = try client.sendTurn(prompt: "第二轮", contextJSON: context)
        let events2 = try await collect(turn2.events)
        XCTAssertEqual(events2, [.textDelta("echo:第二轮"), .completed])

        client.close()
        XCTAssertTrue(client.isClosed)
        XCTAssertNil(client.terminalFailure, "优雅关闭不得记录失败")
        await assertChildDead(workspace)
    }

    // MARK: - 第二轮事件不串第一轮

    func testSecondTurnEventsDoNotLeakIntoFirstTurnStream() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.markerChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-marker")

        let turn1 = try client.sendTurn(prompt: "t1", contextJSON: context)
        let events1 = try await collect(turn1.events)
        XCTAssertEqual(events1, [.textDelta("turn1-only"), .completed])
        XCTAssertFalse(events1.contains { event in
            if case .textDelta(let text) = event { return text.contains("turn2") }
            return false
        }, "第一轮流不得出现第二轮事件：\(events1)")

        let turn2 = try client.sendTurn(prompt: "t2", contextJSON: context)
        let events2 = try await collect(turn2.events)
        XCTAssertEqual(events2, [.textDelta("turn2-only"), .completed])
        XCTAssertFalse(events2.contains { event in
            if case .textDelta(let text) = event { return text.contains("turn1") }
            return false
        }, "第二轮流不得出现第一轮事件：\(events2)")

        client.close()
        await assertChildDead(workspace)
    }

    // MARK: - 上下文 binding 契约

    func testBindingChangeRequiresRestartAndOldBindingStillUsable() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let contextA = validContext(workspace, idea: "剪辑A")
        let contextB = validContext(workspace, idea: "剪辑B")
        XCTAssertNotEqual(contextA, contextB, "两个 context 必须不同")

        try client.start(contextJSON: contextA)
        await expectSessionID(client, "sess-persist")

        let events1 = try await collect((try client.sendTurn(prompt: "x", contextJSON: contextA)).events)
        XCTAssertEqual(events1.last, .completed)

        XCTAssertThrowsError(try client.sendTurn(prompt: "y", contextJSON: contextB)) { error in
            XCTAssertEqual(asPersistentError(error), .requiresRestart, "context 变化必须抛 requiresRestart")
        }
        XCTAssertFalse(client.isClosed, "binding 不匹配不得杀死仍绑定旧 context 的进程")

        let events2 = try await collect((try client.sendTurn(prompt: "z", contextJSON: contextA)).events)
        XCTAssertEqual(events2.last, .completed, "原 binding 必须仍可用")

        client.close()
        await assertChildDead(workspace)
    }

    func testNilBindingModeAndContextMismatchFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)

        try client.start(contextJSON: nil)
        XCTAssertNil(client.boundContextJSON, "无上下文模式必须显式绑定 nil")
        await expectSessionID(client, "sess-persist")

        let events = try await collect((try client.sendTurn(prompt: "无上下文", contextJSON: nil)).events)
        XCTAssertEqual(events.last, .completed)

        XCTAssertThrowsError(try client.sendTurn(prompt: "带上下文", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .requiresRestart, "nil→context 变化必须 fail closed")
        }

        client.close()
        await assertChildDead(workspace)
    }

    func testForeignWorkspaceContextFailsClosedRequiresRestart() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)

        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-persist")

        // 伪造其他 workspace 的 context（workspace_root 不匹配）。
        let foreign = try makeValidContextJSON(workspaceRoot: "/other/montage-ws")
        XCTAssertThrowsError(try client.sendTurn(prompt: "x", contextJSON: foreign)) { error in
            XCTAssertEqual(asPersistentError(error), .requiresRestart, "workspace binding 变化必须 fail closed")
        }

        client.close()
        await assertChildDead(workspace)
    }

    func testInvalidContextFailsClosedBeforeChildLaunch() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)

        XCTAssertThrowsError(try client.start(contextJSON: "not a json object")) { error in
            XCTAssertEqual(error as? MontageContextJSONValidationError, .notJSONObject)
        }
        XCTAssertFalse(client.isStarted, "非法 context 必须在启动子进程前拒绝")
        XCTAssertFalse(FileManager.default.fileExists(atPath: workspace.appendingPathComponent("probe.txt").path),
                       "非法 context 不得启动子进程")
    }

    // MARK: - 单 in-flight

    func testSingleInflightTurnRejected() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.slowChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-slow")

        let turn1 = try client.sendTurn(prompt: "x", contextJSON: context)
        XCTAssertTrue(client.isTurnInFlight)
        XCTAssertThrowsError(try client.sendTurn(prompt: "y", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .turnInFlight)
        }

        let events = try await collect(turn1.events)
        XCTAssertEqual(events.last, .completed)
        XCTAssertFalse(client.isTurnInFlight)

        client.close()
        await assertChildDead(workspace)
    }

    // MARK: - cancel 明确关闭契约 / hung child 有界终止

    func testCancelTurnClosesClientExplicitContractNoOrphan() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.hungChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-hung")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        var events: [ClaudeSessionEvent] = []
        let cancelTask = Task { handle.cancel() }
        do {
            for try await event in handle.events {
                events.append(event)
                if case .textDelta = event {
                    cancelTask.cancel()
                    handle.cancel()
                }
            }
            XCTFail("取消后事件流必须以 cancelled 结束")
        } catch let error as ClaudePersistentSessionError {
            XCTAssertEqual(error, .cancelled)
        } catch {
            XCTFail("期望 ClaudePersistentSessionError.cancelled，得到 \(error)")
        }
        await cancelTask.value

        XCTAssertTrue(client.isClosed, "cancel 必须关闭客户端（明确关闭契约）")
        XCTAssertThrowsError(try client.sendTurn(prompt: "后", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .closed, "cancel 后 sendTurn 必须抛 closed")
        }
        await assertChildDead(workspace)
    }

    func testHungChildBoundedTerminationNoOrphan() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.hungChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-hung")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        let start = Date()
        // 先等 delta 进入事件流（确定性证明轮次在途），再触发 close；消费
        // 带 12s 兜底超时，防止客户端缺陷导致永久挂起。
        let consumer = Task { () -> (sawDelta: Bool, thrown: Error?) in
            var sawDelta = false
            var thrown: Error?
            do {
                for try await event in handle.events {
                    if case .textDelta = event {
                        sawDelta = true
                        client.close()
                    }
                }
            } catch let caught {
                thrown = caught
            }
            return (sawDelta, thrown)
        }
        let (sawDelta, thrown) = await withTaskGroup(of: (Bool, Error?).self) { group in
            group.addTask { await consumer.value }
            group.addTask {
                try? await Task.sleep(for: .seconds(12))
                return (false, nil)
            }
            let first = await group.next() ?? (false, nil)
            group.cancelAll()
            return first
        }

        let elapsed = Date().timeIntervalSince(start)
        XCTAssertTrue(sawDelta, "必须观察到在途轮次的 delta")
        guard let error = thrown as? ClaudePersistentSessionError else {
            return XCTFail("关闭在途轮后事件流必须以 closed 结束：\(String(describing: thrown))")
        }
        XCTAssertEqual(error, .closed, "close 在途轮必须交付 closed")
        XCTAssertTrue(elapsed < 12, "hung child 终止必须有界（EOF 3s + TERM 2s + KILL 2s ≈ 7s），实际 \(elapsed)s")
        XCTAssertTrue(client.isClosed)
        await assertChildDead(workspace, timeout: 5)
    }

    // MARK: - EOF graceful close

    func testGracefulCloseEOFReapsChildExitZero() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-persist")

        let events = try await collect((try client.sendTurn(prompt: "x", contextJSON: context)).events)
        XCTAssertEqual(events.last, .completed)

        let start = Date()
        client.close()
        XCTAssertLessThan(Date().timeIntervalSince(start), 8, "优雅关闭必须快速（EOF 即退出）")

        XCTAssertTrue(client.isClosed)
        XCTAssertNil(client.terminalFailure, "优雅关闭不得记录失败")
        XCTAssertThrowsError(try client.sendTurn(prompt: "y", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .closed)
        }
        await assertChildDead(workspace)
    }

    // MARK: - 大 stderr 有界 / overflow fail closed

    func testLargeStderrBoundedNoDeadlockTurnSucceeds() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.largeStderrChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-err")

        let events = try await collect((try client.sendTurn(prompt: "x", contextJSON: context)).events, timeout: 10)
        XCTAssertEqual(events, [.textDelta("ok"), .completed], "大 stderr 不得阻塞成功路径")

        client.close()
        XCTAssertNil(client.terminalFailure)
        await assertChildDead(workspace)
    }

    func testStderrOverflowFailsClosedAndKillsChild() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.stderrOverflowChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-of")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        do {
            _ = try await collect(handle.events, timeout: 10)
            XCTFail("stderr overflow 必须 fail closed")
        } catch let error as ClaudePersistentSessionError {
            guard case .overflow = error else {
                return XCTFail("期望 .overflow，得到 \(error)")
            }
        } catch {
            XCTFail("期望 .overflow，得到 \(error)")
        }

        await expectClosed(client, timeout: 8)
        await assertChildDead(workspace)
    }

    // MARK: - 不完整 JSON / 半行 EOF

    func testIncompleteJSONHalfLineAtEOFFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.halfLineChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-half")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        do {
            let events = try await collect(handle.events, timeout: 10)
            XCTFail("半行不完整 JSON 必须 fail closed，得到正常结束：\(events)")
        } catch let error as ClaudePersistentSessionError {
            XCTAssertEqual(error, .resultMissing, "半行 EOF + 退出 0 未返回 result 必须 fail closed")
        } catch {
            XCTFail("期望 .resultMissing，得到 \(error)")
        }
        XCTAssertTrue(client.isClosed)
        await assertChildDead(workspace)
    }

    // MARK: - session mismatch

    func testSessionIDMismatchFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.mismatchChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-A")

        let events1 = try await collect((try client.sendTurn(prompt: "first", contextJSON: context)).events)
        XCTAssertEqual(events1.last, .completed)

        let handle2 = try client.sendTurn(prompt: "second", contextJSON: context)
        do {
            _ = try await collect(handle2.events, timeout: 10)
            XCTFail("session mismatch 必须 fail closed")
        } catch let error as ClaudePersistentSessionError {
            guard case .protocolViolation(let message) = error else {
                return XCTFail("期望 .protocolViolation，得到 \(error)")
            }
            XCTAssertTrue(message.contains("会话 ID 不稳定"), "消息必须说明会话 ID 不稳定：\(message)")
            XCTAssertTrue(message.contains("sess-A") && message.contains("sess-B"),
                          "消息必须携带已绑定与收到的 ID：\(message)")
        } catch {
            XCTFail("期望 .protocolViolation，得到 \(error)")
        }
        await expectClosed(client, timeout: 8)
        await assertChildDead(workspace)
    }

    /// 主审契约：真实 Claude Code 每轮都重发同 ID system/init。第二轮重复
    /// 同 ID init 必须成功，且当前轮必须收到 sessionStarted。
    func testSecondTurnRepeatedSameSessionIDInitSucceedsAndDelivers() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.perTurnInitChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-repeat")

        let events1 = try await collect((try client.sendTurn(prompt: "第一轮", contextJSON: context)).events)
        XCTAssertEqual(events1, [.sessionStarted(sessionID: "sess-repeat"), .completed],
                       "第一轮必须收到当前轮 sessionStarted 后 result")

        XCTAssertFalse(client.isClosed, "同 ID 重复 init 不得关闭客户端")
        XCTAssertEqual(client.sessionID, "sess-repeat")
        assertChildAlive(workspace)

        let events2 = try await collect((try client.sendTurn(prompt: "第二轮", contextJSON: context)).events)
        XCTAssertEqual(events2, [.sessionStarted(sessionID: "sess-repeat"), .completed],
                       "第二轮重复同 ID init 必须成功并交付当前轮 sessionStarted")
        XCTAssertEqual(client.sessionID, "sess-repeat", "会话 ID 必须稳定绑定")

        client.close()
        await assertChildDead(workspace)
    }

    /// 无 active turn 时收到同 ID init 是合法时序：不 fail，不串扰，进程可继续
    /// 下一轮（第二轮事件流不得出现被吞掉再转发的迟到 sessionStarted）。
    func testIdleSameSessionIDInitLegalClientStaysUsable() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.idleSameIDInitChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-idle")

        let events1 = try await collect((try client.sendTurn(prompt: "t1", contextJSON: context)).events)
        XCTAssertEqual(events1, [.completed])

        // 等 fake 在 result 之后（无 active turn 窗口）发出同 ID init 并落标记。
        await expectFile(workspace.appendingPathComponent("idle-init-sent"))
        // 等 parent 消化该 init（reader 50ms 轮询；0.3s 裕量足够且此时无在途轮）。
        try? await Task.sleep(for: .milliseconds(300))

        XCTAssertFalse(client.isClosed, "无 active turn 的同 ID init 必须合法（不 fail closed）")
        XCTAssertEqual(client.sessionID, "sess-idle")

        let events2 = try await collect((try client.sendTurn(prompt: "t2", contextJSON: context)).events)
        XCTAssertEqual(events2, [.completed], "idle init 不得串扰进入第二轮事件流")

        client.close()
        await assertChildDead(workspace)
    }

    /// 无 active turn 时收到不同 ID init 是非法时序：fail closed，客户端关闭，
    /// 子进程有界终止。
    func testIdleDifferentSessionIDInitFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.idleDifferentIDInitChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-idleA")

        let events1 = try await collect((try client.sendTurn(prompt: "t1", contextJSON: context)).events)
        XCTAssertEqual(events1, [.completed])

        await expectFile(workspace.appendingPathComponent("idle-init-other-sent"))
        await expectClosed(client, timeout: 8)

        guard case .protocolViolation(let message)? = client.terminalFailure else {
            return XCTFail("terminalFailure 必须记录 protocolViolation：\(String(describing: client.terminalFailure))")
        }
        XCTAssertTrue(message.contains("会话 ID 不稳定"), "消息必须说明会话 ID 不稳定：\(message)")
        XCTAssertTrue(message.contains("sess-idleA") && message.contains("sess-idleB"),
                      "消息必须携带已绑定与收到的 ID：\(message)")

        XCTAssertThrowsError(try client.sendTurn(prompt: "t2", contextJSON: context)) { error in
            guard case .protocolViolation = asPersistentError(error) else {
                return XCTFail("sendTurn 必须抛出记录的 protocolViolation，得到 \(error)")
            }
        }
        await assertChildDead(workspace)
    }

    /// nil 会话 ID 绑定语义：首个 init 无 session_id → 绑定 nil（当前轮内
    /// 交付）；后续同 nil init 合法；nil→非空变化 fail closed。
    func testSessionIDNilBindingNilRepeatAllowedNonNullChangeFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.nilSessionIDChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)

        // 首轮 init 无 session_id（启动期绑定 nil），同 nil init 在轮内交付。
        let events1 = try await collect((try client.sendTurn(prompt: "same", contextJSON: context)).events)
        XCTAssertEqual(events1, [.sessionStarted(sessionID: nil), .completed])
        XCTAssertNil(client.sessionID, "nil 绑定必须保持 nil")
        XCTAssertFalse(client.isClosed)

        // nil → 非空变化：fail closed。
        let handle2 = try client.sendTurn(prompt: "change", contextJSON: context)
        do {
            _ = try await collect(handle2.events, timeout: 10)
            XCTFail("nil→非空会话 ID 变化必须 fail closed")
        } catch let error as ClaudePersistentSessionError {
            guard case .protocolViolation(let message) = error else {
                return XCTFail("期望 .protocolViolation，得到 \(error)")
            }
            XCTAssertTrue(message.contains("<nil>") && message.contains("sess-X"),
                          "消息必须说明 nil 绑定变化：\(message)")
        } catch {
            XCTFail("期望 .protocolViolation，得到 \(error)")
        }
        await expectClosed(client, timeout: 8)
        await assertChildDead(workspace)
    }

    // MARK: - 迟到事件

    func testLateEventAfterResultFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.lateEventChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-late")

        let events = try await collect((try client.sendTurn(prompt: "x", contextJSON: context)).events)
        XCTAssertEqual(events, [.completed])

        await expectClosed(client, timeout: 8)
        guard case .protocolViolation(let message)? = client.terminalFailure else {
            return XCTFail("terminalFailure 必须记录 protocolViolation：\(String(describing: client.terminalFailure))")
        }
        XCTAssertTrue(message.contains("迟到事件"), "消息必须说明迟到事件：\(message)")

        XCTAssertThrowsError(try client.sendTurn(prompt: "y", contextJSON: context)) { error in
            guard case .protocolViolation = asPersistentError(error) else {
                return XCTFail("sendTurn 必须抛出记录的 protocolViolation，得到 \(error)")
            }
        }
        await assertChildDead(workspace)
    }

    // MARK: - 结果缺失 / 非零退出 / 意外退出

    func testResultMissingExitZeroFailsClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.resultMissingChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-nor")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        do {
            _ = try await collect(handle.events, timeout: 10)
            XCTFail("结果缺失必须 fail closed")
        } catch let error as ClaudePersistentSessionError {
            XCTAssertEqual(error, .resultMissing)
        } catch {
            XCTFail("期望 .resultMissing，得到 \(error)")
        }
        XCTAssertTrue(client.isClosed)
        await assertChildDead(workspace)
    }

    func testNonzeroExitWithoutResultFailsClosedWithStderrDetail() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.nonzeroExitChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-nz")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        do {
            _ = try await collect(handle.events, timeout: 10)
            XCTFail("非零退出必须 fail closed")
        } catch let error as ClaudePersistentSessionError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 .processFailed，得到 \(error)")
            }
            XCTAssertTrue(message.contains("退出码 3"), "必须携带退出码：\(message)")
            XCTAssertTrue(message.contains("boom detail 中文"), "必须携带 stderr 有界尾部：\(message)")
        } catch {
            XCTFail("期望 .processFailed，得到 \(error)")
        }
        XCTAssertTrue(client.isClosed)
        await assertChildDead(workspace)
    }

    func testUnexpectedExitAfterCompletedTurnClosesClient() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.unexpectedExitAfterResultScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-ue")

        let events = try await collect((try client.sendTurn(prompt: "x", contextJSON: context)).events)
        XCTAssertEqual(events.last, .completed, "第一轮本身必须成功")

        await expectClosed(client, timeout: 8)
        XCTAssertThrowsError(try client.sendTurn(prompt: "y", contextJSON: context)) { error in
            guard case .processFailed(let message) = asPersistentError(error) else {
                return XCTFail("期望 .processFailed，得到 \(error)")
            }
            XCTAssertTrue(message.contains("意外退出"), "必须说明意外退出：\(message)")
        }
        await assertChildDead(workspace)
    }

    // MARK: - 终态错误 result（turn fail closed，进程协议保持）

    func testTerminalErrorResultFailsTurnClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.terminalErrorChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace)
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-terr")

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        var events: [ClaudeSessionEvent] = []
        do {
            for try await event in handle.events { events.append(event) }
            XCTFail("终态错误必须让 turn 以错误结束")
        } catch let error as ClaudePersistentSessionError {
            guard case .processFailed(let message) = error else {
                return XCTFail("期望 .processFailed，得到 \(error)")
            }
            XCTAssertTrue(message.contains("Claude 报告错误"), "必须携带终态错误：\(message)")
        } catch {
            XCTFail("期望 .processFailed，得到 \(error)")
        }
        XCTAssertTrue(events.contains(.terminalError("工具执行失败")), "terminalError 必须作为事件投递：\(events)")

        client.close()
        XCTAssertTrue(client.isClosed)
        await assertChildDead(workspace)
    }

    // MARK: - prompt / 配置校验

    func testPromptValidationFailClosed() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let context = validContext(workspace)

        let idleClient = makeClient(fake: fake, workspace: workspace)
        XCTAssertThrowsError(try idleClient.sendTurn(prompt: "x", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .notStarted)
        }

        let client = makeClient(fake: fake, workspace: workspace)
        try client.start(contextJSON: context)
        await expectSessionID(client, "sess-persist")

        XCTAssertThrowsError(try client.sendTurn(prompt: "   ", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .emptyPrompt)
        }
        XCTAssertThrowsError(try client.sendTurn(prompt: "a\0b", contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .invalidPrompt)
        }
        let huge = String(repeating: "x", count: ClaudePersistentSessionClient.maxPromptBytes + 1)
        XCTAssertThrowsError(try client.sendTurn(prompt: huge, contextJSON: context)) { error in
            XCTAssertEqual(asPersistentError(error), .promptTooLarge(ClaudePersistentSessionClient.maxPromptBytes))
        }
        XCTAssertFalse(client.isClosed, "校验失败不得关闭客户端")

        client.close()
        await assertChildDead(workspace)
    }

    func testStartValidationFailClosed() throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.echoChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }

        let missingExecutable = makeClient(fake: URL(fileURLWithPath: "/nonexistent/claude"), workspace: workspace)
        XCTAssertThrowsError(try missingExecutable.start()) { error in
            XCTAssertEqual(asPersistentError(error), .invalidExecutable("/nonexistent/claude"))
        }

        let relativeClient = ClaudePersistentSessionClient(configuration: ClaudePersistentSessionConfiguration(
            executablePath: fake.path,
            workspaceRoot: "relative/workspace"
        ))
        relativeClient.environmentBuilder = { $0 }
        XCTAssertThrowsError(try relativeClient.start()) { error in
            XCTAssertEqual(asPersistentError(error), .invalidWorkspaceRoot("relative/workspace"))
        }

        // workspace 存在但缺 .claude/montage-mcp.json。
        let bareWorkspace = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-persistent-bare-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: bareWorkspace, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: bareWorkspace) }
        let fakeInBare = bareWorkspace.appendingPathComponent("fake_claude.sh")
        try Self.echoChildScript.write(to: fakeInBare, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeInBare.path)
        let missingMCP = ClaudePersistentSessionClient(configuration: ClaudePersistentSessionConfiguration(
            executablePath: fakeInBare.path,
            workspaceRoot: bareWorkspace.path
        ))
        missingMCP.environmentBuilder = { $0 }
        XCTAssertThrowsError(try missingMCP.start()) { error in
            XCTAssertEqual(asPersistentError(error), .invalidMCPConfig(mcpConfigPath(workspace: bareWorkspace)))
        }

        // 重复 start / 关闭后 start。
        let client = makeClient(fake: fake, workspace: workspace)
        try client.start()
        XCTAssertThrowsError(try client.start()) { error in
            XCTAssertEqual(asPersistentError(error), .alreadyStarted)
        }
        client.close()
        XCTAssertThrowsError(try client.start()) { error in
            XCTAssertEqual(asPersistentError(error), .closed)
        }
    }

    // MARK: - argv 固定形状 / 权限模式闭集

    func testSelectedProductionModelReplacesPlanningProviderBeforeStartingChild() async throws {
        let script = Self.probeChildScript.replacingOccurrences(of: "parts = [", with: """
        binding = json.loads(os.environ["MONTAGE_PRODUCTION_MODEL"])
        assert binding["model"] == "studio-vision"
        assert binding["base_url"] == os.environ["ANTHROPIC_BASE_URL"]
        assert os.environ["ANTHROPIC_API_KEY"] == "fixture-selected-key"
        assert "ANTHROPIC_AUTH_TOKEN" not in os.environ
        assert "MONTAGE_PRODUCTION_MODEL_KEY" not in os.environ
        with open(sys.argv[sys.argv.index("--mcp-config") + 1]) as config:
            engine_env = json.load(config)["mcpServers"]["montage-engine"]["env"]
        assert json.loads(engine_env["MONTAGE_PRODUCTION_MODEL"]) == binding
        assert "MONTAGE_PRODUCTION_MODEL_KEY" not in engine_env
        parts = [
        """)
        let (fake, workspace) = try makeFakeExecutable(script: script)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let profile = try ProductionModelProfile(name: "Studio", baseURL: "https://studio.example.test/anthropic",
                                                 model: "studio-vision")
        let settings = workspace.appendingPathComponent("private-settings")
        try FileManager.default.createDirectory(at: settings, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        let settingsFile = settings.appendingPathComponent("settings.json")
        try "{}".write(to: settingsFile, atomically: true, encoding: .utf8)
        try #"{"mcpServers":{"montage-engine":{"type":"stdio","command":"fixture"}}}"#
            .write(to: URL(fileURLWithPath: mcpConfigPath(workspace: workspace)), atomically: true, encoding: .utf8)
        let client = ClaudePersistentSessionClient(configuration: ClaudePersistentSessionConfiguration(
            executablePath: fake.path, workspaceRoot: workspace.path, settingsPath: settingsFile.path,
            productionModel: profile.binding))
        defer { client.close() }
        client.environmentBuilder = { base in
            base.merging(["ANTHROPIC_AUTH_TOKEN": "fixture-legacy-token",
                          "ANTHROPIC_BASE_URL": "https://legacy.example.test"]) { _, new in new }
        }
        client.productionModelEnvironment = { binding in
            let bytes = try JSONEncoder().encode(binding)
            return ["MONTAGE_PRODUCTION_MODEL": String(decoding: bytes, as: UTF8.self),
                    "MONTAGE_PRODUCTION_MODEL_KEY": "fixture-selected-key"]
        }
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        let started = await waitForSessionID(client, "sess-probe")
        XCTAssertTrue(started)
        let turn = try client.sendTurn(prompt: "做一条短片", contextJSON: context)
        let events = try await collect(turn.events)
        XCTAssertEqual(events, [.completed])
        let data = try Data(contentsOf: workspace.appendingPathComponent("probe.txt"))
        let args = data.split(separator: 0x00).map { String(decoding: $0, as: UTF8.self) }
        XCTAssertTrue(args.contains("arg10="))
        XCTAssertTrue(args[args.count - 2].hasSuffix("=--model"))
        XCTAssertTrue(args.last?.hasSuffix("=studio-vision") == true)
    }

    func testArgvFixedShapeManualDefaultNoForbiddenValues() async throws {
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace, environment: { base in
            var env = base
            env["MONTAGE_PERSISTENT_TEST_MARKER"] = "set"
            return env
        })
        let context = validContext(workspace)
        try client.start(contextJSON: context)
        let bound = await waitForSessionID(client, "sess-probe")
        XCTAssertTrue(bound)

        let handle = try client.sendTurn(prompt: "x", contextJSON: context)
        let events = try await collect(handle.events)
        XCTAssertEqual(events, [.completed])

        let data = try Data(contentsOf: workspace.appendingPathComponent("probe.txt"))
        let parts = data.split(separator: 0x00).compactMap { String(data: $0, encoding: .utf8) }
        XCTAssertGreaterThanOrEqual(parts.count, 3, "probe 至少包含 cwd/envmark/args")
        XCTAssertEqual(parts[1], "envmark=set", "测试注入的环境必须到达子进程")

        let args = Array(parts.dropFirst(2))
        let realMCP = mcpConfigPath(workspace: workspace).withCString { realpath($0, nil) }
            .map { String(cString: $0) } ?? mcpConfigPath(workspace: workspace)
        // 固定前缀（0..<18）必须精确：base + 权限闭集 + MCP + 内置工具限制；arg18 是唯一
        // 动态项（validated system binding），必须作为独立 argv（绝不经
        // shell、绝不并入其他参数）。
        XCTAssertEqual(args.count, 19, "argv 固定形状必须恰好 19 项：\(args)")
        XCTAssertEqual(Array(args.prefix(18)), [
            "arg0=-p",
            "arg1=--input-format",
            "arg2=stream-json",
            "arg3=--output-format",
            "arg4=stream-json",
            "arg5=--verbose",
            "arg6=--include-partial-messages",
            "arg7=--permission-mode",
            "arg8=manual",
            "arg9=--setting-sources",
            "arg10=project,local",
            "arg11=--mcp-config",
            "arg12=\(realMCP)",
            "arg13=--strict-mcp-config",
            "arg14=--tools",
            "arg15=",
            "arg16=--disable-slash-commands",
            "arg17=--append-system-prompt",
        ])
        XCTAssertTrue(args[18].hasPrefix("arg18="), "system binding 必须是独立 argv")
        let instruction = String(args[18].dropFirst("arg18=".count))
        XCTAssertTrue(instruction.contains(canonical(workspace.path)), "binding 必须引用 canonical workspace")
        XCTAssertTrue(instruction.contains(context), "binding 必须携带当轮完整 context JSON")
        XCTAssertTrue(instruction.contains(ClaudeSessionClient.montageContextDelimiterStart))
        XCTAssertTrue(instruction.contains(ClaudeSessionClient.montageContextDelimiterEnd))
        XCTAssertTrue(instruction.lowercased().contains("never bypass"))

        let flagPortion = args[0..<18].joined(separator: " ")
        for forbidden in ["bypassPermissions", "acceptEdits", "auto", "plan"] {
            XCTAssertFalse(flagPortion.contains(forbidden), "权限闭集不得注入 \(forbidden)：\(flagPortion)")
        }

        client.close()
        XCTAssertTrue(client.isClosed)
        await assertChildDead(workspace)
    }

    func testPermissionModeClosedSetAndDontAskVariant() async throws {
        // 闭集：只允许 manual / dontAsk。
        XCTAssertEqual(Set(ClaudePermissionMode.allCases.map(\.rawValue)), Set(["manual", "dontAsk"]))
        for forbidden in ["bypassPermissions", "acceptEdits", "auto", "plan"] {
            XCTAssertFalse(ClaudePermissionMode.allCases.contains { $0.rawValue == forbidden },
                           "闭集不得包含 \(forbidden)")
        }

        // 静态 argv 构造：两种允许值均不得注入禁止值；dontAsk 可显式选择。
        for mode in ClaudePermissionMode.allCases {
            let args = ClaudePersistentSessionClient.arguments(
                permissionMode: mode,
                mcpConfigPath: "/w/.claude/montage-mcp.json",
                systemInstruction: nil
            )
            XCTAssertTrue(args.contains("--permission-mode"))
            XCTAssertEqual(args[args.firstIndex(of: "--permission-mode")! + 1], mode.rawValue)
            let joined = args.joined(separator: " ")
            for forbidden in ["bypassPermissions", "acceptEdits", "auto", "plan"] {
                XCTAssertFalse(joined.contains(forbidden), "\(mode) 不得注入 \(forbidden)：\(joined)")
            }
        }

        // 进程级验证 dontAsk 变体。
        let (fake, workspace) = try makeFakeExecutable(script: Self.probeChildScript)
        defer { try? FileManager.default.removeItem(at: workspace) }
        let client = makeClient(fake: fake, workspace: workspace, permissionMode: .dontAsk)
        try client.start()
        let bound = await waitForSessionID(client, "sess-probe")
        XCTAssertTrue(bound)
        let data = try Data(contentsOf: workspace.appendingPathComponent("probe.txt"))
        let parts = data.split(separator: 0x00).compactMap { String(data: $0, encoding: .utf8) }
        let args = Array(parts.dropFirst(2))
        XCTAssertTrue(args.contains("arg8=dontAsk"), "dontAsk 变体必须生效：\(args)")
        XCTAssertFalse(args.joined(separator: " ").contains("manual"), "dontAsk 变体不得含 manual：\(args)")
        client.close()
        await assertChildDead(workspace)
    }

    func testRuntimeSettingsAndResumeAreSeparateFixedArguments() throws {
        let args = ClaudePersistentSessionClient.arguments(
            permissionMode: .manual,
            mcpConfigPath: "/workspace/.claude/montage-mcp.json",
            settingsPath: "/tmp/montage/settings.json",
            resumeSessionID: "session-123",
            systemInstruction: "context"
        )
        XCTAssertEqual(Array(args.suffix(6)), [
            "--settings", "/tmp/montage/settings.json",
            "--resume", "session-123",
            "--append-system-prompt", "context",
        ])
        XCTAssertFalse(args.contains(where: { $0.contains("Bearer ") }),
                       "token 只在临时 settings 文件内，不进入 argv")
    }

    // MARK: - 静态 user NDJSON 构造

    func testUserMessageJSONStructureAndEscaping() throws {
        let prompt = "第一行\n带\"引号\"和\\反斜杠\t制表"
        let line = ClaudePersistentSessionClient.userMessageJSON(prompt: prompt)
        // 固定形状：顶层必须精确含 parent_tool_use_id:null（真实探针成功输入
        // 行的形状，不依赖 CLI 宽松接受缺字段）。
        XCTAssertTrue(line.contains("\"parent_tool_use_id\":null"),
                      "user NDJSON 固定形状必须精确含 parent_tool_use_id:null：\(line)")
        let data = try XCTUnwrap(line.data(using: .utf8))
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(object["type"] as? String, "user")
        let message = try XCTUnwrap(object["message"] as? [String: Any])
        XCTAssertEqual(message["role"] as? String, "user")
        let content = try XCTUnwrap(message["content"] as? [[String: Any]])
        XCTAssertEqual(content.count, 1)
        XCTAssertEqual(content[0]["type"] as? String, "text")
        XCTAssertEqual(content[0]["text"] as? String, prompt, "prompt 必须原样往返（换行/引号/反斜杠/制表）")
        XCTAssertTrue(object.keys.contains("parent_tool_use_id"), "顶层必须包含 parent_tool_use_id 键")
        XCTAssertTrue(object["parent_tool_use_id"] is NSNull, "parent_tool_use_id 必须为 null")
        XCTAssertTrue(line.hasSuffix("\n"), "NDJSON 记录必须以换行结尾（缺换行会让子进程 readline 永久等待）")
        let newlineStripped = line.dropLast()
        let reparse = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(String(newlineStripped).utf8)) as? [String: Any])
        XCTAssertEqual(Set(reparse.keys), Set(["type", "message", "parent_tool_use_id"]),
                       "顶层键必须精确固定，不得混入多余字段：\(reparse.keys)")
    }
}
