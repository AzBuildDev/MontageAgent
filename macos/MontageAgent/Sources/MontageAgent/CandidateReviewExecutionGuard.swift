import Foundation

/// In-memory executor for the dedicated Phase 17 review timeline.  It accepts
/// only the exact next Resolve call from the canonical handoff and returns the
/// complete raw readbacks to AppModel; the Python Bridge remains the authority
/// that validates project, timeline, item, frame and source bindings.
struct CandidateReviewExecutionGuard {
    static let boundaryNextAction = "attach_phase17_strict_review"
    static let serverPrefix = "mcp__davinci-resolve-pro__"

    enum PermissionDisposition: Equatable {
        case notApplicable
        case reserved(sequence: Int, total: Int)
        case denied(String)
    }

    enum CompletionDisposition: Equatable {
        case ignored
        case advanced(sequence: Int, total: Int)
        case retry(sequence: Int, total: Int)
        case completed(CandidateReviewCompletion)
        case blocked(String)
    }

    private struct Reservation: Equatable {
        let permissionID: UUID
        let toolUseID: String
        let stepIndex: Int
        var authorized: Bool
    }

    private(set) var directive: CandidateReviewDirective?
    private(set) var nextStepIndex = 0
    private var reservation: Reservation?
    private var orderedResults: [CandidateReviewStepResult] = []
    private var batchResults: [CandidateReviewBatchResult] = []
    private var blockedReason: String?

    var statusText: String {
        let scope = directive?.stage.isPhase18A == true ? "Phase18A 画面" : "候选审核"
        if let blockedReason { return "\(scope)守卫已阻断：\(blockedReason)" }
        guard let directive else { return "Resolve 画面守卫：未加载 handoff" }
        if nextStepIndex >= directive.steps.count {
            return "候选审核 \(directive.stage.displayName) 已完成；等待 canonical Bridge 回读"
        }
        let step = directive.steps[nextStepIndex]
        if let reservation {
            return reservation.authorized
                ? "候选审核 #\(step.sequence)/\(directive.steps.count) 已放行，等待 Resolve readback"
                : "候选审核 #\(step.sequence)/\(directive.steps.count) 等待人工允许一次"
        }
        return "候选审核就绪：\(directive.stage.displayName) #\(step.sequence)/\(directive.steps.count) \(step.tool).\(step.action)"
    }

    @discardableResult
    mutating func configure(_ next: CandidateReviewDirective?) -> Bool {
        guard next != directive else { return false }
        directive = next
        nextStepIndex = 0
        reservation = nil
        orderedResults = []
        batchResults = []
        blockedReason = nil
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
        guard let directive else { return .notApplicable }
        guard currentNextAction == directive.stage.boundaryNextAction else {
            return isResolve
                ? .denied("Resolve 画面 handoff 与当前 next_action 不一致")
                : .notApplicable
        }
        guard directive.runID == currentRunID else {
            return isResolve ? .denied("Resolve 调用与当前候选审核 run 不匹配") : .notApplicable
        }
        guard currentExecutionRunID == directive.runID,
              currentExecutionKind == directive.kind else {
            return isResolve
                ? .denied("本轮未注入当前 canonical 候选审核 handoff，请在下一轮执行")
                : .notApplicable
        }
        if let blockedReason { return .denied(blockedReason) }
        guard nextStepIndex < directive.steps.count else {
            return isResolve ? .denied("当前候选审核阶段已完成，等待 canonical Bridge 回读") : .notApplicable
        }
        guard isResolve else { return .notApplicable }
        guard reservation == nil else { return .denied("上一条候选审核工具调用尚未完成 readback") }

        let expected = directive.steps[nextStepIndex]
        guard toolName == Self.serverPrefix + expected.tool,
              Self.action(in: toolInput) == expected.action,
              Self.params(in: toolInput) == expected.params else {
            return .denied("工具调用不是候选审核 handoff 的精确下一步 #\(expected.sequence)")
        }
        guard let toolUseID, !toolUseID.isEmpty else {
            return .denied("候选审核工具调用缺少 tool_use_id")
        }
        if Self.requiresHumanApproval(expected), decision.classification != .requireApproval {
            return .denied("候选审核写入/抓帧步骤必须进入人工允许一次")
        }
        reservation = Reservation(
            permissionID: permissionID,
            toolUseID: toolUseID,
            stepIndex: nextStepIndex,
            authorized: false
        )
        return .reserved(sequence: expected.sequence, total: directive.steps.count)
    }

    mutating func authorize(permissionID: UUID) -> Bool {
        guard var reservation,
              reservation.permissionID == permissionID,
              !reservation.authorized else { return false }
        reservation.authorized = true
        self.reservation = reservation
        return true
    }

    mutating func cancel(permissionID: UUID) {
        guard reservation?.permissionID == permissionID else { return }
        reservation = nil
    }

    mutating func sessionDidReset() {
        guard let reservation,
              reservation.authorized,
              let directive,
              reservation.stepIndex < directive.steps.count else {
            self.reservation = nil
            return
        }
        let action = directive.steps[reservation.stepIndex].action
        if Self.hasUnknownSideEffectWhenReadbackMissing(action) {
            blockedReason = "会话在 \(action) readback 前结束，审核副本状态未知"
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
              reservation.stepIndex == nextStepIndex,
              nextStepIndex < directive.steps.count else { return .ignored }
        let step = directive.steps[nextStepIndex]
        guard toolName == Self.serverPrefix + step.tool else { return .ignored }

        if state != .succeeded {
            self.reservation = nil
            if Self.hasUnknownSideEffectWhenReadbackMissing(step.action) {
                return block("\(step.tool).\(step.action) 未返回成功证据，审核副本状态未知")
            }
            return .retry(sequence: step.sequence, total: directive.steps.count)
        }
        guard let result, Self.verify(step: step, result: result, directive: directive) else {
            self.reservation = nil
            return block("步骤 #\(step.sequence) 的 Resolve readback 与候选审核 handoff 不一致")
        }

        if directive.stage.usesBatchResults {
            guard let batchID = step.batchID else {
                self.reservation = nil
                return block("候选审核 batch 身份缺失")
            }
            batchResults.append(CandidateReviewBatchResult(
                batchID: batchID,
                tool: step.tool,
                action: step.action,
                result: result
            ))
        } else {
            orderedResults.append(CandidateReviewStepResult(
                sequence: step.sequence,
                tool: step.tool,
                action: step.action,
                result: result
            ))
        }
        self.reservation = nil
        nextStepIndex += 1
        guard nextStepIndex == directive.steps.count else {
            return .advanced(sequence: step.sequence, total: directive.steps.count)
        }

        if directive.stage.usesBatchResults {
            return .completed(.batch(
                directive.stage,
                CandidateReviewBatchExecution(
                    schemaVersion: 1,
                    handoff: directive.handoff,
                    batchResults: batchResults
                )
            ))
        }
        return .completed(.ordered(
            directive.stage,
            CandidateReviewOrderedExecution(
                schemaVersion: 1,
                handoff: directive.handoff,
                results: orderedResults
            )
        ))
    }

    private mutating func block(_ reason: String) -> CompletionDisposition {
        blockedReason = reason
        return .blocked(reason)
    }

    private static func verify(
        step: CandidateReviewExecutableStep,
        result: JSONValue,
        directive: CandidateReviewDirective
    ) -> Bool {
        guard case .object(let object) = result else { return false }
        switch (step.tool, step.action) {
        case ("resolve_control", "launch"):
            return bool("success", in: object) == true
        case ("project_manager", "get_current"):
            return nonempty("id", in: object) != nil && nonempty("name", in: object) != nil
        case ("timeline", "list"):
            return object["timelines"] != nil || object["count"] != nil
        case ("timeline", "get_current"):
            return nonempty("id", in: object) != nil && nonempty("name", in: object) != nil
        case ("timeline", "probe_timeline_structure"):
            return (nonempty("timeline_id", in: object) ?? nonempty("id", in: object)) != nil
                && (nonempty("timeline_name", in: object) ?? nonempty("name", in: object)) != nil
                && object["tracks"] != nil
        case ("timeline", "get_track_count"):
            return integer("count", in: object) != nil
        case ("timeline", "get_setting"):
            guard case .object? = object["settings"] else { return false }
            return true
        case ("media_pool", "phase18a_inventory_snapshot"):
            guard nonempty("media_pool_id", in: object) != nil,
                  case .array? = object["clips"] else { return false }
            return true
        case ("timeline", "candidate_review_capture"):
            return bool("success", in: object) == true
                && object["kind"] == .string("candidate_review_capture_receipt")
                && matchesReviewTimeline(object, directive: directive)
                && arrayCount("candidates", in: object) == integer("candidate_count", in: object)
        case ("timeline", "candidate_review_apply_repairs"):
            return bool("success", in: object) == true
                && object["kind"] == .string("candidate_review_repair_receipt")
                && object["status"] == .string("repaired_frames_verified")
                && matchesReviewTimeline(object, directive: directive)
                && arrayCount("candidates", in: object) == integer("candidate_count", in: object)
        case ("timeline", "phase18a_picture_capture"):
            return bool("success", in: object) == true
                && object["kind"] == .string("phase18a_picture_capture_receipt")
                && matchesReviewTimeline(object, directive: directive)
                && arrayCount("items", in: object) == integer("item_count", in: object)
        case ("timeline", "phase18a_apply_picture_repairs"):
            return bool("success", in: object) == true
                && object["kind"] == .string("phase18a_picture_repair_receipt")
                && object["status"] == .string("repaired_frames_verified")
                && matchesReviewTimeline(object, directive: directive)
                && arrayCount("items", in: object) == integer("item_count", in: object)
        case ("timeline", "duplicate"), ("timeline", "set_current"),
             ("timeline", "add_track"), ("media_pool", "append_to_timeline"):
            return bool("success", in: object) == true
        default:
            return false
        }
    }

    private static func matchesReviewTimeline(
        _ object: [String: JSONValue],
        directive: CandidateReviewDirective
    ) -> Bool {
        guard let expectedID = directive.duplicateTimelineID,
              let expectedName = directive.duplicateTimelineName else { return false }
        return object["timeline_id"] == .string(expectedID)
            && object["timeline_name"] == .string(expectedName)
    }

    private static func requiresHumanApproval(_ step: CandidateReviewExecutableStep) -> Bool {
        [
            "launch", "duplicate", "set_current", "add_track", "append_to_timeline",
            "candidate_review_capture", "candidate_review_apply_repairs",
            "phase18a_picture_capture", "phase18a_apply_picture_repairs",
        ].contains(step.action)
    }

    private static func hasUnknownSideEffectWhenReadbackMissing(_ action: String) -> Bool {
        [
            "duplicate", "add_track", "append_to_timeline",
            "candidate_review_capture", "candidate_review_apply_repairs",
            "phase18a_picture_capture", "phase18a_apply_picture_repairs",
        ].contains(action)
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

    private static func nonempty(_ key: String, in object: [String: JSONValue]) -> String? {
        guard case .string(let value)? = object[key], !value.isEmpty else { return nil }
        return value
    }

    private static func bool(_ key: String, in object: [String: JSONValue]) -> Bool? {
        guard case .bool(let value)? = object[key] else { return nil }
        return value
    }

    private static func integer(_ key: String, in object: [String: JSONValue]) -> Int? {
        guard case .number(let value)? = object[key],
              value.isFinite, value.rounded() == value else { return nil }
        return Int(value)
    }

    private static func arrayCount(_ key: String, in object: [String: JSONValue]) -> Int? {
        guard case .array(let value)? = object[key] else { return nil }
        return value.count
    }
}
