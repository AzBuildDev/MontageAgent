import XCTest
import Foundation
import Darwin
@testable import MontageAgent

final class BridgeProcessTraceTests: XCTestCase {
    private func directory() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("bridge-trace-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }
    private func optIn(_ file: URL) -> [String: String] {
        ["MONTAGE_BRIDGE_TRACE": "1", "MONTAGE_BRIDGE_TRACE_PATH": file.path]
    }
    private func rows(_ file: URL) throws -> [[String: Any]] {
        try Data(contentsOf: file).split(separator: 10).map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0)) as? [String: Any])
        }
    }

    func testDefaultDisabledMissingPathAndExistingFilesRemainUntouched() throws {
        let root = try directory(); defer { try? FileManager.default.removeItem(at: root) }
        let file = root.appendingPathComponent("trace.jsonl")
        XCTAssertNil(BridgeProcessTrace.make(environment: [:]))
        XCTAssertNil(BridgeProcessTrace.make(environment: ["MONTAGE_BRIDGE_TRACE_PATH": file.path]))
        XCTAssertNil(BridgeProcessTrace.make(environment: ["MONTAGE_BRIDGE_TRACE": "1"]))
        XCTAssertNil(BridgeProcessTrace.make(environment: ["MONTAGE_BRIDGE_TRACE": "1", "MONTAGE_BRIDGE_TRACE_PATH": "relative.jsonl"]))
        XCTAssertFalse(FileManager.default.fileExists(atPath: file.path))
        let sentinel = Data("prior-data-must-survive".utf8)
        try sentinel.write(to: file)
        XCTAssertNil(BridgeProcessTrace.make(environment: optIn(file)))
        XCTAssertEqual(try Data(contentsOf: file), sentinel)
        let link = root.appendingPathComponent("link.jsonl")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: file)
        XCTAssertNil(BridgeProcessTrace.make(environment: optIn(link)))
        XCTAssertEqual(try Data(contentsOf: file), sentinel)
    }

    func testTraceRequestAndFileBudgetsAndPrivatePermissions() throws {
        let root = try directory(); defer { try? FileManager.default.removeItem(at: root) }
        let file = root.appendingPathComponent("bounded.jsonl")
        let trace = try XCTUnwrap(BridgeProcessTrace.make(environment: optIn(file)))
        for _ in 0..<100 { trace.record(.runStart) }
        XCTAssertEqual(try rows(file).count, BridgeProcessTrace.maximumRequestRecords)
        let attributes = try FileManager.default.attributesOfItem(atPath: file.path)
        XCTAssertEqual((attributes[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        for _ in 0..<1000 {
            let next = try XCTUnwrap(BridgeProcessTrace.make(environment: optIn(file)))
            for _ in 0..<24 { next.record(.runReturned) }
        }
        let data = try Data(contentsOf: file)
        XCTAssertLessThanOrEqual(data.count, BridgeProcessTrace.maximumFileBytes)
        XCTAssertGreaterThan(data.count, BridgeProcessTrace.maximumFileBytes - 512)
        XCTAssertEqual(data.last, 10, "Budget stops before a line; no partial record")
        let records = try rows(file)
        XCTAssertGreaterThan(Set(records.compactMap { $0["requestID"] as? String }).count, 1)
    }

    @MainActor
    func testLargeResponseTracePrivacyAndEventsInBothMonitorModes() async throws {
        let root = try directory(); defer { try? FileManager.default.removeItem(at: root) }
        let script = root.appendingPathComponent("private-script-path-secret.py")
        try """
        import json, sys
        sys.stdin.readline()
        sys.stderr.write("SECRET_STDERR" * 8000)
        sys.stderr.flush()
        sys.stdout.write(json.dumps({"payload": "SECRET_STDOUT" + "x" * (1024 * 1024)}) + "\\n")
        sys.stdout.flush()
        """.write(to: script, atomically: true, encoding: .utf8)
        let file = root.appendingPathComponent("secret-trace-location.jsonl")
        var environment = optIn(file)
        environment["PRIVATE_CREDENTIAL"] = "SECRET_ENV"
        for mode in [BridgeExitMonitorMode.kernelAndFoundation, .kernelOnly] {
            let output = try await BridgeClient.runLocalCommand(
                executable: "/usr/bin/python3", arguments: [script.path, "SECRET_ARG"],
                directory: root.path, input: Data("SECRET_INPUT\n".utf8), timeout: 5,
                exitMonitorMode: mode, environmentOverrides: environment)
            XCTAssertGreaterThan(output.count, 1024 * 1024)
        }
        let records = try rows(file)
        let groups = Dictionary(grouping: records) { $0["requestID"] as? String ?? "" }
        XCTAssertEqual(groups.count, 2)
        for (id, group) in groups {
            XCTAssertNotNil(UUID(uuidString: id))
            let events = Set(group.compactMap { $0["event"] as? String })
            for expected in ["run_start", "run_returned", "stdout_eof", "stderr_eof", "exited", "drain_start", "drain_completed", "request_finished"] {
                XCTAssertTrue(events.contains(expected), expected)
            }
            XCTAssertTrue(events.contains("monitor_registered") || events.contains("monitor_registration_failed"))
            XCTAssertFalse(events.isDisjoint(with: ["kernel_probe_exit", "kernel_event_exit", "foundation_handler_exit", "foundation_poll_exit"]))
            XCTAssertFalse(events.contains("deadline"))
            let elapsed = group.compactMap { $0["elapsedMilliseconds"] as? Double }
            XCTAssertEqual(elapsed, elapsed.sorted())
            XCTAssertGreaterThan(group.first { $0["event"] as? String == "stdout_eof" }?["bytes"] as? Int ?? 0, 1024 * 1024)
            XCTAssertEqual(group.first { $0["event"] as? String == "stderr_eof" }?["bytes"] as? Int, "SECRET_STDERR".utf8.count * 8000)
        }
        for row in records {
            XCTAssertTrue(Set(row.keys).isSubset(of: ["requestID", "elapsedMilliseconds", "event", "bytes"]))
        }
        let raw = try String(contentsOf: file, encoding: .utf8)
        for forbidden in ["SECRET_ENV", "SECRET_ARG", "SECRET_INPUT", "SECRET_STDOUT", "SECRET_STDERR", "private-script-path-secret", "secret-trace-location", root.path, "PRIVATE_CREDENTIAL"] {
            XCTAssertFalse(raw.contains(forbidden), forbidden)
        }
    }

    func testTimeoutTracesDeadlineEOFAndDrainWithoutChangingError() async throws {
        let root = try directory(); defer { try? FileManager.default.removeItem(at: root) }
        let file = root.appendingPathComponent("timeout.jsonl")
        do {
            _ = try await BridgeClient.runLocalCommand(executable: "/bin/sleep", arguments: ["60"],
                directory: root.path, timeout: 0.1, exitMonitorMode: .kernelOnly,
                environmentOverrides: optIn(file))
            XCTFail("Must retain timeout")
        } catch BridgeClientError.timedOut { } catch { XCTFail("Unexpected error type") }
        let events = try rows(file).compactMap { $0["event"] as? String }
        for expected in ["deadline", "stdout_eof", "stderr_eof", "drain_completed", "request_finished"] {
            XCTAssertTrue(events.contains(expected), expected)
        }
    }
}
