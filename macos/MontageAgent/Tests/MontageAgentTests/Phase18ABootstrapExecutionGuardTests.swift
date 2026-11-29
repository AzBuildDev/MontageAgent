import Foundation
import XCTest
@testable import MontageAgent

final class Phase18ABootstrapExecutionGuardTests: XCTestCase {
    private let runID = "run-phase18a-bootstrap"
    private let manifestSHA = String(repeating: "a", count: 64)
    private let planID = "plan-bootstrap"
    private let originalID = "timeline-original"
    private let duplicateID = "timeline-real-duplicate"

    private var policy: Phase18AApprovalPolicy {
        Phase18AApprovalPolicy(
            humanApprovalRequired: true,
            ephemeralConfirmTokenRequiredAtExecution: true,
            confirmTokenPersisted: false,
            timelineVersioningRequired: true
        )
    }

    private func step(
        _ sequence: Int,
        _ tool: String,
        _ action: String,
        target: String? = nil,
        params: JSONValue = .object([:])
    ) -> Phase18ABootstrapRequestStep {
        Phase18ABootstrapRequestStep(
            sequence: sequence,
            tool: tool,
            action: action,
            targetTimelineID: target,
            params: params,
            readbackRequired: true
        )
    }

    private func bootstrapHandoff() -> Phase18ABootstrapHandoff {
        Phase18ABootstrapHandoff(
            schemaVersion: 1,
            kind: "phase18a_bootstrap_handoff",
            runID: runID,
            manifestSHA256: manifestSHA,
            executionContext: "production",
            planID: planID,
            requestSteps: [
                step(1, "resolve_control", "launch"),
                step(2, "project_manager", "get_current"),
                step(3, "timeline", "list"),
                step(4, "timeline", "get_current"),
                step(5, "timeline", "probe_timeline_structure", params: .object([
                    "track_types": .array([.string("video"), .string("audio"), .string("subtitle")]),
                    "include_markers": .bool(false),
                    "include_clip_properties": .bool(false),
                ])),
            ],
            approvalPolicy: policy,
            requiresExplicitHumanConfirmation: true,
            liveExecutor: "davinci-resolve-pro"
        )
    }

    private func duplicateHandoff() -> Phase18ADuplicateHandoff {
        let duplicateName = "Original \(planID)"
        let intentStep = Phase18ALiveRequestStep(
            sequence: 1,
            tool: "timeline",
            action: "duplicate",
            targetTimelineID: originalID,
            params: .object(["name": .string(duplicateName)]),
            expectedReadback: nil,
            readbackRequired: true
        )
        let intent = Phase18ADuplicateIntent(
            schemaVersion: 1,
            requestKind: "duplicate_intent",
            status: "duplicate_intent",
            planID: planID,
            originalTimelineID: originalID,
            originalTimelineName: "Original",
            requestedDuplicateName: duplicateName,
            steps: [intentStep],
            resolveExecutionRequestSHA256: String(repeating: "b", count: 64)
        )
        return Phase18ADuplicateHandoff(
            schemaVersion: 1,
            kind: "phase18a_duplicate_execution_handoff",
            runID: runID,
            manifestSHA256: manifestSHA,
            executionContext: "production",
            planID: planID,
            project: Phase18AResolveProject(projectID: "project-1", projectName: "Project"),
            originalTimeline: Phase18ATimelineSnapshot(
                timelineID: originalID,
                timelineName: "Original",
                timelineIndex: 1,
                timelineStartFrame: 0,
                tracks: .array([]),
                snapshotSHA256: String(repeating: "c", count: 64)
            ),
            duplicateIntent: intent,
            requestSteps: [
                step(1, "timeline", "get_current", target: originalID),
                step(2, "timeline", "duplicate", target: originalID, params: .object(["name": .string(duplicateName)])),
                step(3, "timeline", "list"),
                step(4, "timeline", "get_current"),
                step(5, "timeline", "probe_timeline_structure", params: .object([
                    "track_types": .array([.string("video"), .string("audio"), .string("subtitle")]),
                    "include_markers": .bool(false),
                    "include_clip_properties": .bool(false),
                ])),
                step(6, "timeline", "get_setting", params: .object(["name": .string("")])),
                step(7, "media_pool", "phase18a_inventory_snapshot"),
            ],
            approvalPolicy: policy,
            requiresExplicitHumanConfirmation: true,
            liveExecutor: "davinci-resolve-pro"
        )
    }

    private func input(_ step: Phase18ABootstrapRequestStep) -> JSONValue {
        .object(["action": .string(step.action), "params": step.params])
    }

    private func decision(for step: Phase18ABootstrapRequestStep) -> ClaudeToolRiskDecision {
        let data = try! JSONEncoder().encode(step.params)
        let params = try! XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        return ClaudeToolRiskPolicy.classify(
            toolName: Phase18ABootstrapExecutionGuard.serverPrefix + step.tool,
            toolInput: ["action": step.action, "params": params],
            workspaceRoot: "/tmp"
        )
    }

    private func reserveAndAuthorize(
        _ guardState: inout Phase18ABootstrapExecutionGuard,
        directive: Phase18ABootstrapDirective,
        step: Phase18ABootstrapRequestStep,
        toolUseID: String
    ) {
        let permissionID = UUID()
        XCTAssertEqual(
            guardState.reserve(
                permissionID: permissionID,
                toolUseID: toolUseID,
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + step.tool,
                toolInput: input(step),
                decision: decision(for: step),
                currentRunID: runID,
                currentNextAction: Phase18ABootstrapExecutionGuard.boundaryNextAction,
                currentExecutionRunID: runID,
                currentExecutionKind: directiveKind(directive)
            ),
            .reserved(sequence: step.sequence, total: directiveSteps(directive).count)
        )
        XCTAssertTrue(guardState.authorize(permissionID: permissionID))
    }

    private func directiveKind(_ directive: Phase18ABootstrapDirective) -> String {
        switch directive {
        case .bootstrap(let handoff): handoff.kind
        case .duplicate(let handoff): handoff.kind
        }
    }

    private func directiveSteps(_ directive: Phase18ABootstrapDirective) -> [Phase18ABootstrapRequestStep] {
        switch directive {
        case .bootstrap(let handoff): handoff.requestSteps
        case .duplicate(let handoff): handoff.requestSteps
        }
    }

    private func bootstrapResult(sequence: Int) -> JSONValue {
        switch sequence {
        case 1:
            return .object(["success": .bool(true)])
        case 2:
            return .object(["id": .string("project-1"), "name": .string("Project")])
        case 3:
            return timelineList(includeDuplicate: false)
        case 4:
            return current(id: originalID, name: "Original")
        default:
            return structure(id: originalID, name: "Original")
        }
    }

    private func duplicateResult(sequence: Int) -> JSONValue {
        switch sequence {
        case 1:
            return current(id: originalID, name: "Original")
        case 2:
            return .object(["success": .bool(true), "name": .string("Original \(planID)")])
        case 3:
            return timelineList(includeDuplicate: true)
        case 4:
            return current(id: duplicateID, name: "Original \(planID)")
        case 5:
            return structure(id: duplicateID, name: "Original \(planID)")
        case 6:
            return .object(["settings": .object(["timelineFrameRate": .string("30")])])
        default:
            return .object(["media_pool_id": .string("pool-1"), "clips": .array([])])
        }
    }

    private func current(id: String, name: String) -> JSONValue {
        .object(["id": .string(id), "name": .string(name)])
    }

    private func structure(id: String, name: String) -> JSONValue {
        .object(["id": .string(id), "name": .string(name), "tracks": .object([:])])
    }

    private func timelineList(includeDuplicate: Bool) -> JSONValue {
        var rows: [JSONValue] = [.object([
            "id": .string(originalID), "name": .string("Original"), "index": .number(1),
        ])]
        if includeDuplicate {
            rows.append(.object([
                "id": .string(duplicateID),
                "name": .string("Original \(planID)"),
                "index": .number(2),
            ]))
        }
        return .object(["timelines": .array(rows)])
    }

    func testBootstrapFiveStepsRequireLaunchApprovalAndCompleteWithClosedResults() {
        let handoff = bootstrapHandoff()
        let directive = Phase18ABootstrapDirective.bootstrap(handoff)
        var guardState = Phase18ABootstrapExecutionGuard()
        XCTAssertTrue(guardState.configure(directive))
        XCTAssertEqual(decision(for: handoff.requestSteps[0]).classification, .requireApproval)

        for step in handoff.requestSteps {
            let toolUseID = "bootstrap-\(step.sequence)"
            reserveAndAuthorize(&guardState, directive: directive, step: step, toolUseID: toolUseID)
            let completion = guardState.complete(
                toolUseID: toolUseID,
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + step.tool,
                state: .succeeded,
                result: bootstrapResult(sequence: step.sequence)
            )
            if step.sequence == 5 {
                guard case .completed(.preflight(let execution)) = completion else {
                    return XCTFail("bootstrap must produce the preflight completion")
                }
                XCTAssertEqual(execution.handoff, handoff)
                XCTAssertEqual(execution.results.map(\.sequence), [1, 2, 3, 4, 5])
            } else {
                XCTAssertEqual(completion, .advanced(sequence: step.sequence, total: 5))
            }
        }
    }

    func testDuplicateSevenStepsUseOnlyListReadbackForRealID() {
        let handoff = duplicateHandoff()
        let directive = Phase18ABootstrapDirective.duplicate(handoff)
        var guardState = Phase18ABootstrapExecutionGuard()
        XCTAssertTrue(guardState.configure(directive))
        XCTAssertFalse(handoff.duplicateIntent.requestedDuplicateName.contains(duplicateID))

        for step in handoff.requestSteps {
            let toolUseID = "duplicate-\(step.sequence)"
            reserveAndAuthorize(&guardState, directive: directive, step: step, toolUseID: toolUseID)
            let completion = guardState.complete(
                toolUseID: toolUseID,
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + step.tool,
                state: .succeeded,
                result: duplicateResult(sequence: step.sequence)
            )
            if step.sequence == 7 {
                guard case .completed(.duplicate(let execution)) = completion else {
                    return XCTFail("duplicate must produce the duplicate completion")
                }
                XCTAssertEqual(execution.results.count, 7)
                XCTAssertEqual(execution.results[2].result, timelineList(includeDuplicate: true))
            }
        }
    }

    func testSameTurnAndWrongParamsAreDenied() {
        let handoff = bootstrapHandoff()
        let directive = Phase18ABootstrapDirective.bootstrap(handoff)
        let launch = handoff.requestSteps[0]
        var guardState = Phase18ABootstrapExecutionGuard()
        guardState.configure(directive)

        XCTAssertEqual(
            guardState.reserve(
                permissionID: UUID(), toolUseID: "same-turn",
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + launch.tool,
                toolInput: input(launch), decision: decision(for: launch),
                currentRunID: runID,
                currentNextAction: Phase18ABootstrapExecutionGuard.boundaryNextAction,
                currentExecutionRunID: nil,
                currentExecutionKind: nil
            ),
            .denied("本轮未注入当前 canonical Phase18A 副本 handoff，请在下一轮执行")
        )
        XCTAssertEqual(
            guardState.reserve(
                permissionID: UUID(), toolUseID: "wrong-params",
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + launch.tool,
                toolInput: .object(["action": .string("launch"), "params": .object(["unexpected": .bool(true)])]),
                decision: decision(for: launch),
                currentRunID: runID,
                currentNextAction: Phase18ABootstrapExecutionGuard.boundaryNextAction,
                currentExecutionRunID: runID,
                currentExecutionKind: handoff.kind
            ),
            .denied("工具调用不是 Phase18A 副本 handoff 的精确下一步 #1")
        )
    }

    func testDuplicateFailureOrSessionResetAfterApprovalBlocksRepeat() {
        let handoff = duplicateHandoff()
        let directive = Phase18ABootstrapDirective.duplicate(handoff)

        var failed = Phase18ABootstrapExecutionGuard()
        failed.configure(directive)
        reserveAndAuthorize(&failed, directive: directive, step: handoff.requestSteps[0], toolUseID: "read-original")
        _ = failed.complete(
            toolUseID: "read-original",
            toolName: Phase18ABootstrapExecutionGuard.serverPrefix + "timeline",
            state: .succeeded,
            result: duplicateResult(sequence: 1)
        )
        reserveAndAuthorize(&failed, directive: directive, step: handoff.requestSteps[1], toolUseID: "duplicate-failed")
        XCTAssertEqual(
            failed.complete(
                toolUseID: "duplicate-failed",
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + "timeline",
                state: .failed,
                result: nil
            ),
            .blocked("timeline.duplicate 未返回成功证据，副本状态未知")
        )

        var reset = Phase18ABootstrapExecutionGuard()
        reset.configure(directive)
        reserveAndAuthorize(&reset, directive: directive, step: handoff.requestSteps[0], toolUseID: "read-original")
        _ = reset.complete(
            toolUseID: "read-original",
            toolName: Phase18ABootstrapExecutionGuard.serverPrefix + "timeline",
            state: .succeeded,
            result: duplicateResult(sequence: 1)
        )
        reserveAndAuthorize(&reset, directive: directive, step: handoff.requestSteps[1], toolUseID: "duplicate-reset")
        reset.sessionDidReset()
        XCTAssertTrue(reset.statusText.contains("副本状态未知"))
    }

    func testDuplicateListWithAmbiguousRequestedNameBlocksBeforeCurrentRead() {
        let handoff = duplicateHandoff()
        let directive = Phase18ABootstrapDirective.duplicate(handoff)
        var guardState = Phase18ABootstrapExecutionGuard()
        guardState.configure(directive)

        for step in handoff.requestSteps.prefix(2) {
            let id = "before-list-\(step.sequence)"
            reserveAndAuthorize(&guardState, directive: directive, step: step, toolUseID: id)
            _ = guardState.complete(
                toolUseID: id,
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + step.tool,
                state: .succeeded,
                result: duplicateResult(sequence: step.sequence)
            )
        }
        let listStep = handoff.requestSteps[2]
        reserveAndAuthorize(&guardState, directive: directive, step: listStep, toolUseID: "ambiguous-list")
        let ambiguous: JSONValue = .object(["timelines": .array([
            .object(["id": .string(originalID), "name": .string("Original"), "index": .number(1)]),
            .object(["id": .string("duplicate-a"), "name": .string("Original \(planID)"), "index": .number(2)]),
            .object(["id": .string("duplicate-b"), "name": .string("Original \(planID)"), "index": .number(3)]),
        ])])
        XCTAssertEqual(
            guardState.complete(
                toolUseID: "ambiguous-list",
                toolName: Phase18ABootstrapExecutionGuard.serverPrefix + "timeline",
                state: .succeeded,
                result: ambiguous
            ),
            .blocked("步骤 #3 的 Resolve readback 与副本 handoff 不一致")
        )
    }

    func testResolveResultExtractorPreservesObjectOnlyForSupportedDirectTools() {
        let result = Phase18ABootstrapExecutionGuard.extractResolveResult(
            from: #"{"media_pool_id":"pool","clips":[{"file_path":"/private/source.mov"}]}"#,
            toolName: Phase18ABootstrapExecutionGuard.serverPrefix + "media_pool"
        )
        XCTAssertNotNil(result)
        XCTAssertNil(Phase18ABootstrapExecutionGuard.extractResolveResult(
            from: #"{"success":true}"#,
            toolName: "Bash"
        ))
    }

    func testDuplicateHandoffWithPredictedTargetOrExtraParamsIsRejectedAtConfigure() {
        let valid = duplicateHandoff()
        var steps = valid.requestSteps
        steps[2] = step(3, "timeline", "list", target: duplicateID)
        let predictedTarget = Phase18ADuplicateHandoff(
            schemaVersion: valid.schemaVersion,
            kind: valid.kind,
            runID: valid.runID,
            manifestSHA256: valid.manifestSHA256,
            executionContext: valid.executionContext,
            planID: valid.planID,
            project: valid.project,
            originalTimeline: valid.originalTimeline,
            duplicateIntent: valid.duplicateIntent,
            requestSteps: steps,
            approvalPolicy: valid.approvalPolicy,
            requiresExplicitHumanConfirmation: valid.requiresExplicitHumanConfirmation,
            liveExecutor: valid.liveExecutor
        )
        var guardState = Phase18ABootstrapExecutionGuard()
        XCTAssertTrue(guardState.configure(.duplicate(predictedTarget)))
        XCTAssertNil(guardState.directive)
        XCTAssertTrue(guardState.statusText.contains("不符合 production 合约"))

        steps = valid.requestSteps
        steps[6] = step(
            7,
            "media_pool",
            "phase18a_inventory_snapshot",
            params: .object(["unexpected": .bool(true)])
        )
        let extraParams = Phase18ADuplicateHandoff(
            schemaVersion: valid.schemaVersion,
            kind: valid.kind,
            runID: valid.runID,
            manifestSHA256: valid.manifestSHA256,
            executionContext: valid.executionContext,
            planID: valid.planID,
            project: valid.project,
            originalTimeline: valid.originalTimeline,
            duplicateIntent: valid.duplicateIntent,
            requestSteps: steps,
            approvalPolicy: valid.approvalPolicy,
            requiresExplicitHumanConfirmation: valid.requiresExplicitHumanConfirmation,
            liveExecutor: valid.liveExecutor
        )
        XCTAssertTrue(guardState.configure(.duplicate(extraParams)))
        XCTAssertNil(guardState.directive)
    }
}
