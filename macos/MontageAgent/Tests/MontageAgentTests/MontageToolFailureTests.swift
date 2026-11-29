import Foundation
import XCTest
@testable import MontageAgent

final class MontageToolFailureTests: XCTestCase {
    private let tool = "mcp__montage-engine__montage_prepare_openmontage_edit"
    private let failure = #"{"error":{"code":"internal_error","message":"personal choice extends beyond its current Windows segment"},"ok":false,"result":null}"#

    private func activity(name: String, content: Any, transportError: Bool? = nil,
                          compatibilityResult: Bool = false) throws -> ClaudeToolActivity {
        var names = ["call-range": name]
        var result: [String: Any] = ["type": "tool_result", "tool_use_id": "call-range", "content": content]
        if let transportError { result["is_error"] = transportError }
        var line: [String: Any] = ["type": "user", "message": ["role": "user", "content": [result]]]
        if compatibilityResult {
            line = ["type": "result", "subtype": "tool_use", "tool_use_id": "call-range", "result": content]
            if let transportError { line["is_error"] = transportError }
        }
        let data = try JSONSerialization.data(withJSONObject: line)
        let parsed = ClaudeNDJSONStreamParser.parseLine(String(decoding: data, as: UTF8.self), runningToolNames: &names)
        guard case .event(.toolFinished(let activity)) = parsed else {
            throw NSError(domain: "ExpectedToolFinished", code: 1)
        }
        return activity
    }

    func testActualEngineFailureWithoutTransportErrorIsFailed() throws {
        for flag in [nil, false] as [Bool?] {
            let result = try activity(name: tool, content: failure, transportError: flag)
            XCTAssertEqual(result.state, .failed)
            XCTAssertTrue(result.detail.contains("personal choice extends"))
            XCTAssertNil(result.runProjection)
            XCTAssertNil(result.referenceReviewProjection)
            XCTAssertNil(result.directMCPResult)
        }
    }

    func testCompatibilityResultAndMCPTextBlocksAreFailed() throws {
        let blocks = [["type": "text", "text": failure]]
        for compatibility in [false, true] {
            XCTAssertEqual(try activity(name: tool, content: failure, compatibilityResult: compatibility).state, .failed)
            XCTAssertEqual(try activity(name: tool, content: blocks, compatibilityResult: compatibility).state, .failed)
        }
    }

    func testOrdinaryOtherToolJSONAndNestedPayloadDoNotBecomeEngineFailures() throws {
        for name in ["Read", "Bash", "mcp__other__montage_prepare_openmontage_edit", "tool"] {
            XCTAssertEqual(try activity(name: name, content: failure).state, .succeeded)
        }
        for content in [#"{"ok":true,"result":{"ok":false},"error":null}"#,
                        #"{"ok":"false","result":null}"#, "invalid JSON",
                        #"[{"type":"image","text":"{\"ok\":false}"}]"#] {
            XCTAssertEqual(try activity(name: tool, content: content).state, .succeeded)
        }
    }

    func testTransportFailureAlwaysWinsAndCannotPublishSuccessfulProjection() throws {
        let content = #"{"ok":true,"result":{"run_id":"run-valid","next_action":"await_approval:intake"}}"#
        for compatibility in [false, true] {
            let result = try activity(name: tool, content: content, transportError: true, compatibilityResult: compatibility)
            XCTAssertEqual(result.state, .failed)
            XCTAssertNil(result.runProjection)
        }
    }
}
