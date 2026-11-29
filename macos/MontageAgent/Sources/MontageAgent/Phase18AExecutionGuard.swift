import Foundation

/// 从 Resolve MCP tool_result 中保留的最小执行证据。这里只提取 Phase18A
/// 状态机需要核对的字段；完整 raw result 不进入 App 状态。
struct Phase18AResolveResultEvidence: Equatable, Sendable {
    let success: Bool?
    let timelineID: String?
    let timelineName: String?
    let count: Int?
    let verifiedOperationName: String?
    let operationVerified: Bool?
    let verificationStatus: String?

    static func extract(from content: String, toolName: String) -> Self? {
        guard toolName == Phase18AExecutionGuard.timelineToolName
                || toolName == Phase18AExecutionGuard.mediaPoolToolName,
              let object = decodedObject(content) else { return nil }

        let verifiedOperation: [String: JSONValue]?
        if case .object(let value)? = object["verified_operation"] {
            verifiedOperation = value
        } else {
            verifiedOperation = nil
        }
        return Self(
            success: bool("success", in: object),
            timelineID: string("id", in: object),
            timelineName: string("name", in: object),
            count: integer("count", in: object),
            verifiedOperationName: verifiedOperation.flatMap { string("name", in: $0) },
            operationVerified: verifiedOperation.flatMap { bool("verified", in: $0) },
            verificationStatus: verifiedOperation.flatMap { string("verification_status", in: $0) }
        )
    }

    private static func decodedObject(_ content: String) -> [String: JSONValue]? {
        guard let data = content.data(using: .utf8),
              let value = try? JSONDecoder().decode(JSONValue.self, from: data) else { return nil }
        if case .object(let object) = value { return object }
        if case .string(let nested) = value,
           let nestedData = nested.data(using: .utf8),
           let nestedValue = try? JSONDecoder().decode(JSONValue.self, from: nestedData),
           case .object(let object) = nestedValue {
            return object
        }
        return nil
    }

    private static func string(_ key: String, in object: [String: JSONValue]) -> String? {
        guard case .string(let value)? = object[key] else { return nil }
        return value
    }

    private static func bool(_ key: String, in object: [String: JSONValue]) -> Bool? {
        guard case .bool(let value)? = object[key] else { return nil }
        return value
    }

    private static func integer(_ key: String, in object: [String: JSONValue]) -> Int? {
        guard case .number(let value)? = object[key],
              value.isFinite,
              value.rounded() == value,
              value >= Double(Int.min), value <= Double(Int.max) else { return nil }
        return Int(value)
    }
}

struct Phase18AAssemblyStepResult: Codable, Equatable, Sendable {
    let sequence: Int
    let tool: String
    let action: String
    let result: JSONValue
}

struct Phase18AAssemblyExecution: Codable, Equatable, Sendable {
    let schemaVersion: Int
    let handoff: Phase18ALiveHandoff
    let results: [Phase18AAssemblyStepResult]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case handoff
        case results
    }
}

/// Phase18A post-duplicate assembly 的内存执行守卫。
///
/// 它不调用 Resolve，也不创建新的哈希。唯一授权来源是 AppModel 从 canonical
/// Bridge 读取的 `Phase18ALiveHandoff`。每次 PreToolUse 必须与当前下一步的
/// tool/action/params 完全一致；写操作等待“允许一次”，工具结果通过最小
/// readback 证据后才推进到下一步。
struct Phase18AExecutionGuard {
    static let boundaryNextAction = "attach_phase18a_execution_artifacts"
    static let timelineToolName = "mcp__davinci-resolve-pro__timeline"
    static let mediaPoolToolName = "mcp__davinci-resolve-pro__media_pool"

    enum PermissionDisposition: Equatable {
        case notApplicable
        case reserved(sequence: Int, total: Int)
        case denied(String)
    }

    enum CompletionDisposition: Equatable {
        case ignored
        case advanced(sequence: Int, total: Int)
        case retry(sequence: Int, total: Int)
        case completed(total: Int)
        case completedExecution(Phase18AAssemblyExecution)
        case blocked(String)
    }

    private struct Reservation: Equatable {
        let permissionID: UUID
        let toolUseID: String
        let stepIndex: Int
        var authorized: Bool
    }

    private(set) var handoff: Phase18ALiveHandoff?
    private(set) var nextStepIndex = 0
    private var reservation: Reservation?
    private var configurationError: String?
    private var blockedReason: String?
    private var rawResults: [Phase18AAssemblyStepResult] = []

    var statusText: String {
        if let reason = blockedReason ?? configurationError {
            return "Phase18A 执行守卫已阻断：\(reason)"
        }
        guard let handoff else { return "Phase18A 执行守卫：未加载 live handoff" }
        if nextStepIndex >= handoff.requestSteps.count {
            return "Phase18A assembly 已完成 \(handoff.requestSteps.count)/\(handoff.requestSteps.count)；仍需画面修复与 closed result 回读"
        }
        let step = handoff.requestSteps[nextStepIndex]
        if let reservation {
            return reservation.authorized
                ? "Phase18A 步骤 #\(step.sequence)/\(handoff.requestSteps.count) 已放行，等待 Resolve readback"
                : "Phase18A 步骤 #\(step.sequence)/\(handoff.requestSteps.count) 等待人工允许一次"
        }
        return "Phase18A 执行守卫就绪：下一步 #\(step.sequence)/\(handoff.requestSteps.count) \(step.tool).\(step.action)"
    }

    /// 相同 handoff 不重置进度；handoff 身份或内容变化才建立一条新执行链。
    @discardableResult
    mutating func configure(_ next: Phase18ALiveHandoff?) -> Bool {
        guard next != handoff else { return false }
        handoff = nil
        nextStepIndex = 0
        reservation = nil
        configurationError = nil
        blockedReason = nil
        rawResults = []
        guard let next else { return true }
        guard Self.isUsable(next) else {
            configurationError = "live handoff 不符合 post-duplicate production 合约"
            return true
        }
        handoff = next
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
        currentExecutionHandoffRunID: String?
    ) -> PermissionDisposition {
        let isResolve = Self.isResolveTool(toolName)
        let atBoundary = currentNextAction == Self.boundaryNextAction

        guard atBoundary else {
            if handoff != nil, isResolve, decision.classification == .requireApproval {
                return .denied("Phase18A handoff 与当前 next_action 不一致")
            }
            return .notApplicable
        }

        guard let handoff else {
            if isResolve, decision.classification == .requireApproval {
                return .denied(configurationError ?? "请先从 canonical Bridge 构建 Phase18A live handoff")
            }
            return .notApplicable
        }
        guard handoff.runID == currentRunID else {
            return isResolve && decision.classification == .requireApproval
                ? .denied("Resolve 写操作与当前 Phase18A run 不匹配")
                : .notApplicable
        }
        guard currentExecutionHandoffRunID == handoff.runID else {
            return isResolve
                ? .denied("本轮未注入 canonical Phase18A handoff，请在下一轮开始执行")
                : .notApplicable
        }
        guard blockedReason == nil else { return .denied(blockedReason!) }

        guard nextStepIndex < handoff.requestSteps.count else {
            return isResolve && decision.classification == .requireApproval
                ? .denied("Phase18A assembly 步骤已完成；后续画面修复尚未纳入本守卫")
                : .notApplicable
        }

        let expected = handoff.requestSteps[nextStepIndex]
        let expectedToolName = Self.fullToolName(for: expected.tool)
        let inputAction = Self.action(in: toolInput)
        let isControlledRead = Self.isControlledRead(toolName: toolName, action: inputAction)
        let mustBeGuarded = (toolName == expectedToolName && inputAction == expected.action)
            || isControlledRead
            || (isResolve && decision.classification == .requireApproval)
        guard mustBeGuarded else { return .notApplicable }

        guard reservation == nil else { return .denied("上一条 Phase18A 工具调用尚未完成 readback") }
        guard toolName == expectedToolName,
              inputAction == expected.action,
              Self.params(in: toolInput) == (expected.params ?? .object([:])) else {
            return .denied("工具调用不是 Phase18A handoff 的精确下一步 #\(expected.sequence)")
        }
        guard let toolUseID, !toolUseID.isEmpty else {
            return .denied("Phase18A 工具调用缺少 tool_use_id，无法绑定结果回读")
        }
        if Self.isMutation(expected), decision.classification != .requireApproval {
            return .denied("Phase18A 写步骤必须进入人工允许一次")
        }

        reservation = Reservation(
            permissionID: permissionID,
            toolUseID: toolUseID,
            stepIndex: nextStepIndex,
            authorized: false
        )
        return .reserved(sequence: expected.sequence, total: handoff.requestSteps.count)
    }

    mutating func authorize(permissionID: UUID) -> Bool {
        guard var current = reservation,
              current.permissionID == permissionID,
              !current.authorized else { return false }
        current.authorized = true
        reservation = current
        return true
    }

    mutating func cancel(permissionID: UUID) {
        guard reservation?.permissionID == permissionID else { return }
        reservation = nil
    }

    /// 会话终止时，尚未批准的请求可安全撤销；已放行但没有 tool_result 的动作
    /// 结果未知，必须阻断，不能把“进程结束”当成未执行。
    mutating func sessionDidReset() {
        guard let reservation else { return }
        if reservation.authorized {
            blockedReason = "会话在步骤 #\(reservation.stepIndex + 1) readback 前结束，Resolve 状态未知"
        }
        self.reservation = nil
    }

    mutating func complete(
        toolUseID: String,
        toolName: String,
        state: ClaudeToolActivityState,
        evidence: Phase18AResolveResultEvidence?,
        result: JSONValue? = nil
    ) -> CompletionDisposition {
        guard let handoff,
              let reservation,
              reservation.authorized,
              reservation.toolUseID == toolUseID,
              reservation.stepIndex == nextStepIndex,
              nextStepIndex < handoff.requestSteps.count else { return .ignored }
        let step = handoff.requestSteps[nextStepIndex]
        guard toolName == Self.fullToolName(for: step.tool) else { return .ignored }

        if state != .succeeded {
            self.reservation = nil
            if Self.isMutation(step) {
                return block("写步骤 #\(step.sequence) 未返回成功证据，Resolve 状态未知")
            }
            return .retry(sequence: step.sequence, total: handoff.requestSteps.count)
        }
        guard Self.verify(step: step, evidence: evidence) else {
            self.reservation = nil
            return block("步骤 #\(step.sequence) 的 Resolve readback 与 handoff 不一致")
        }

        if let result {
            rawResults.append(Phase18AAssemblyStepResult(
                sequence: step.sequence,
                tool: step.tool,
                action: step.action,
                result: result
            ))
        }

        self.reservation = nil
        nextStepIndex += 1
        if nextStepIndex == handoff.requestSteps.count {
            if rawResults.count == handoff.requestSteps.count {
                return .completedExecution(Phase18AAssemblyExecution(
                    schemaVersion: 1,
                    handoff: handoff,
                    results: rawResults
                ))
            }
            return .completed(total: handoff.requestSteps.count)
        }
        return .advanced(sequence: step.sequence, total: handoff.requestSteps.count)
    }

    private mutating func block(_ reason: String) -> CompletionDisposition {
        blockedReason = reason
        return .blocked(reason)
    }

    private static func isUsable(_ handoff: Phase18ALiveHandoff) -> Bool {
        guard handoff.schemaVersion == 1,
              handoff.kind == "phase18a_live_execution_handoff",
              handoff.executionContext == "production",
              handoff.useContext == "production",
              handoff.liveExecutor == "davinci-resolve-pro",
              handoff.requiresExplicitHumanConfirmation,
              handoff.ephemeralConfirmTokenRequired,
              !handoff.confirmTokenPersisted,
              handoff.approvalPolicy.humanApprovalRequired,
              handoff.approvalPolicy.ephemeralConfirmTokenRequiredAtExecution,
              !handoff.approvalPolicy.confirmTokenPersisted,
              handoff.approvalPolicy.timelineVersioningRequired,
              handoff.originalTimelineID != handoff.duplicateTimelineID,
              !handoff.requestSteps.isEmpty else { return false }
        guard handoff.requestSteps.map(\.sequence) == Array(1...handoff.requestSteps.count),
              handoff.requestSteps.allSatisfy({
                  $0.targetTimelineID == handoff.duplicateTimelineID
                      && $0.readbackRequired
                      && fullToolName(for: $0.tool) != nil
                      && allowedActions[$0.tool]?.contains($0.action) == true
              }) else { return false }
        guard handoff.requestSteps.first?.tool == "timeline",
              handoff.requestSteps.first?.action == "set_current",
              handoff.requestSteps.count >= 3,
              handoff.requestSteps[1].tool == "timeline",
              handoff.requestSteps[1].action == "get_current",
              handoff.requestSteps[handoff.requestSteps.count - 2].tool == "timeline",
              handoff.requestSteps[handoff.requestSteps.count - 2].action == "get_current",
              handoff.requestSteps.last?.tool == "media_pool",
              handoff.requestSteps.last?.action == "append_to_timeline" else { return false }
        return true
    }

    private static let allowedActions: [String: Set<String>] = [
        "timeline": ["set_current", "get_current", "add_track", "get_track_count"],
        "media_pool": ["append_to_timeline"],
    ]

    private static func fullToolName(for tool: String) -> String? {
        switch tool {
        case "timeline": return timelineToolName
        case "media_pool": return mediaPoolToolName
        default: return nil
        }
    }

    private static func isResolveTool(_ toolName: String) -> Bool {
        toolName.hasPrefix("mcp__davinci-resolve-pro__")
            || toolName.hasPrefix("mcp__davinci-resolve-advanced__")
    }

    private static func isControlledRead(toolName: String, action: String?) -> Bool {
        toolName == timelineToolName && ["get_current", "get_track_count"].contains(action)
    }

    private static func isMutation(_ step: Phase18ALiveRequestStep) -> Bool {
        step.action == "set_current" || step.action == "add_track" || step.action == "append_to_timeline"
    }

    private static func action(in input: JSONValue) -> String? {
        guard case .object(let object) = input,
              case .string(let action)? = object["action"] else { return nil }
        return action
    }

    private static func params(in input: JSONValue) -> JSONValue {
        guard case .object(let object) = input else { return .object([:]) }
        return object["params"] ?? .object([:])
    }

    private static func verify(
        step: Phase18ALiveRequestStep,
        evidence: Phase18AResolveResultEvidence?
    ) -> Bool {
        guard let evidence else { return false }
        switch step.action {
        case "set_current", "add_track":
            return evidence.success == true
        case "get_current":
            guard case .object(let expected)? = step.expectedReadback,
                  case .string("get_current")? = expected["action"],
                  case .string(let timelineID)? = expected["timeline_id"],
                  case .string(let timelineName)? = expected["timeline_name"] else { return false }
            return evidence.timelineID == timelineID && evidence.timelineName == timelineName
        case "get_track_count":
            guard case .object(let expected)? = step.expectedReadback,
                  case .string("get_track_count")? = expected["action"],
                  case .number(let count)? = expected["count"],
                  count.isFinite, count.rounded() == count else { return false }
            return evidence.count == Int(count)
        case "append_to_timeline":
            guard case .object(let params)? = step.params,
                  case .array(let clipInfos)? = params["clip_infos"] else { return false }
            return evidence.success == true
                && evidence.count == clipInfos.count
                && evidence.verifiedOperationName == "media_pool.append_to_timeline"
                && evidence.operationVerified == true
                && evidence.verificationStatus == "readback_verified"
        default:
            return false
        }
    }
}
