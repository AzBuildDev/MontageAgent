import Foundation

/// Ephemeral direct-MCP JSON extractor shared by the Phase18A/Phase18B in-memory
/// execution guards. The result is cleared before the activity reaches Chat UI.
enum DirectMCPResultExtractor {
    private static let supported: Set<String> = {
        let pro = [
            "resolve_control", "project_manager", "timeline", "media_pool",
            "timeline_ai", "timeline_item", "timeline_item_color", "render",
        ].map { "mcp__davinci-resolve-pro__\($0)" }
        let advanced = ["drx", "deliverable"].map { "mcp__davinci-resolve-advanced__\($0)" }
        return Set(pro + advanced)
    }()

    static func extract(from content: String, toolName: String) -> JSONValue? {
        guard supported.contains(toolName),
              let data = content.data(using: .utf8),
              let decoded = try? JSONDecoder().decode(JSONValue.self, from: data) else { return nil }
        if case .object = decoded { return decoded }
        if case .string(let nested) = decoded,
           let nestedData = nested.data(using: .utf8),
           let nestedValue = try? JSONDecoder().decode(JSONValue.self, from: nestedData),
           case .object = nestedValue {
            return nestedValue
        }
        return nil
    }
}

/// Phase18A 从零建立 Resolve 副本的内存守卫。
///
/// bootstrap 阶段只启动 Resolve 并读取项目/原时间线；canonical Bridge 验证
/// 回执后切换为 duplicate 阶段。duplicate 阶段再次确认原时间线、只复制一次，
/// 再读取真实副本身份、结构、设置与素材池。任何未来 timeline id 都来自直接
/// readback，绝不由 App 或 Agent 预测。
struct Phase18ABootstrapExecutionGuard {
    static let boundaryNextAction = Phase18AExecutionGuard.boundaryNextAction
    static let serverPrefix = "mcp__davinci-resolve-pro__"

    static func extractResolveResult(from content: String, toolName: String) -> JSONValue? {
        DirectMCPResultExtractor.extract(from: content, toolName: toolName)
    }

    enum PermissionDisposition: Equatable {
        case notApplicable
        case reserved(sequence: Int, total: Int)
        case denied(String)
    }

    enum CompletionDisposition: Equatable {
        case ignored
        case advanced(sequence: Int, total: Int)
        case retry(sequence: Int, total: Int)
        case completed(Phase18ABootstrapCompletion)
        case blocked(String)
    }

    private struct Reservation: Equatable {
        let permissionID: UUID
        let toolUseID: String
        let stepIndex: Int
        var authorized: Bool
    }

    private struct DuplicateIdentity: Equatable {
        let id: String
        let name: String
        let index: Int
    }

    private(set) var directive: Phase18ABootstrapDirective?
    private(set) var nextStepIndex = 0
    private var reservation: Reservation?
    private var results: [Phase18ABootstrapStepResult] = []
    private var duplicateIdentity: DuplicateIdentity?
    private var configurationError: String?
    private var blockedReason: String?

    var statusText: String {
        if let reason = blockedReason ?? configurationError {
            return "Phase18A 副本守卫已阻断：\(reason)"
        }
        guard let directive else { return "Phase18A 副本守卫：未加载 bootstrap handoff" }
        let steps = requestSteps(for: directive)
        if nextStepIndex >= steps.count {
            switch directive {
            case .bootstrap:
                return "Phase18A 原时间线探测已完成；等待 canonical duplicate handoff"
            case .duplicate:
                return "Phase18A 副本握手读回已完成；等待 canonical inventory/handoff"
            }
        }
        let step = steps[nextStepIndex]
        if let reservation {
            return reservation.authorized
                ? "Phase18A 副本步骤 #\(step.sequence)/\(steps.count) 已放行，等待 Resolve readback"
                : "Phase18A 副本步骤 #\(step.sequence)/\(steps.count) 等待人工允许一次"
        }
        return "Phase18A 副本守卫就绪：下一步 #\(step.sequence)/\(steps.count) \(step.tool).\(step.action)"
    }

    @discardableResult
    mutating func configure(_ next: Phase18ABootstrapDirective?) -> Bool {
        guard next != directive else { return false }
        directive = nil
        nextStepIndex = 0
        reservation = nil
        results = []
        duplicateIdentity = nil
        configurationError = nil
        blockedReason = nil
        guard let next else { return true }
        guard Self.isUsable(next) else {
            configurationError = "bootstrap/duplicate handoff 不符合 production 合约"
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
        let isResolve = toolName.hasPrefix(Self.serverPrefix)
        guard currentNextAction == Self.boundaryNextAction else {
            return directive != nil && isResolve ? .denied("Phase18A 副本 handoff 与当前 next_action 不一致") : .notApplicable
        }
        guard let directive else { return .notApplicable }
        guard directive.runID == currentRunID else {
            return isResolve ? .denied("Resolve 调用与当前 Phase18A run 不匹配") : .notApplicable
        }
        guard currentExecutionRunID == directive.runID,
              currentExecutionKind == kind(for: directive) else {
            return isResolve ? .denied("本轮未注入当前 canonical Phase18A 副本 handoff，请在下一轮执行") : .notApplicable
        }
        if let blockedReason { return .denied(blockedReason) }
        let steps = requestSteps(for: directive)
        guard nextStepIndex < steps.count else {
            return isResolve ? .denied("当前 Phase18A 副本步骤已完成，等待 canonical Bridge 回读") : .notApplicable
        }
        guard isResolve else { return .notApplicable }
        guard reservation == nil else { return .denied("上一条 Phase18A 副本工具调用尚未完成 readback") }

        let expected = steps[nextStepIndex]
        guard toolName == Self.serverPrefix + expected.tool,
              Self.action(in: toolInput) == expected.action,
              Self.params(in: toolInput) == expected.params else {
            return .denied("工具调用不是 Phase18A 副本 handoff 的精确下一步 #\(expected.sequence)")
        }
        guard let toolUseID, !toolUseID.isEmpty else {
            return .denied("Phase18A 副本工具调用缺少 tool_use_id")
        }
        if Self.requiresHumanApproval(expected), decision.classification != .requireApproval {
            return .denied("Phase18A 启动/复制步骤必须进入人工允许一次")
        }
        reservation = Reservation(
            permissionID: permissionID,
            toolUseID: toolUseID,
            stepIndex: nextStepIndex,
            authorized: false
        )
        return .reserved(sequence: expected.sequence, total: steps.count)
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

    mutating func sessionDidReset() {
        guard let reservation else { return }
        if reservation.authorized,
           let directive,
           requestSteps(for: directive)[reservation.stepIndex].action == "duplicate" {
            blockedReason = "会话在 timeline.duplicate readback 前结束，副本状态未知"
        }
        self.reservation = nil
    }

    mutating func complete(
        toolUseID: String,
        toolName: String,
        state: ClaudeToolActivityState,
        result: JSONValue?
    ) -> CompletionDisposition {
        guard let directive,
              let reservation,
              reservation.authorized,
              reservation.toolUseID == toolUseID,
              reservation.stepIndex == nextStepIndex else { return .ignored }
        let steps = requestSteps(for: directive)
        guard nextStepIndex < steps.count else { return .ignored }
        let step = steps[nextStepIndex]
        guard toolName == Self.serverPrefix + step.tool else { return .ignored }

        if state != .succeeded {
            self.reservation = nil
            if step.action == "duplicate" {
                return block("timeline.duplicate 未返回成功证据，副本状态未知")
            }
            return .retry(sequence: step.sequence, total: steps.count)
        }
        guard let result, Self.object(result) != nil,
              verify(step: step, result: result, directive: directive) else {
            self.reservation = nil
            return block("步骤 #\(step.sequence) 的 Resolve readback 与副本 handoff 不一致")
        }

        results.append(Phase18ABootstrapStepResult(
            sequence: step.sequence,
            tool: step.tool,
            action: step.action,
            result: result
        ))
        self.reservation = nil
        nextStepIndex += 1
        guard nextStepIndex == steps.count else {
            return .advanced(sequence: step.sequence, total: steps.count)
        }
        switch directive {
        case .bootstrap(let handoff):
            return .completed(.preflight(Phase18ABootstrapExecutionResult(
                schemaVersion: 1,
                handoff: handoff,
                results: results
            )))
        case .duplicate(let handoff):
            return .completed(.duplicate(Phase18ADuplicateExecutionResult(
                schemaVersion: 1,
                handoff: handoff,
                results: results
            )))
        }
    }

    private mutating func block(_ reason: String) -> CompletionDisposition {
        blockedReason = reason
        return .blocked(reason)
    }

    private mutating func verify(
        step: Phase18ABootstrapRequestStep,
        result: JSONValue,
        directive: Phase18ABootstrapDirective
    ) -> Bool {
        guard let object = Self.object(result) else { return false }
        switch directive {
        case .bootstrap:
            switch step.sequence {
            case 1:
                return Self.bool("success", in: object) == true
            case 2:
                return Self.nonempty("id", in: object) != nil && Self.nonempty("name", in: object) != nil
            case 3:
                return Self.timelineRows(in: object) != nil
            case 4:
                guard let current = Self.timelineIdentity(in: object),
                      results.count >= 3,
                      let list = Self.object(results[2].result),
                      let rows = Self.timelineRows(in: list) else { return false }
                return rows.contains { $0.id == current.id && $0.name == current.name }
            case 5:
                guard let currentObject = results.last.flatMap({ Self.object($0.result) }),
                      let current = Self.timelineIdentity(in: currentObject),
                      let structure = Self.timelineIdentity(in: object) else { return false }
                return current.id == structure.id && current.name == structure.name && object["tracks"] != nil
            default:
                return false
            }
        case .duplicate(let handoff):
            switch step.sequence {
            case 1:
                guard let current = Self.timelineIdentity(in: object) else { return false }
                return current.id == handoff.originalTimeline.timelineID
                    && current.name == handoff.originalTimeline.timelineName
            case 2:
                return Self.bool("success", in: object) == true
                    && Self.nonempty("name", in: object) == handoff.duplicateIntent.requestedDuplicateName
            case 3:
                guard let rows = Self.timelineRows(in: object),
                      rows.contains(where: {
                          $0.id == handoff.originalTimeline.timelineID
                            && $0.name == handoff.originalTimeline.timelineName
                            && $0.index == handoff.originalTimeline.timelineIndex
                      }) else { return false }
                let matches = rows.filter {
                    $0.name == handoff.duplicateIntent.requestedDuplicateName
                        && $0.id != handoff.originalTimeline.timelineID
                        && $0.index != handoff.originalTimeline.timelineIndex
                }
                guard matches.count == 1 else { return false }
                duplicateIdentity = matches[0]
                return true
            case 4:
                guard let expected = duplicateIdentity,
                      let current = Self.timelineIdentity(in: object) else { return false }
                return current.id == expected.id && current.name == expected.name
            case 5:
                guard let expected = duplicateIdentity,
                      let structure = Self.timelineIdentity(in: object) else { return false }
                return structure.id == expected.id && structure.name == expected.name && object["tracks"] != nil
            case 6:
                guard case .object(let settings)? = object["settings"] else { return false }
                return settings["timelineFrameRate"] != nil
            case 7:
                guard Self.nonempty("media_pool_id", in: object) != nil,
                      case .array? = object["clips"] else { return false }
                return true
            default:
                return false
            }
        }
    }

    private static func isUsable(_ directive: Phase18ABootstrapDirective) -> Bool {
        let emptyParams = JSONValue.object([:])
        let structureParams = JSONValue.object([
            "track_types": .array([.string("video"), .string("audio"), .string("subtitle")]),
            "include_markers": .bool(false),
            "include_clip_properties": .bool(false),
        ])
        let policy: Phase18AApprovalPolicy
        let schemaVersion: Int
        let kind: String
        let executionContext: String
        let runID: String
        let manifestSHA: String
        let liveExecutor: String
        let confirmation: Bool
        let steps: [Phase18ABootstrapRequestStep]
        switch directive {
        case .bootstrap(let handoff):
            schemaVersion = handoff.schemaVersion
            kind = handoff.kind
            executionContext = handoff.executionContext
            runID = handoff.runID
            manifestSHA = handoff.manifestSHA256
            liveExecutor = handoff.liveExecutor
            confirmation = handoff.requiresExplicitHumanConfirmation
            policy = handoff.approvalPolicy
            steps = handoff.requestSteps
            guard kind == "phase18a_bootstrap_handoff",
                  !handoff.planID.isEmpty,
                  !handoff.planID.unicodeScalars.contains("\0"),
                  steps.map(\.tool) == ["resolve_control", "project_manager", "timeline", "timeline", "timeline"],
                  steps.map(\.action) == ["launch", "get_current", "list", "get_current", "probe_timeline_structure"],
                  steps.allSatisfy({ $0.targetTimelineID == nil }),
                  steps.map(\.params) == [emptyParams, emptyParams, emptyParams, emptyParams, structureParams] else { return false }
        case .duplicate(let handoff):
            schemaVersion = handoff.schemaVersion
            kind = handoff.kind
            executionContext = handoff.executionContext
            runID = handoff.runID
            manifestSHA = handoff.manifestSHA256
            liveExecutor = handoff.liveExecutor
            confirmation = handoff.requiresExplicitHumanConfirmation
            policy = handoff.approvalPolicy
            steps = handoff.requestSteps
            let intentSteps = handoff.duplicateIntent.steps
            guard kind == "phase18a_duplicate_execution_handoff",
                  handoff.planID == handoff.duplicateIntent.planID,
                  handoff.originalTimeline.timelineID == handoff.duplicateIntent.originalTimelineID,
                  handoff.originalTimeline.timelineName == handoff.duplicateIntent.originalTimelineName,
                  !handoff.project.projectID.isEmpty,
                  !handoff.project.projectName.isEmpty,
                  handoff.originalTimeline.timelineIndex > 0,
                  !handoff.originalTimeline.timelineID.isEmpty,
                  !handoff.originalTimeline.timelineName.isEmpty,
                  MontageContextSnapshot.isValidSHA256(handoff.originalTimeline.snapshotSHA256),
                  handoff.duplicateIntent.requestKind == "duplicate_intent",
                  handoff.duplicateIntent.status == "duplicate_intent",
                  MontageContextSnapshot.isValidSHA256(handoff.duplicateIntent.resolveExecutionRequestSHA256),
                  handoff.duplicateIntent.requestedDuplicateName.contains(handoff.planID),
                  intentSteps.count == 1,
                  intentSteps[0].sequence == 1,
                  intentSteps[0].tool == "timeline",
                  intentSteps[0].action == "duplicate",
                  intentSteps[0].targetTimelineID == handoff.originalTimeline.timelineID,
                  intentSteps[0].params == .object(["name": .string(handoff.duplicateIntent.requestedDuplicateName)]),
                  intentSteps[0].expectedReadback == nil,
                  intentSteps[0].readbackRequired,
                  steps.map(\.tool) == ["timeline", "timeline", "timeline", "timeline", "timeline", "timeline", "media_pool"],
                  steps.map(\.action) == ["get_current", "duplicate", "list", "get_current", "probe_timeline_structure", "get_setting", "phase18a_inventory_snapshot"],
                  steps[0].targetTimelineID == handoff.originalTimeline.timelineID,
                  steps[1].targetTimelineID == handoff.originalTimeline.timelineID,
                  steps.dropFirst(2).allSatisfy({ $0.targetTimelineID == nil }),
                  steps.map(\.params) == [
                    emptyParams,
                    .object(["name": .string(handoff.duplicateIntent.requestedDuplicateName)]),
                    emptyParams,
                    emptyParams,
                    structureParams,
                    .object(["name": .string("")]),
                    emptyParams,
                  ] else { return false }
        }
        return schemaVersion == 1
            && executionContext == "production"
            && MontageRunProjection.isValidRunID(runID)
            && MontageContextSnapshot.isValidSHA256(manifestSHA)
            && liveExecutor == "davinci-resolve-pro"
            && confirmation
            && policy.humanApprovalRequired
            && policy.ephemeralConfirmTokenRequiredAtExecution
            && !policy.confirmTokenPersisted
            && policy.timelineVersioningRequired
            && !steps.isEmpty
            && steps.map(\.sequence) == Array(1...steps.count)
            && steps.allSatisfy(\.readbackRequired)
    }

    private func requestSteps(for directive: Phase18ABootstrapDirective) -> [Phase18ABootstrapRequestStep] {
        switch directive {
        case .bootstrap(let handoff): handoff.requestSteps
        case .duplicate(let handoff): handoff.requestSteps
        }
    }

    private func kind(for directive: Phase18ABootstrapDirective) -> String {
        switch directive {
        case .bootstrap(let handoff): handoff.kind
        case .duplicate(let handoff): handoff.kind
        }
    }

    private static func requiresHumanApproval(_ step: Phase18ABootstrapRequestStep) -> Bool {
        step.action == "launch" || step.action == "duplicate"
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

    private static func object(_ value: JSONValue) -> [String: JSONValue]? {
        guard case .object(let object) = value else { return nil }
        return object
    }

    private static func nonempty(_ key: String, in object: [String: JSONValue]) -> String? {
        guard case .string(let value)? = object[key], !value.isEmpty else { return nil }
        return value
    }

    private static func bool(_ key: String, in object: [String: JSONValue]) -> Bool? {
        guard case .bool(let value)? = object[key] else { return nil }
        return value
    }

    private static func integer(_ key: String, in object: [String: JSONValue]) -> Int? {
        guard case .number(let value)? = object[key], value.isFinite, value.rounded() == value else { return nil }
        return Int(value)
    }

    private static func timelineIdentity(in object: [String: JSONValue]) -> DuplicateIdentity? {
        guard let id = nonempty("id", in: object), let name = nonempty("name", in: object) else { return nil }
        return DuplicateIdentity(id: id, name: name, index: integer("index", in: object) ?? 0)
    }

    private static func timelineRows(in object: [String: JSONValue]) -> [DuplicateIdentity]? {
        guard case .array(let values)? = object["timelines"] else { return nil }
        var rows: [DuplicateIdentity] = []
        var ids: Set<String> = []
        var indexes: Set<Int> = []
        for value in values {
            guard let object = Self.object(value),
                  let id = nonempty("id", in: object),
                  let name = nonempty("name", in: object),
                  let index = integer("index", in: object), index > 0,
                  ids.insert(id).inserted,
                  indexes.insert(index).inserted else { return nil }
            rows.append(DuplicateIdentity(id: id, name: name, index: index))
        }
        return rows.isEmpty ? nil : rows
    }
}
