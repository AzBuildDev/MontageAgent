import Foundation

/// Opt-in supplemental image reads; this is not a canonical review provider.
struct ClaudeNativeVisionConfiguration {
    let workspaceRoot: String

    static func load(workspaceRoot: String) -> Self? {
        let root = URL(fileURLWithPath: workspaceRoot).resolvingSymlinksInPath().standardizedFileURL
        let settingsURL = root.appendingPathComponent(".claude/settings.local.json")
        guard let data = try? Data(contentsOf: settingsURL),
              let document = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let env = document["env"] as? [String: String],
              env["MONTAGE_NATIVE_VISION"] == "deepseek-flash",
              env["ANTHROPIC_MODEL"] == "deepseek-flash",
              env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic",
              let imageRoot = env["MONTAGE_NATIVE_VISION_ROOT"], imageRoot.hasPrefix("/"),
              URL(fileURLWithPath: imageRoot).resolvingSymlinksInPath().standardizedFileURL == root
        else { return nil }
        return Self(workspaceRoot: root.path)
    }

    var settingsEnvironment: [String: String] {
        [
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "ANTHROPIC_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash",
            "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-flash",
            "MONTAGE_NATIVE_VISION": "deepseek-flash",
            "MONTAGE_NATIVE_VISION_ROOT": workspaceRoot,
        ]
    }

    func decision(toolName: String, input: [String: Any]) -> ClaudeToolRiskDecision? {
        guard toolName == "Read", Set(input.keys) == ["file_path"],
              let path = input["file_path"] as? String, path.hasPrefix("/"),
              !path.contains("\0") else { return nil }
        let file = URL(fileURLWithPath: path).resolvingSymlinksInPath().standardizedFileURL
        guard file.path.hasPrefix(workspaceRoot + "/"),
              let values = try? file.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey]),
              values.isRegularFile == true, let size = values.fileSize
        else { return nil }
        let relativePath = String(file.path.dropFirst(workspaceRoot.count + 1))
        let workflowDocuments: Set<String> = [
            "AGENTS.md", "CLAUDE.md", "full_story_hdr_workflow_prompt.md",
            "style_and_repair_workflow.md",
            ".agents/skills/resolve-agent-editor/SKILL.md",
            ".agents/skills/resolve-agent-editor/references/contracts.md",
            ".agents/skills/resolve-agent-editor/references/profiles.md",
            ".agents/skills/resolve-agent-editor/references/resolve-safety.md",
        ]
        if workflowDocuments.contains(relativePath), size <= 1024 * 1024 {
            return ClaudeToolRiskDecision(
                classification: .autoAllow, server: nil, toolName: "Read", action: nil,
                target: "path:\(file.path)", summary: "读取工作区剪辑流程说明：\(file.lastPathComponent)",
                rule: "native-vision/workflow-document", requiresRunBinding: false,
                requiresGateBinding: false, requiresExecutionVerification: false,
                requiresCanonicalBinding: false, denyReason: nil
            )
        }
        guard ["jpg", "jpeg", "png", "webp", "gif"].contains(file.pathExtension.lowercased()),
              size <= 32 * 1024 * 1024 else { return nil }
        return ClaudeToolRiskDecision(
            classification: .requireApproval, server: nil, toolName: "Read", action: nil,
            target: "path:\(file.path)",
            summary: "发送选定图片到 DeepSeek V4.1 Flash 作补充识别；不替代正式审片：\(file.lastPathComponent)",
            rule: "native-vision/supplemental-image", requiresRunBinding: false,
            requiresGateBinding: false, requiresExecutionVerification: false,
            requiresCanonicalBinding: false, denyReason: nil
        )
    }
}
