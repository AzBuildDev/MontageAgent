import Foundation

struct Phase18BExecutionStep: Codable, Equatable, Sendable {
    enum Server: String, Codable, Sendable {
        case pro = "davinci-resolve-pro"
        case advanced = "davinci-resolve-advanced"

        var prefix: String { "mcp__\(rawValue)__" }
    }

    let sequence: Int
    let server: Server
    let tool: String
    let action: String
    let params: JSONValue
}

struct Phase18BExecutionDirective: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let kind: String
    let runID: String
    let nextAction: String
    let steps: [Phase18BExecutionStep]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case kind
        case runID = "run_id"
        case nextAction = "next_action"
        case steps
    }
}

struct Phase18BExecutionLogEntry: Codable, Equatable, Sendable {
    let sequence: Int
    let server: Phase18BExecutionStep.Server
    let tool: String
    let action: String
    let toolUseID: String
    let result: JSONValue

    enum CodingKeys: String, CodingKey {
        case sequence, server, tool, action, result
        case toolUseID = "tool_use_id"
    }
}

struct Phase18BExecutionLog: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let kind: String
    let runID: String
    let entries: [Phase18BExecutionLogEntry]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case kind
        case runID = "run_id"
        case entries
    }

    func encoded(prettyPrinted: Bool = true) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = prettyPrinted ? [.prettyPrinted, .sortedKeys] : [.sortedKeys]
        return try encoder.encode(self)
    }
}

/// Exact-step Phase18B gate. It performs no Resolve calls and trusts no model-
/// supplied call beyond equality with the canonical directive loaded by the app.
struct Phase18BExecutionGuard {
    enum PermissionDisposition: Equatable {
        case notApplicable
        case reserved(sequence: Int, total: Int, requiresApproval: Bool)
        case denied(String)
    }

    enum CompletionDisposition: Equatable {
        case ignored
        case advanced(sequence: Int, total: Int)
        case retry(sequence: Int, total: Int)
        case completed(Phase18BExecutionLog)
        case blocked(String)
    }

    private struct Reservation: Equatable {
        let permissionID: UUID
        let toolUseID: String
        let stepIndex: Int
        let mutation: Bool
        var authorized: Bool
    }

    private(set) var directive: Phase18BExecutionDirective?
    private(set) var nextStepIndex = 0
    private(set) var blockedReason: String?
    private var configurationError: String?
    private var reservation: Reservation?
    private var entries: [Phase18BExecutionLogEntry] = []
    private var consumedPermissionIDs: Set<UUID> = []
    private var consumedToolUseIDs: Set<String> = []

    var statusText: String {
        if let reason = blockedReason ?? configurationError {
            return "Phase18B 执行守卫已阻断：\(reason)"
        }
        guard let directive else { return "Phase18B 执行守卫：未加载 handoff" }
        guard nextStepIndex < directive.steps.count else {
            return "Phase18B \(directive.kind) 已完成；结果日志可导出"
        }
        let step = directive.steps[nextStepIndex]
        if let reservation {
            return reservation.authorized
                ? "Phase18B #\(step.sequence)/\(directive.steps.count) 已放行，等待 readback"
                : "Phase18B #\(step.sequence)/\(directive.steps.count) 等待人工允许一次"
        }
        return "Phase18B 就绪：#\(step.sequence)/\(directive.steps.count) \(step.server.rawValue) \(step.tool).\(step.action)"
    }

    @discardableResult
    mutating func configure(_ next: Phase18BExecutionDirective?) -> Bool {
        guard next != directive else { return false }
        directive = nil
        nextStepIndex = 0
        blockedReason = nil
        configurationError = nil
        reservation = nil
        entries = []
        consumedPermissionIDs = []
        consumedToolUseIDs = []
        guard let next else { return true }
        guard Self.isUsable(next) else {
            configurationError = "handoff 的身份、顺序或工具白名单无效"
            return true
        }
        directive = next
        return true
    }

    mutating func reserve(
        permissionID: UUID,
        toolUseID: String?,
        toolName: String,
        toolInput: JSONValue,
        decision: ClaudeToolRiskDecision,
        currentRunID: String?,
        currentNextAction: String?,
        currentExecutionRunID: String?,
        currentExecutionKind: String?
    ) -> PermissionDisposition {
        let isResolve = Self.isResolveTool(toolName)
        guard let directive else {
            return isResolve && configurationError != nil
                ? .denied(configurationError!) : .notApplicable
        }
        guard currentRunID == directive.runID,
              currentNextAction == directive.nextAction,
              currentExecutionRunID == directive.runID,
              currentExecutionKind == directive.kind else {
            return isResolve ? .denied("Phase18B session/run/boundary 与 canonical handoff 不匹配") : .notApplicable
        }
        if let blockedReason { return isResolve ? .denied(blockedReason) : .notApplicable }
        guard isResolve else { return .notApplicable }
        guard nextStepIndex < directive.steps.count else {
            return .denied("Phase18B 已完成，拒绝额外 Resolve 调用")
        }
        guard reservation == nil else { return .denied("上一条 Phase18B 调用尚未完成 readback") }

        let expected = directive.steps[nextStepIndex]
        guard toolName == Self.fullToolName(expected),
              Self.action(in: toolInput) == expected.action,
              Self.params(in: toolInput, server: expected.server) == expected.params else {
            return .denied("工具调用不是 Phase18B handoff 的精确下一步 #\(expected.sequence)")
        }
        guard let toolUseID, !toolUseID.isEmpty else {
            return .denied("Phase18B 调用缺少 tool_use_id")
        }
        guard !consumedPermissionIDs.contains(permissionID),
              !consumedToolUseIDs.contains(toolUseID) else {
            return .denied("Phase18B permission/tool_use_id 已使用，拒绝重复调用")
        }
        let mutation = Self.isMutation(expected)
        if mutation && decision.classification != .requireApproval {
            return .denied("Phase18B 写步骤必须进入上层人工允许一次")
        }
        reservation = Reservation(
            permissionID: permissionID,
            toolUseID: toolUseID,
            stepIndex: nextStepIndex,
            mutation: mutation,
            authorized: !mutation
        )
        return .reserved(
            sequence: expected.sequence,
            total: directive.steps.count,
            requiresApproval: mutation
        )
    }

    mutating func authorize(permissionID: UUID) -> Bool {
        guard var current = reservation,
              current.permissionID == permissionID,
              !consumedPermissionIDs.contains(permissionID) else { return false }
        if current.authorized && !current.mutation { return true }
        guard current.mutation, !current.authorized else { return false }
        current.authorized = true
        reservation = current
        return true
    }

    mutating func cancel(permissionID: UUID) {
        guard reservation?.permissionID == permissionID else { return }
        reservation = nil
    }

    mutating func sessionDidReset() {
        guard let reservation else { return }
        if reservation.mutation && reservation.authorized {
            blockedReason = "会话在步骤 #\(reservation.stepIndex + 1) readback 前结束，Resolve 状态未知"
        }
        self.reservation = nil
    }

    mutating func complete(
        toolUseID: String,
        toolName: String,
        state: ClaudeToolActivityState,
        result: JSONValue?
    ) -> CompletionDisposition {
        guard let directive, let reservation else { return .ignored }
        guard reservation.stepIndex == nextStepIndex,
              nextStepIndex < directive.steps.count,
              reservation.toolUseID == toolUseID,
              toolName == Self.fullToolName(directive.steps[nextStepIndex]) else {
            return block("Phase18B tool_result 与已保留的 tool_use_id/步骤不匹配")
        }
        guard reservation.authorized else {
            return block("Phase18B 写步骤在没有一次性审批时返回了结果")
        }
        let step = directive.steps[nextStepIndex]
        if state != .succeeded {
            self.reservation = nil
            if reservation.mutation {
                return block("写步骤 #\(step.sequence) 未返回成功证据，Resolve 状态未知")
            }
            return .retry(sequence: step.sequence, total: directive.steps.count)
        }
        guard let result, Self.validResult(result, for: step) else {
            self.reservation = nil
            return block("步骤 #\(step.sequence) 缺少有效 Resolve readback")
        }

        entries.append(Phase18BExecutionLogEntry(
            sequence: step.sequence,
            server: step.server,
            tool: step.tool,
            action: step.action,
            toolUseID: toolUseID,
            result: result
        ))
        consumedPermissionIDs.insert(reservation.permissionID)
        consumedToolUseIDs.insert(toolUseID)
        self.reservation = nil
        nextStepIndex += 1
        guard nextStepIndex == directive.steps.count else {
            return .advanced(sequence: step.sequence, total: directive.steps.count)
        }
        return .completed(Phase18BExecutionLog(
            schemaVersion: 1,
            kind: directive.kind,
            runID: directive.runID,
            entries: entries
        ))
    }

    func exportLog(prettyPrinted: Bool = true) throws -> Data {
        guard let directive, nextStepIndex == directive.steps.count,
              entries.count == directive.steps.count else {
            throw ExportError.incomplete
        }
        return try Phase18BExecutionLog(
            schemaVersion: 1,
            kind: directive.kind,
            runID: directive.runID,
            entries: entries
        ).encoded(prettyPrinted: prettyPrinted)
    }

    enum ExportError: Error, Equatable { case incomplete }

    private mutating func block(_ reason: String) -> CompletionDisposition {
        blockedReason = reason
        reservation = nil
        return .blocked(reason)
    }

    private static func isUsable(_ directive: Phase18BExecutionDirective) -> Bool {
        guard directive.schemaVersion == 1,
              !directive.kind.isEmpty,
              !directive.runID.isEmpty,
              !directive.nextAction.isEmpty,
              !directive.steps.isEmpty,
              directive.steps.map(\.sequence) == Array(1...directive.steps.count),
              kindBoundaries[directive.kind]?.contains(directive.nextAction) == true,
              let kindActions = kindActions[directive.kind] else { return false }
        return directive.steps.allSatisfy {
            !$0.tool.isEmpty
                && !$0.action.isEmpty
                && allowed[$0.server]?[$0.tool]?.contains($0.action) == true
                && kindActions.contains($0.action)
        }
    }

    private static let kindBoundaries: [String: Set<String>] = [
        "phase18b1_review": ["attach_phase18b1_artifacts"],
        "phase18b1_caption": ["attach_phase18b1_artifacts"],
        "phase18b1_audio": ["attach_phase18b1_artifacts"],
        "phase18b2_prepare": ["await_live_grade_or_visual_qc"],
        "phase18b2_grade": ["await_live_grade_or_visual_qc"],
        "phase18b_delivery": ["attach_delivery_dry_run_artifacts", "await_delivery_readback"],
    ]

    private static let kindActions: [String: Set<String>] = [
        "phase18b1_review": ["set_current", "get_current", "get_transcript"],
        "phase18b1_caption": [
            "set_current", "get_current", "subtitle_generation_probe",
            "create_subtitles", "get_track_count", "get_transcript",
        ],
        "phase18b1_audio": [
            "set_current", "get_current", "get_unique_id", "get_media_pool_item",
            "safe_set_audio_properties",
        ],
        "phase18b2_prepare": [
            "generate_multi_node", "set_current", "get_current",
            "phase18b2_prepare_grade_review",
        ],
        "phase18b2_grade": [
            "set_current", "get_current", "grade_boundary_report",
            "grade_version_snapshot", "probe_node_graph", "safe_apply_drx",
            "phase18b2_capture_grade_review",
        ],
        "phase18b_delivery": [
            "export_render_boundary_report", "validate_render_settings",
            "prepare_render_job", "safe_execute_delivery", "deliverable_qc", "loudness_qc",
        ],
    ]

    private static let allowed: [Phase18BExecutionStep.Server: [String: Set<String>]] = [
        .pro: [
            "timeline": [
                "set_current", "get_current", "get_transcript", "get_track_count",
                "subtitle_generation_probe", "safe_set_audio_properties",
                "phase18b1_review_capture", "phase18b2_prepare_grade_review",
                "phase18b2_capture_grade_review",
            ],
            "timeline_ai": ["create_subtitles"],
            "timeline_item": ["get_unique_id", "get_media_pool_item"],
            "timeline_item_color": [
                "grade_boundary_report", "grade_version_snapshot", "probe_node_graph", "safe_apply_drx",
            ],
            "project_manager": ["get_current"],
            "render": ["export_render_boundary_report", "validate_render_settings", "prepare_render_job", "safe_execute_delivery"],
        ],
        .advanced: [
            "drx": ["generate_multi_node"],
            "deliverable": ["deliverable_qc", "loudness_qc"],
        ],
    ]

    private static let mutationActions: Set<String> = [
        "set_current", "subtitle_generation_probe", "safe_set_audio_properties", "create_subtitles",
        "phase18b1_review_capture", "phase18b2_prepare_grade_review",
        "phase18b2_capture_grade_review", "safe_apply_drx", "generate_multi_node",
        "prepare_render_job", "safe_execute_delivery",
    ]

    private static func isMutation(_ step: Phase18BExecutionStep) -> Bool {
        mutationActions.contains(step.action)
    }

    private static func fullToolName(_ step: Phase18BExecutionStep) -> String {
        step.server.prefix + step.tool
    }

    private static func isResolveTool(_ name: String) -> Bool {
        name.hasPrefix(Phase18BExecutionStep.Server.pro.prefix)
            || name.hasPrefix(Phase18BExecutionStep.Server.advanced.prefix)
    }

    private static func action(in input: JSONValue) -> String? {
        guard case .object(let object) = input,
              case .string(let action)? = object["action"] else { return nil }
        return action
    }

    private static func params(in input: JSONValue, server: Phase18BExecutionStep.Server) -> JSONValue {
        guard case .object(let object) = input else { return .object([:]) }
        return object[server == .advanced ? "args" : "params"] ?? .object([:])
    }

    private static func validResult(_ result: JSONValue, for step: Phase18BExecutionStep) -> Bool {
        guard case .object(let object) = result, !object.isEmpty else { return false }
        if step.server == .advanced && step.tool == "drx" && step.action == "generate_multi_node" {
            guard case .bool(true)? = object["validated"],
                  case .number(let bytes)? = object["bytes"], bytes > 0,
                  case .number(let count)? = object["nodeCount"], count >= 2,
                  case .string(let outputPath)? = object["outputPath"], !outputPath.isEmpty,
                  case .array(let nodes)? = object["nodes"], Double(nodes.count) == count else { return false }
            return true
        }
        if step.server == .advanced && step.tool == "deliverable" {
            guard case .bool(true)? = object["pass"] else { return false }
            return true
        }
        if isMutation(step) {
            guard case .bool(true)? = object["success"] else { return false }
        }
        return true
    }
}
