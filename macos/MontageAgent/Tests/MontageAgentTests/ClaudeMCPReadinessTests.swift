import XCTest
@testable import MontageAgent

final class ClaudeMCPReadinessTests: XCTestCase {
    private func data(_ value: [String: Any]) throws -> Data { try JSONSerialization.data(withJSONObject: value) }
    private var valid: [String: Any] { ["type":"system", "subtype":"init", "tools":Array(ClaudeMCPReadiness.tools),
        "mcp_servers":ClaudeMCPReadiness.servers.map { ["name":$0,"status":"connected"] }] }

    func testActualDirectoryMustContainEveryFixedServerAndRequiredTool() throws {
        XCTAssertTrue(try ClaudeMCPReadiness.validateInitialization(data(valid)))
        for server in ClaudeMCPReadiness.servers {
            var bad = valid
            bad["mcp_servers"] = ClaudeMCPReadiness.servers.map { ["name":$0,"status":$0 == server ? "pending":"connected"] }
            XCTAssertThrowsError(try ClaudeMCPReadiness.validateInitialization(data(bad)))
        }
        for tool in ClaudeMCPReadiness.tools {
            var bad = valid; bad["tools"] = Array(ClaudeMCPReadiness.tools.filter { $0 != tool })
            XCTAssertThrowsError(try ClaudeMCPReadiness.validateInitialization(data(bad)))
        }
        for key in ["tools","mcp_servers"] {
            var bad = valid; bad.removeValue(forKey:key)
            XCTAssertThrowsError(try ClaudeMCPReadiness.validateInitialization(data(bad)))
        }
        XCTAssertFalse(try ClaudeMCPReadiness.validateInitialization(data(["type":"assistant"])))
    }

    func testAppEnvironmentOverridesInheritedDeferredSearchWithoutChangingProvider() {
        let base = ["ENABLE_TOOL_SEARCH":"auto", "ANTHROPIC_AUTH_TOKEN":"fake"]
        let env = ClaudeSessionClient.appSessionEnvironment(base)
        XCTAssertEqual(env["ENABLE_TOOL_SEARCH"],"false")
        XCTAssertEqual(env["ANTHROPIC_AUTH_TOKEN"],"fake")
        XCTAssertEqual(base["ENABLE_TOOL_SEARCH"],"auto")
    }
}
