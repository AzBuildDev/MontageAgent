import XCTest
import Foundation
import Darwin
@testable import MontageAgent

final class LocalVisionJobClientTests: XCTestCase {
    private struct Fixture {
        let directory: URL
        let worker: URL
        let client: LocalVisionJobClient
    }

    private struct CollectionTimeout: Error {}

    private enum CollectionResult {
        case events([LocalVisionJobEvent])
        case failure(Error)
        case timeout
    }

    private func makeFixture(script: String, name: String = "worker.py") throws -> Fixture {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("montage-local-vision-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let worker = directory.appendingPathComponent(name)
        try script.write(to: worker, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: worker.path)

        let pythonCandidates = ["/opt/homebrew/bin/python3", "/usr/bin/python3"]
        guard let python = pythonCandidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) else {
            throw XCTSkip("没有可用的 Python 3 可执行文件")
        }
        let configuration = LocalVisionJobClientConfiguration(
            pythonExecutablePath: python,
            workerScriptPath: worker.path,
            workingDirectoryPath: directory.path
        )
        return Fixture(
            directory: directory,
            worker: worker,
            client: LocalVisionJobClient(configuration: configuration)
        )
    }

    private func makePlan(jobID: String = "job-test") -> LocalVisionJobPlan {
        LocalVisionJobPlan(object: [
            "job_id": .string(jobID),
            "purpose": .string("test-local-vision"),
            "prompt": .string("fixture prompt is never logged"),
            "items": .array([
                .object(["item_id": .string("shot-1")]),
                .object(["item_id": .string("shot-2")]),
            ]),
        ])
    }

    private func collect(
        _ handle: LocalVisionJobHandle,
        timeout: TimeInterval = 12
    ) async throws -> [LocalVisionJobEvent] {
        let collector = Task { () -> CollectionResult in
            do {
                var events: [LocalVisionJobEvent] = []
                for try await event in handle.events {
                    events.append(event)
                }
                return .events(events)
            } catch {
                return .failure(error)
            }
        }

        let outcome = await withTaskGroup(of: CollectionResult.self) { group in
            group.addTask { await collector.value }
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(timeout * 1_000_000_000))
                return .timeout
            }
            let first = await group.next() ?? .timeout
            group.cancelAll()
            return first
        }

        switch outcome {
        case .events(let events):
            return events
        case .failure(let error):
            throw error
        case .timeout:
            handle.cancel()
            collector.cancel()
            throw CollectionTimeout()
        }
    }

    private func waitForFile(_ url: URL, timeout: TimeInterval = 5) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: url.path) { return true }
            try? await Task.sleep(nanoseconds: 20_000_000)
        }
        return FileManager.default.fileExists(atPath: url.path)
    }

    private func waitForChildExit(pid: pid_t, timeout: TimeInterval = 8) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if kill(pid, 0) != 0 { return true }
            try? await Task.sleep(nanoseconds: 50_000_000)
        }
        return kill(pid, 0) != 0
    }

    private func childPID(in directory: URL) -> pid_t {
        let url = directory.appendingPathComponent("child.pid")
        let text = (try? String(contentsOf: url, encoding: .utf8)) ?? ""
        return pid_t(text.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    }

    func testSuccessProgressAndClosedSingleJSONPlan() async throws {
        let fixture = try makeFixture(
            script: #"""
            import json, os, sys, time

            raw = sys.stdin.buffer.read()
            if raw.count == 0 or raw.count(b"\n") != 1:
                sys.exit(41)
            plan = json.loads(raw.decode("utf-8"))
            if len(sys.argv) != 1 or os.path.realpath(sys.argv[0]) != os.path.realpath(__file__):
                sys.exit(42)
            events = [
                {"type": "ready", "job_id": plan["job_id"], "model": "fixture", "batch_count": 1, "total_items": 2},
                {"type": "batch_started", "batch_index": 0, "batch_count": 1, "item_count": 2},
                {"type": "item_completed", "item_index": 0, "item_id": "shot-1", "completed_items": 1, "total_items": 2},
                {"type": "review_started", "review_kind": "帧批"},
                {"type": "item_completed", "item_index": 1, "item_id": "shot-2", "completed_items": 2, "total_items": 2},
                {"type": "completed", "completed_items": 2, "total_items": 2, "result_path": "fixture-result.json"},
            ]
            for event in events:
                line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
                if event["type"] == "review_started":
                    split = line.index("帧".encode("utf-8")) + 1
                    sys.stdout.buffer.write(line[:split])
                    sys.stdout.flush()
                    time.sleep(0.02)
                    sys.stdout.buffer.write(line[split:])
                else:
                    sys.stdout.buffer.write(line)
                sys.stdout.flush()
            """#,
            name: "worker ; direct argv.py"
        )
        defer { try? FileManager.default.removeItem(at: fixture.directory) }

        let events = try await collect(try fixture.client.start(plan: makePlan()))
        XCTAssertEqual(events.map(\.kind), [
            .ready, .batchStarted, .itemCompleted, .reviewStarted, .itemCompleted, .completed,
        ])
        XCTAssertEqual(events.first?.jobID, "job-test")
        XCTAssertEqual(events[2].itemID, "shot-1")
        XCTAssertEqual(events[3].reviewKind, "帧批")
        XCTAssertEqual(events.last?.resultPath, "fixture-result.json")
        XCTAssertEqual(events.filter(\.isTerminal).count, 1)
    }

    func testMalformedEventFailsStreamAndTerminatesWorker() async throws {
        let fixture = try makeFixture(script: #"""
            import json, sys
            sys.stdin.buffer.read()
            sys.stdout.write(json.dumps({"type": "ready", "job_id": "job-test", "model": "fixture", "batch_count": 1, "total_items": 2}) + "\n")
            sys.stdout.write("this is not ndjson\n")
            sys.stdout.flush()
            """#, name: "malformed-worker.py")
        defer { try? FileManager.default.removeItem(at: fixture.directory) }

        let handle = try fixture.client.start(plan: makePlan())
        do {
            _ = try await collect(handle)
            XCTFail("malformed event 必须失败")
        } catch let error as LocalVisionJobClientError {
            XCTAssertEqual(error, .malformedEvent)
        }
    }

    func testUnknownAndNestedEventFieldsFailClosed() async throws {
        let cases = [
            #"{"type":"ready","job_id":"job-test","model":"fixture","batch_count":1,"total_items":2,"unexpected":{"nested":true}}"#,
            #"{"type":"item_completed","item_index":0,"item_id":{"nested":"shot-1"},"completed_items":1,"total_items":2}"#,
        ]
        for (index, event) in cases.enumerated() {
            let fixture = try makeFixture(script: """
                import sys
                sys.stdin.buffer.read()
                sys.stdout.write(\(String(reflecting: event + "\n")))
                sys.stdout.flush()
                """, name: "closed-event-\(index).py")
            defer { try? FileManager.default.removeItem(at: fixture.directory) }
            do {
                _ = try await collect(try fixture.client.start(plan: makePlan()))
                XCTFail("未知或嵌套字段必须失败")
            } catch let error as LocalVisionJobClientError {
                XCTAssertTrue(error == .protocolViolation || error == .malformedEvent)
            }
        }
    }

    func testFailedAndCancelledWorkerTerminalEventsAreTyped() async throws {
        let cases: [(script: String, kind: LocalVisionJobEvent.Kind)] = [
            (
                #"""
                import sys
                sys.stdin.buffer.read()
                sys.stdout.write('{"type":"failed","code":"worker_error","message":"safe failure"}\n')
                sys.stdout.flush()
                """#,
                .failed
            ),
            (
                #"""
                import sys
                sys.stdin.buffer.read()
                sys.stdout.write('{"type":"cancelled"}\n')
                sys.stdout.flush()
                """#,
                .cancelled
            ),
        ]

        for (index, testCase) in cases.enumerated() {
            let fixture = try makeFixture(script: testCase.script, name: "terminal-\(index).py")
            defer { try? FileManager.default.removeItem(at: fixture.directory) }
            let events = try await collect(try fixture.client.start(plan: makePlan()))
            XCTAssertEqual(events.map(\.kind), [testCase.kind])
            XCTAssertEqual(events.filter(\.isTerminal).count, 1)
        }
    }

    func testNonzeroExitSurfacesStatusWithoutStderrDisclosure() async throws {
        let fixture = try makeFixture(script: #"""
            import sys
            sys.stdin.buffer.read()
            sys.stderr.write("private stderr that must not be surfaced\n")
            sys.stderr.flush()
            sys.exit(7)
            """#, name: "nonzero-worker.py")
        defer { try? FileManager.default.removeItem(at: fixture.directory) }

        let handle = try fixture.client.start(plan: makePlan())
        do {
            _ = try await collect(handle)
            XCTFail("nonzero exit 必须失败")
        } catch let error as LocalVisionJobClientError {
            XCTAssertEqual(error, .processFailed(7))
            XCTAssertFalse(error.localizedDescription.contains("private stderr"))
        }
    }

    func testCancelIsIdempotentTerminatesAndReapsIgnoringSIGTERMWorker() async throws {
        let fixture = try makeFixture(script: #"""
            import os, signal, sys, time
            sys.stdin.buffer.read()
            with open(os.path.join(os.getcwd(), "child.pid"), "w") as handle:
                handle.write(str(os.getpid()))
            sys.stdout.write('{"type":"ready","job_id":"job-test","model":"fixture","batch_count":1,"total_items":2}\n')
            sys.stdout.flush()
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            while True:
                time.sleep(0.05)
            """#, name: "cancel-worker.py")
        defer { try? FileManager.default.removeItem(at: fixture.directory) }

        let handle = try fixture.client.start(plan: makePlan())
        let childStarted = await waitForFile(fixture.directory.appendingPathComponent("child.pid"))
        XCTAssertTrue(childStarted)
        let pid = childPID(in: fixture.directory)
        XCTAssertGreaterThan(pid, 0)

        handle.cancel()
        handle.cancel()
        let events = try await collect(handle, timeout: 8)
        XCTAssertEqual(events.filter(\.isTerminal).map(\.kind), [.cancelled])
        let childExited = await waitForChildExit(pid: pid)
        XCTAssertTrue(childExited, "取消后 worker 必须被终止并 reap")
    }

    func testLargeStdoutAndStderrAreDrainedWithoutDeadlock() async throws {
        let fixture = try makeFixture(script: #"""
            import json, sys
            sys.stdin.buffer.read()
            sys.stderr.write("e" * (1024 * 1024))
            sys.stderr.flush()
            for index in range(12000):
                sys.stdout.write(json.dumps({"type": "item_completed", "item_index": index, "item_id": f"shot-{index}", "completed_items": index + 1, "total_items": 12000}) + "\n")
            sys.stdout.write('{"type":"completed","completed_items":12000,"total_items":12000,"result_path":"fixture-result.json"}\n')
            sys.stdout.flush()
            """#, name: "pressure-worker.py")
        defer { try? FileManager.default.removeItem(at: fixture.directory) }

        let events = try await collect(try fixture.client.start(plan: makePlan()), timeout: 20)
        XCTAssertEqual(events.last?.kind, .completed)
        XCTAssertEqual(events.filter { $0.kind == .itemCompleted }.count, 12000)
        XCTAssertEqual(events.filter(\.isTerminal).count, 1)
    }

    func testDuplicateTerminalEventsOnlyCompleteStreamOnce() async throws {
        let fixture = try makeFixture(script: #"""
            import sys
            sys.stdin.buffer.read()
            sys.stdout.write('{"type":"completed","completed_items":1,"total_items":2,"result_path":"fixture-result.json"}\n')
            sys.stdout.write('{"type":"completed","completed_items":2,"total_items":2,"result_path":"fixture-result.json"}\n')
            sys.stdout.flush()
            """#, name: "duplicate-terminal-worker.py")
        defer { try? FileManager.default.removeItem(at: fixture.directory) }

        let events = try await collect(try fixture.client.start(plan: makePlan()))
        XCTAssertEqual(events.filter(\.isTerminal).count, 1)
        XCTAssertEqual(events.last?.kind, .completed)
        XCTAssertEqual(events.last?.completedItems, 1)
    }
}
