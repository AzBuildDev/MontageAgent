import XCTest
import Foundation
import Darwin
@testable import MontageAgent

/// Entirely offline: pure monotonic-clock cases and temporary Python children.
/// No provider, permission grants, MCP server or application is launched.
final class ClaudeRequestTimeoutTests: XCTestCase {
    private let policy = ClaudeRequestTimeoutPolicy(response: 10, tool: 60, completion: 5)

    private func tool(_ id: String, _ state: ClaudeToolActivityState = .running) -> ClaudeToolActivity {
        ClaudeToolActivity(id: id, name: "mcp__montage-engine__montage_capabilities", detail: "evidence", state: state)
    }

    func testDefaultAllowsExistingPermissionAndLongLocalToolBudgets() {
        let p = ClaudeRequestTimeoutPolicy.production
        XCTAssertEqual(p.response, 1800)
        XCTAssertGreaterThanOrEqual(p.tool, 540 + 4500 + p.response)
        var deadline = ClaudeRequestDeadline(policy: p, now: 0)
        deadline.observe(.toolStarted(tool("approval")), now: 1)
        XCTAssertFalse(deadline.isExpired(now: 1 + 540), "Waiting for permission must not expire")
        XCTAssertFalse(deadline.isExpired(now: 1 + 540 + 4500))
        XCTAssertTrue(deadline.isExpired(now: 1 + p.tool))
    }

    func testRealStreamingRenewsButNoiseAndDuplicatesDoNot() {
        var deadline = ClaudeRequestDeadline(policy: policy, now: 0)
        deadline.observe(.textDelta("progress"), now: 9)
        XCTAssertEqual(deadline.expiresAt, 19)
        for event in [ClaudeSessionEvent.sessionStarted(sessionID: "same"), .textDelta(""),
                      .retry(attempt: 100, maxAttempts: 200), .diagnostic("noise")] {
            deadline.observe(event, now: 18)
        }
        XCTAssertTrue(deadline.isExpired(now: 19))
        deadline = ClaudeRequestDeadline(policy: policy, now: 0)
        deadline.observe(.toolStarted(tool("a")), now: 1)
        deadline.observe(.toolStarted(tool("a")), now: 50)
        XCTAssertEqual(deadline.expiresAt, 61)
        deadline.observe(.toolFinished(tool("a", .succeeded)), now: 51)
        deadline.observe(.toolFinished(tool("a", .succeeded)), now: 60)
        deadline.observe(.toolStarted(tool("a")), now: 60)
        XCTAssertEqual(deadline.expiresAt, 61)
    }

    func testOtherOutstandingToolKeepsLongAllowanceAndTerminalCannotRenew() {
        var deadline = ClaudeRequestDeadline(policy: policy, now: 0)
        deadline.observe(.toolStarted(tool("a")), now: 1)
        deadline.observe(.toolStarted(tool("b")), now: 2)
        deadline.observe(.toolFinished(tool("a", .succeeded)), now: 3)
        XCTAssertEqual(deadline.expiresAt, 63)
        deadline.observe(.completed, now: 4)
        deadline.observe(.textDelta("late"), now: 8)
        deadline.observe(.completed, now: 8)
        XCTAssertEqual(deadline.expiresAt, 9)
    }

    private func fixture(_ body: String, warmup: Bool = false) throws -> (URL, URL) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("montage-timeout-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root.appendingPathComponent(".claude"), withIntermediateDirectories: true)
        try "{}".write(to: root.appendingPathComponent(".claude/montage-mcp.json"), atomically: true, encoding: .utf8)
        let executable = root.appendingPathComponent("fake-client")
        let script = "#!/usr/bin/env python3\nimport sys, time, json, signal, os\nif '--fixture-warmup' in sys.argv: sys.exit(0)\ndef trace(label):\n with open(__file__+'.trace', 'a') as f: f.write(json.dumps({'phase':label,'wall':time.time(),'pid':os.getpid()})+'\\n')\ntrace('child_started')\ndef emit(obj):\n trace('emit_'+obj.get('type','unknown'))\n print(json.dumps(obj), flush=True)\n" + body
        try script.write(to: executable, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: executable.path)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        if warmup {
            // Streaming cases test progress renewal, not first execution of a
            // newly written script. Warm this exact inode without its body.
            let process = Process()
            process.executableURL = executable
            process.arguments = ["--fixture-warmup"]
            process.standardInput = FileHandle.nullDevice
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            try process.run()
            let deadline = ContinuousClock.now.advanced(by: .seconds(5))
            while process.isRunning && ContinuousClock.now < deadline {
                Thread.sleep(forTimeInterval: 0.01)
            }
            if process.isRunning {
                kill(process.processIdentifier, SIGKILL)
                throw ClaudeSessionError.launchFailed("Temporary streaming fixture warmup did not finish")
            }
            guard process.terminationReason == .exit, process.terminationStatus == 0 else {
                throw ClaudeSessionError.launchFailed("Temporary streaming fixture warmup failed")
            }
        }
        return (root, executable)
    }

    private func persistent(_ root: URL, _ executable: URL, response: TimeInterval = 0.6,
                            tool: TimeInterval = 2) -> ClaudePersistentSessionClient {
        let client = ClaudePersistentSessionClient(configuration: .init(executablePath: executable.path,
            workspaceRoot: root.path), timeoutPolicy: .init(response: response, tool: tool, completion: response))
        client.environmentBuilder = { $0 }
        return client
    }

    private struct Result {
        var events: [ClaudeSessionEvent] = []
        var error: Error?
    }

    private func collect(_ stream: AsyncThrowingStream<ClaudeSessionEvent, Error>) async -> Result {
        var result = Result()
        do { for try await event in stream { result.events.append(event) } }
        catch { result.error = error }
        return result
    }

    // A separate deadline prevents a regression from hanging the test process.
    private func bound(_ handle: ClaudePersistentTurnHandle) -> Task<Void, Never> {
        Task { try? await Task.sleep(for: .seconds(5)); if !Task.isCancelled { handle.cancel() } }
    }

    func testPersistentSilentTurnTimesOutOnceAndNeverAcceptsLateSuccessOrReplays() async throws {
        let (root, executable) = try fixture("""
        sys.stdin.readline()
        emit({'type':'system', 'subtype':'init', 'session_id':'timeout'})
        emit({'type':'stream_event', 'event':{'type':'content_block_delta', 'delta':{'type':'text_delta','text':'partial'}}})
        # EOF from shutdown makes the late success race deterministic.
        sys.stdin.read()
        emit({'type':'result','subtype':'success'})
        """)
        // Allow child startup under the full suite's concurrent system load;
        // the post-start silence and EOF-triggered late result remain real.
        let client = persistent(root, executable, response: 2)
        try client.start()
        let handle = try client.sendTurn(prompt: "one attempt")
        let fallback = bound(handle)
        let result = await collect(handle.events)
        fallback.cancel()
        XCTAssertEqual(result.error as? ClaudePersistentSessionError, .timedOut)
        XCTAssertTrue(result.events.contains(.textDelta("partial")))
        XCTAssertFalse(result.events.contains(.completed))
        handle.cancel() // Duplicate callback must not change terminal failure.
        XCTAssertEqual(client.terminalFailure, .timedOut)
        XCTAssertThrowsError(try client.sendTurn(prompt: "no automatic reconnect")) {
            XCTAssertEqual($0 as? ClaudePersistentSessionError, .timedOut)
        }
        client.close()
    }

    func testPersistentSlowStreamingAndApprovalWaitDoNotTimeout() async throws {
        let (root, executable) = try fixture("""
        sys.stdin.readline()
        for i in range(5):
         emit({'type':'stream_event','event':{'type':'content_block_delta','delta':{'type':'text_delta','text':'progress'}}})
         time.sleep(0.15)
        emit({'type':'stream_event','event':{'type':'content_block_start','content_block':{'type':'tool_use','id':'pending','name':'fake'}}})
        time.sleep(0.9) # Simulated permission wait; no real approval is granted.
        emit({'type':'result','subtype':'success'})
        sys.stdin.read()
        """, warmup: true)
        let client = persistent(root, executable)
        defer { client.close() }
        let started = Date().timeIntervalSince1970
        try client.start()
        let handle = try client.sendTurn(prompt: "slow")
        let fallback = bound(handle)
        let result = await collect(handle.events)
        fallback.cancel()
        if result.error != nil { reportFixtureTrace(executable, started: started) }
        XCTAssertNil(result.error)
        XCTAssertEqual(result.events.filter { $0 == .textDelta("progress") }.count, 5)
        XCTAssertEqual(result.events.filter { $0 == .completed }.count, 1)
        // A completed turn's old deadline must not close an idle connection.
        try await Task.sleep(for: .seconds(0.8))
        XCTAssertFalse(client.isClosed)
        XCTAssertNil(client.terminalFailure)
    }

    func testCompletedHandleCannotCancelNextTurnAndReconnectIsExplicit() async throws {
        let (root, executable) = try fixture("""
        for line in sys.stdin:
         emit({'type':'system','subtype':'init','session_id':'same'})
         time.sleep(0.15)
         emit({'type':'result','subtype':'success'})
        """)
        let client = persistent(root, executable, response: 2)
        try client.start()
        let first = try client.sendTurn(prompt: "first")
        let firstResult = await collect(first.events)
        XCTAssertNil(firstResult.error)
        let second = try client.sendTurn(prompt: "second")
        first.cancel()
        first.cancel()
        let secondResult = await collect(second.events)
        XCTAssertNil(secondResult.error)
        XCTAssertTrue(secondResult.events.contains(.completed))
        client.close()
        let fresh = persistent(root, executable, response: 2)
        defer { fresh.close() }
        try fresh.start()
        let freshResult = await collect(try fresh.sendTurn(prompt: "explicit new connection").events)
        XCTAssertNil(freshResult.error)
        XCTAssertNil(fresh.configuration.resumeSessionID)
    }

    func testPersistentCancelWhileWaitingForApprovalFinishesCancelledNotTimedOut() async throws {
        let (root, executable) = try fixture("""
        sys.stdin.readline()
        emit({'type':'stream_event','event':{'type':'content_block_start','content_block':{'type':'tool_use','id':'pending','name':'fake'}}})
        sys.stdin.read()
        emit({'type':'result','subtype':'success'})
        """)
        let client = persistent(root, executable, response: 2)
        try client.start()
        let handle = try client.sendTurn(prompt: "wait")
        var result = Result()
        do {
            for try await event in handle.events {
                result.events.append(event)
                if case .toolStarted = event { handle.cancel(); handle.cancel() }
            }
        } catch { result.error = error }
        XCTAssertEqual(result.error as? ClaudePersistentSessionError, .cancelled)
        XCTAssertFalse(result.events.contains(.completed))
        XCTAssertTrue(client.isClosed)
        XCTAssertNil(client.terminalFailure)
    }

    private func single(_ root: URL, _ executable: URL, response: TimeInterval = 0.6) -> ClaudeSessionClient {
        var client = ClaudeSessionClient(configuration: .init(executablePath: executable.path, workspaceRoot: root.path))
        client.environmentBuilder = { $0 }
        client.timeoutPolicy = .init(response: response, tool: 2, completion: response)
        return client
    }

    private func context(_ root: URL) throws -> String {
        var state = MontageOrchestrationState.default
        state.setWorkspaceRoot(try XCTUnwrap(ClaudeSessionClient.canonicalPath(root.path)))
        return try MontageConversationContext(state: state).makeSystemContextJSON()
    }

    func testSingleTimeoutDoesNotBecomeSuccessWhenChildExitsZero() async throws {
        let (root, executable) = try fixture("""
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        emit({'type':'system','subtype':'init','session_id':'silent'})
        time.sleep(10)
        """)
        let client = single(root, executable)
        let handle = try client.start(prompt: "one", montageContextJSON: context(root), resumeSessionID: nil)
        let fallback = Task { try? await Task.sleep(for: .seconds(5)); if !Task.isCancelled { handle.cancel() } }
        let result = await collect(handle.events)
        fallback.cancel()
        XCTAssertEqual(result.error as? ClaudeSessionError, .timedOut)
        XCTAssertFalse(result.events.contains(.completed))
        handle.cancel()
    }

    func testSingleConflictingTerminalRecordsFailClosed() async throws {
        let (root, executable) = try fixture("""
        emit({'type':'result','subtype':'success'})
        emit({'type':'result','subtype':'error_during_execution','is_error':True,'result':'conflicting failure'})
        """)
        let handle = try single(root, executable, response: 2).start(prompt: "one", montageContextJSON: context(root), resumeSessionID: nil)
        let result = await collect(handle.events)
        guard case .processFailed = result.error as? ClaudeSessionError else {
            return XCTFail("Conflicting terminal must fail: \(String(describing: result.error))")
        }
        XCTAssertTrue(result.events.contains(.terminalError("conflicting failure")))
    }

    func testSingleSlowStreamIsReadBeforeEOFAndRenewsDeadline() async throws {
        let (root, executable) = try fixture("""
        for i in range(7):
         emit({'type':'stream_event','event':{'type':'content_block_delta','delta':{'type':'text_delta','text':'slow'}}})
         time.sleep(0.15)
        emit({'type':'result','subtype':'success'})
        """, warmup: true)
        let started = Date().timeIntervalSince1970
        let handle = try single(root, executable).start(prompt: "one", montageContextJSON: context(root), resumeSessionID: nil)
        let result = await collect(handle.events)
        if result.error != nil { reportFixtureTrace(executable, started: started) }
        XCTAssertNil(result.error)
        XCTAssertEqual(result.events.filter { $0 == .textDelta("slow") }.count, 7)
        XCTAssertEqual(result.events.filter { $0 == .completed }.count, 1)
    }

    private func reportFixtureTrace(_ executable: URL, started: TimeInterval) {
        let trace = (try? String(contentsOf: URL(fileURLWithPath: executable.path + ".trace"))) ?? "no child trace"
        print("fixture_timing start=\(started) end=\(Date().timeIntervalSince1970) trace=\(String(trace.prefix(2500)))")
    }

    func testStreamingProgressRemainsReadableWithSeveralIdleClients() async throws {
        let (idleRoot, idleExecutable) = try fixture("""
        emit({'type':'system','subtype':'init','session_id':'idle'})
        trace('idle_ready')
        time.sleep(6)
        """, warmup: true)
        let (root, executable) = try fixture("""
        for i in range(7):
         emit({'type':'stream_event','event':{'type':'content_block_delta','delta':{'type':'text_delta','text':'progress'}}})
         time.sleep(0.15)
        emit({'type':'result','subtype':'success'})
        """, warmup: true)
        var idleClients: [ClaudePersistentSessionClient] = []
        defer { idleClients.forEach { $0.close() } }
        // Each idle client owns stdout/stderr/exit workers. These must not
        // monopolize Swift's cooperative executor while another turn streams.
        let count = min(12, max(5, ProcessInfo.processInfo.activeProcessorCount / 3 + 2))
        for _ in 0..<count {
            let client = persistent(idleRoot, idleExecutable)
            idleClients.append(client)
            try client.start()
        }
        let readyDeadline = ContinuousClock.now.advanced(by: .seconds(2))
        var ready: [Int32: Double] = [:]
        repeat {
            let text = (try? String(contentsOfFile: idleExecutable.path + ".trace")) ?? ""
            for line in text.split(separator: "\n") {
                guard let value = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                      value["phase"] as? String == "idle_ready",
                      let pid = value["pid"] as? NSNumber, let wall = value["wall"] as? Double else { continue }
                ready[pid.int32Value] = wall
            }
            if ready.count == count { break }
            Thread.sleep(forTimeInterval: 0.01)
        } while ContinuousClock.now < readyDeadline
        XCTAssertEqual(ready.count, count, "all idle children must actually be running before the probe")
        guard ready.count == count else { return }
        for (pid, wall) in ready {
            XCTAssertEqual(kill(pid, 0), 0, "idle child must still be alive")
            XCTAssertLessThan(Date().timeIntervalSince1970 - wall, 4, "load must outlive streaming probe")
        }
        let started = Date().timeIntervalSince1970
        let handle = try single(root, executable).start(prompt: "one", montageContextJSON: context(root), resumeSessionID: nil)
        let result = await collect(handle.events)
        if result.error != nil { reportFixtureTrace(executable, started: started) }
        XCTAssertNil(result.error)
        XCTAssertEqual(result.events.filter { $0 == .textDelta("progress") }.count, 7)
        XCTAssertEqual(result.events.filter { $0 == .completed }.count, 1)
    }
    private final class TerminalProbe: @unchecked Sendable {
        private let lock = NSLock()
        private var countValue = 0
        private var errorValue: Error?
        private var deliveredValue = false
        func callback() { lock.lock(); countValue += 1; lock.unlock() }
        func delivered(_ error: Error?) { lock.lock(); errorValue = error; deliveredValue = true; lock.unlock() }
        var count: Int { lock.lock(); defer { lock.unlock() }; return countValue }
        var delivered: Bool { lock.lock(); defer { lock.unlock() }; return deliveredValue }
        var error: Error? { lock.lock(); defer { lock.unlock() }; return errorValue }
    }

    func testPersistentTimeoutRevokesExactlyOnceBeforeDeliveryAndCleanupOutsideClientLock() async throws {
        let (root, executable) = try fixture("""
        import os
        open('pid', 'w').write(str(os.getpid()))
        signal.signal(signal.SIGTERM, lambda *_: open('term-seen', 'w').close())
        sys.stdin.readline()
        emit({'type':'system','subtype':'init','session_id':'atomic'})
        sys.stdin.read()
        open('eof-seen', 'w').close()
        while True: time.sleep(0.01)
        """)
        let client = persistent(root, executable, response: 0.5)
        try client.start()
        let probe = TerminalProbe()
        let release = DispatchSemaphore(value: 0)
        defer { release.signal() }
        let entered = expectation(description: "terminal authority callback outside client lock")
        let delivered = expectation(description: "error delivered after revocation")
        let handle = try client.sendTurn(prompt: "one", willTerminate: {
            // Reentrant getters/cancel would deadlock if the callback ran with
            // the client lock held. A competing close must not begin cleanup.
            _ = client.sessionID
            client.cancel()
            probe.callback()
            entered.fulfill()
            _ = release.wait(timeout: .now() + 4)
        })
        Task {
            let result = await self.collect(handle.events)
            probe.delivered(result.error)
            delivered.fulfill()
        }
        await fulfillment(of: [entered], timeout: 2)
        XCTAssertEqual(probe.count, 1)
        XCTAssertFalse(probe.delivered, "No terminal stream delivery before authority revocation finishes")
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("eof-seen").path),
            "stdin must remain open until revocation finishes")
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent("term-seen").path))
        release.signal()
        await fulfillment(of: [delivered], timeout: 2)
        XCTAssertEqual(probe.error as? ClaudePersistentSessionError, .timedOut)
        handle.cancel()
        client.close()
        XCTAssertEqual(probe.count, 1, "watcher/reader/cancel must not invoke a terminal callback twice")
        // The process still ignores TERM; retire it explicitly after proving
        // cleanup ordering so test teardown cannot leave a temporary child.
        if let text = try? String(contentsOf: root.appendingPathComponent("pid"), encoding: .utf8),
           let pid = Int32(text) { kill(pid, SIGKILL) }
    }

    func testPersistentOldGenerationCancellationCannotInvokeNewTurnRevocation() async throws {
        let (root, executable) = try fixture("""
        for line in sys.stdin:
         text = json.loads(line)['message']['content'][0]['text']
         emit({'type':'system','subtype':'init','session_id':'generations'})
         if text == 'one': emit({'type':'result','subtype':'success'})
         else: time.sleep(10)
        """)
        let client = persistent(root, executable, response: 2)
        try client.start()
        let old = TerminalProbe(), current = TerminalProbe()
        let first = try client.sendTurn(prompt: "one", willTerminate: { old.callback() })
        let firstResult = await collect(first.events)
        XCTAssertNil(firstResult.error)
        let second = try client.sendTurn(prompt: "two", willTerminate: { current.callback() })
        first.cancel()
        XCTAssertEqual(old.count, 0, "successful generation must discard its callback")
        XCTAssertEqual(current.count, 0, "late old cancellation cannot revoke the new generation")
        let result = await collect(second.events)
        XCTAssertEqual(result.error as? ClaudePersistentSessionError, .timedOut)
        XCTAssertEqual(old.count, 0)
        XCTAssertEqual(current.count, 1)
        second.cancel()
        XCTAssertEqual(current.count, 1)
    }

    func testTerminalErrorCallbackCannotRestoreClientAfterConcurrentChildExit() async throws {
        let (root, executable) = try fixture("""
        import os, subprocess
        open('pid', 'w').write(str(os.getpid()))
        sys.stdin.readline()
        # Keep the stdout writer inherited by a descendant. Without this, the
        # reader EOF would mask a watcher that skipped exit during revocation.
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
        open('grandchild-pid', 'w').write(str(child.pid))
        emit({'type':'system','subtype':'init','session_id':'exit-during-revoke'})
        emit({'type':'result','subtype':'error_during_execution','is_error':True,'result':'failed'})
        """)
        defer {
            if let text = try? String(contentsOf: root.appendingPathComponent("grandchild-pid"), encoding: .utf8),
               let pid = Int32(text) { kill(pid, SIGKILL) }
        }
        let client = persistent(root, executable, response: 5)
        try client.start()
        let entered = expectation(description: "revoke before terminal error delivery")
        let release = DispatchSemaphore(value: 0)
        defer { release.signal() }
        let probe = TerminalProbe()
        let handle = try client.sendTurn(prompt: "one", willTerminate: {
            probe.callback()
            entered.fulfill()
            _ = release.wait(timeout: .now() + 5)
        })
        await fulfillment(of: [entered], timeout: 2)
        let pidText = try String(contentsOf: root.appendingPathComponent("pid"), encoding: .utf8)
        let pid = try XCTUnwrap(Int32(pidText.trimmingCharacters(in: .whitespacesAndNewlines)))
        // Keep revocation blocked beyond the watcher EOF grace, so it really
        // observes the process exit while the client is temporarily closing.
        for _ in 0..<100 where kill(pid, 0) == 0 { try await Task.sleep(for: .milliseconds(20)) }
        try await Task.sleep(for: .seconds(1.2))
        XCTAssertNotEqual(kill(pid, 0), 0, "child must have exited during the callback")
        release.signal()
        let result = await collect(handle.events)
        XCTAssertTrue(result.events.contains(.terminalError("failed")))
        for _ in 0..<100 where !client.isClosed { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertTrue(client.isClosed, "terminal callback must not resurrect the exited process")
        XCTAssertThrowsError(try client.sendTurn(prompt: "cannot-reuse"))
        XCTAssertEqual(probe.count, 1)
    }

}
