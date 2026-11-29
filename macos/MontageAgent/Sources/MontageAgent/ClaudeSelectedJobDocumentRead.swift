import Foundation
import Darwin

/// Read-only recovery data, never an execution or review authorization. This
/// intentionally does not invoke connection handoff or a native admission probe.
enum ClaudeSelectedJobDocumentRead {
    static let names: Set<String> = ["assembly-plan.json", "brief.json", "scene_plan.json", "asset_manifest.json", "edit_decisions.json"]

    static func decision(toolName: String, input: [String: Any], workspaceRoot: String,
                         selected: MontageSelectedOpenMontageContext?, ready: Bool) -> ClaudeToolRiskDecision? {
        guard toolName == "Read", Set(input.keys) == ["file_path"], ready,
              let selected, let path = input["file_path"] as? String,
              path.hasPrefix("/"), !path.contains("\0"),
              selected.jobID.hasPrefix("openmontage-app-"),
              !selected.jobID.contains("/"),
              MontageContextSnapshot.isValidSHA256(selected.planSHA256) else { return nil }
        let root = URL(fileURLWithPath: workspaceRoot).resolvingSymlinksInPath().standardizedFileURL
        let directory = root.appendingPathComponent("work").appendingPathComponent(selected.jobID)
        let plan = directory.appendingPathComponent("assembly-plan.json")
        let file = URL(fileURLWithPath: path)
        guard selected.planPath == plan.path,
              names.contains(file.lastPathComponent),
              path == directory.appendingPathComponent(file.lastPathComponent).path,
              file.resolvingSymlinksInPath().standardizedFileURL.path == path,
              plan.resolvingSymlinksInPath().standardizedFileURL.path == plan.path,
              boundedRegularFile(file), boundedRegularFile(plan),
              let data = try? Data(contentsOf: plan),
              let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              object["plan_sha256"] as? String == selected.planSHA256 else { return nil }
        return ClaudeToolRiskDecision(classification: .autoAllow, server: nil, toolName: "Read", action: nil,
            target: "path:\(path)", summary: "只读当前任务恢复文档：\(file.lastPathComponent)",
            rule: "selected-openmontage/recovery-document", requiresRunBinding: false,
            requiresGateBinding: false, requiresExecutionVerification: false,
            requiresCanonicalBinding: false, denyReason: nil)
    }

    private static func boundedRegularFile(_ file: URL) -> Bool {
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: file.path),
              attributes[.type] as? FileAttributeType == .typeRegular,
              let owner = attributes[.ownerAccountID] as? NSNumber, owner.uint32Value == getuid(),
              let count = attributes[.referenceCount] as? NSNumber, count.intValue == 1,
              let size = attributes[.size] as? NSNumber, size.intValue > 0, size.intValue <= 1024 * 1024
        else { return false }
        return true
    }
}
