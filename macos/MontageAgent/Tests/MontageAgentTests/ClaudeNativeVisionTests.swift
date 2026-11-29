import Foundation
import XCTest
@testable import MontageAgent

final class ClaudeNativeVisionTests: XCTestCase {
    func testOptInAndScopedImageApproval() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).resolvingSymlinksInPath()
        try FileManager.default.createDirectory(at: root.appendingPathComponent(".claude"), withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        XCTAssertNil(ClaudeNativeVisionConfiguration.load(workspaceRoot: root.path))
        let config = ClaudeNativeVisionConfiguration(workspaceRoot: root.path)
        let settings = root.appendingPathComponent(".claude/settings.local.json")
        try JSONSerialization.data(withJSONObject: ["env": config.settingsEnvironment]).write(to: settings)
        let loaded = try XCTUnwrap(ClaudeNativeVisionConfiguration.load(workspaceRoot: root.path))
        let image = root.appendingPathComponent("frame.png")
        try Data("policy fixture".utf8).write(to: image)
        let decision = try XCTUnwrap(loaded.decision(toolName: "Read", input: ["file_path": image.path]))
        XCTAssertEqual(decision.classification, .requireApproval)
        XCTAssertTrue(decision.summary.contains("DeepSeek"))
        XCTAssertFalse(decision.requiresRunBinding)
        XCTAssertNil(loaded.decision(toolName: "Write", input: ["file_path": image.path]))
        XCTAssertNil(loaded.decision(toolName: "Read", input: ["file_path": settings.path]))
        let skill = root.appendingPathComponent(".agents/skills/resolve-agent-editor/SKILL.md")
        try FileManager.default.createDirectory(at: skill.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data("workflow".utf8).write(to: skill)
        XCTAssertEqual(loaded.decision(toolName: "Read", input: ["file_path": skill.path])?.classification, .autoAllow)
        let arbitraryMarkdown = root.appendingPathComponent("private.md")
        try Data("secret".utf8).write(to: arbitraryMarkdown)
        XCTAssertNil(loaded.decision(toolName: "Read", input: ["file_path": arbitraryMarkdown.path]))
        XCTAssertNil(loaded.decision(toolName: "Read", input: ["file_path": image.path, "offset": 1]))
        XCTAssertNil(loaded.decision(toolName: "Read", input: ["file_path": "/etc/hosts"]))
        XCTAssertNil(loaded.decision(toolName: "Read", input: ["file_path": root.appendingPathComponent("missing.png").path]))
        let narrowRoot = root.appendingPathComponent("nested")
        try FileManager.default.createDirectory(at: narrowRoot, withIntermediateDirectories: true)
        let link = narrowRoot.appendingPathComponent("link.png")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: image)
        XCTAssertNil(ClaudeNativeVisionConfiguration(workspaceRoot: narrowRoot.path).decision(toolName: "Read", input: ["file_path": link.path]))
        var wrong = config.settingsEnvironment
        wrong["ANTHROPIC_MODEL"] = "deepseek-v4-pro"
        try JSONSerialization.data(withJSONObject: ["env": wrong]).write(to: settings)
        XCTAssertNil(ClaudeNativeVisionConfiguration.load(workspaceRoot: root.path))
        wrong = config.settingsEnvironment
        wrong["ANTHROPIC_BASE_URL"] = "https://example.com/anthropic"
        try JSONSerialization.data(withJSONObject: ["env": wrong]).write(to: settings)
        XCTAssertNil(ClaudeNativeVisionConfiguration.load(workspaceRoot: root.path))
    }
}
