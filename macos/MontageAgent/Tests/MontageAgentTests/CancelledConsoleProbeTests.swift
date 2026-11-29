import XCTest
import CryptoKit
import Darwin
@testable import MontageAgent

final class CancelledConsoleProbeTests: XCTestCase {
    var root: URL!
    var folder: URL!
    let marker = "MONTAGE_START_CHECK_" + String(repeating: "A", count: 32)
    var text: String { "print('\(marker)')" }
    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).resolvingSymlinksInPath()
        folder = root.appendingPathComponent("resolve-connection-" + String(repeating: "a", count: 32))
        try FileManager.default.createDirectory(at: folder.appendingPathComponent("session"), withIntermediateDirectories: true)
        let canonical = try XCTUnwrap(Darwin.realpath(root.path, nil))
        root = URL(fileURLWithPath: String(cString: canonical))
        free(canonical)
        folder = root.appendingPathComponent("resolve-connection-" + String(repeating: "a", count: 32))
        try write("software-probe-\(marker).json", ["marker": marker, "phase": "prepared", "route": "systemEvents", "at": 10.0])
        try write("session/session.json", ["schema": "resolve-internal-session/v1", "session_id": "session"])
        let bytes = try Data(contentsOf: folder.appendingPathComponent("session/session.json"))
        let hash = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        try write("connection.json", ["format": "montage-internal-connection-1", "session_id": "session", "session_sha256": hash])
        try write("session/host-cancelled.json", ["schema": "resolve-internal-host-record/v1", "kind": "cancelled", "session_id": "session", "details": ["cancelled_at": 20.0]])
    }
    override func tearDownWithError() throws { try FileManager.default.removeItem(at: root) }
    func write(_ path: String, _ object: [String: Any]) throws {
        try JSONSerialization.data(withJSONObject: object).write(to: folder.appendingPathComponent(path))
    }
    func find(_ value: String? = nil) throws -> CancelledConsoleProbe? {
        try CancelledConsoleProbe.find(text: value ?? text, workDirectory: root)
    }
    func testExactCancelledUnsubmittedProbeHasReadOnlyProof() throws {
        let names = try FileManager.default.contentsOfDirectory(atPath: folder.path)
        let proof = try XCTUnwrap(find())
        try proof.revalidate()
        XCTAssertEqual(proof.text, text)
        XCTAssertEqual(proof.hashes.count, 4)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: folder.path), names)
    }
    func testUserTextAndLauncherNeverMatch() throws {
        for value in ["print('hello')", text + "; os.execute('x')", text + "\n", " " + text,
                      "exec(compile(launch_bytes,path,'exec'))", text.replacingOccurrences(of: "A", with: "a")] {
            XCTAssertNil(try find(value), value)
        }
    }
    func testStartedSessionRequestAndSubmissionPreventCleanup() throws {
        for file in ["session/host-started.json", "session/request-abc.json", "software-start-submitted.json"] {
            try write(file, ["present": true])
            XCTAssertNil(try find(), file)
            try FileManager.default.removeItem(at: folder.appendingPathComponent(file))
        }
    }
    func testMissingCancellationAndChangedSessionIdentityPreventCleanup() throws {
        try FileManager.default.removeItem(at: folder.appendingPathComponent("session/host-cancelled.json"))
        XCTAssertNil(try find())
        try write("session/host-cancelled.json", ["schema": "resolve-internal-host-record/v1", "kind": "cancelled", "session_id": "other", "details": ["cancelled_at": 20.0]])
        XCTAssertNil(try find())
    }
    func testAlreadySubmittedProbeIsNotCleared() throws {
        try write("software-probe-\(marker).json", ["marker": marker, "phase": "submitted_once", "route": "systemEvents", "at": 10.0])
        XCTAssertNil(try find())
    }
    func testChangedEvidenceInvalidatesPreviouslyReadProof() throws {
        let proof = try XCTUnwrap(find())
        try write("connection.json", ["format": "montage-internal-connection-1", "session_id": "session", "session_sha256": "changed"])
        XCTAssertThrowsError(try proof.revalidate())
    }
    func testDuplicateMarkerAcrossSessionsIsAmbiguous() throws {
        let other = root.appendingPathComponent("resolve-connection-" + String(repeating: "b", count: 32))
        try FileManager.default.copyItem(at: folder, to: other)
        XCTAssertNil(try find())
    }
    func testSymlinkAndHardlinkEvidenceRejected() throws {
        let receipt = folder.appendingPathComponent("software-probe-\(marker).json")
        let saved = root.appendingPathComponent("saved.json")
        try FileManager.default.moveItem(at: receipt, to: saved)
        try FileManager.default.createSymbolicLink(at: receipt, withDestinationURL: saved)
        XCTAssertThrowsError(try find())
        try FileManager.default.removeItem(at: receipt)
        try FileManager.default.linkItem(at: saved, to: receipt)
        XCTAssertThrowsError(try find())
    }
    func testCancelledBeforeProbeCannotAuthorizeCleanup() throws {
        try write("session/host-cancelled.json", ["schema": "resolve-internal-host-record/v1", "kind": "cancelled", "session_id": "session", "details": ["cancelled_at": 5.0]])
        XCTAssertNil(try find())
    }

    func testSymlinkedSessionDirectoryCannotAuthorizeCleanup() throws {
        let session = folder.appendingPathComponent("session")
        let saved = root.appendingPathComponent("saved-session")
        try FileManager.default.moveItem(at: session, to: saved)
        try FileManager.default.createSymbolicLink(at: session, withDestinationURL: saved)
        XCTAssertThrowsError(try find())
    }

    func testAliasedWorkDirectoryCannotAuthorizeCleanup() throws {
        let alias = root.appendingPathComponent("alias")
        try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: root)
        XCTAssertNil(try CancelledConsoleProbe.find(text: text, workDirectory: alias))
    }

    func testCleanupRecordPreservesProofAndIsNeverOverwritten() throws {
        let proof = try XCTUnwrap(find())
        let destination = root.appendingPathComponent("new-connection")
        try FileManager.default.createDirectory(at: destination, withIntermediateDirectories: false)
        try proof.recordCleared(in: destination)
        try proof.recordCleared(in: destination)
        let records = try FileManager.default.contentsOfDirectory(at: destination, includingPropertiesForKeys: nil)
        XCTAssertEqual(records.count, 2)
        for record in records {
            let value = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: record)) as? [String: Any])
            XCTAssertEqual(value["source_hashes"] as? [String: String], proof.hashes)
            XCTAssertEqual(value["marker"] as? String, marker)
        }
        try proof.revalidate()
    }
}
