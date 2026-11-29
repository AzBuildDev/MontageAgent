import Foundation
import XCTest
@testable import MontageAgent

final class Phase18AExecutionGuardTests: XCTestCase {
    private let runID = "run-phase18a-guard"
    private let duplicateID = "timeline-duplicate"
    private let duplicateName = "Montage Duplicate"

    private func handoff() -> Phase18ALiveHandoff {
        let current: JSONValue = .object([
            "action": .string("get_current"),
            "timeline_id": .string(duplicateID),
            "timeline_name": .string(duplicateName),
        ])
        let steps = [
            Phase18ALiveRequestStep(
                sequence: 1, tool: "timeline", action: "set_current",
                targetTimelineID: duplicateID,
                params: .object(["index": .number(2)]),
                expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 2, tool: "timeline", action: "get_current",
                targetTimelineID: duplicateID,
                params: .object([:]), expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 3, tool: "timeline", action: "get_current",
                targetTimelineID: duplicateID,
                params: .object([:]), expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 4, tool: "timeline", action: "add_track",
                targetTimelineID: duplicateID,
                params: .object([
                    "track_type": .string("video"),
                    "options": .object(["index": .number(2)]),
                ]),
                expectedReadback: nil, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 5, tool: "timeline", action: "get_track_count",
                targetTimelineID: duplicateID,
                params: .object(["track_type": .string("video")]),
                expectedReadback: .object([
                    "action": .string("get_track_count"),
                    "track_type": .string("video"),
                    "count": .number(2),
                ]),
                readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 6, tool: "timeline", action: "get_current",
                targetTimelineID: duplicateID,
                params: .object([:]), expectedReadback: current, readbackRequired: true
            ),
            Phase18ALiveRequestStep(
                sequence: 7, tool: "media_pool", action: "append_to_timeline",
                targetTimelineID: duplicateID,
                params: .object([
                    "clip_infos": .array([.object([
                        "media_pool_item_id": .string("mpi-1"),
                        "start_frame": .number(10),
                        "end_frame": .number(20),
                        "record_frame": .number(0),
                        "track_index": .number(2),
                        "media_type": .number(1),
                        "record_frame_mode": .string("relative"),
                    ])]),
                    "end_frame_semantics": .string("exclusive"),
                ]),
                expectedReadback: nil, readbackRequired: true
            ),
        ]
        return Phase18ALiveHandoff(
            schemaVersion: 1,
            kind: "phase18a_live_execution_handoff",
            runID: runID,
            manifestSHA256: String(repeating: "a", count: 64),
            executionContext: "production",
            useContext: "production",
            resolveMediaInventorySHA256: String(repeating: "b", count: 64),
            boundResolveEditPlanSHA256: String(repeating: "c", count: 64),
            resolveExecutionRequestSHA256: String(repeating: "d", count: 64),
            resolveExecutionReceiptSHA256: String(repeating: "e", count: 64),
            originalTimelineID: "timeline-original",
            originalTimelineName: "Original",
            duplicateTimelineID: duplicateID,
            duplicateTimelineName: duplicateName,
            requestSteps: steps,
            approvalPolicy: Phase18AApprovalPolicy(
                humanApprovalRequired: true,
                ephemeralConfirmTokenRequiredAtExecution: true,
                confirmTokenPersisted: false,
                timelineVersioningRequired: true
            ),
            requiresExplicitHumanConfirmation: true,
            ephemeralConfirmTokenRequired: true,
            confirmTokenPersisted: false,
            liveExecutor: "davinci-resolve-pro"
        )
    }

    private func input(action: String, params: JSONValue = .object([:])) -> JSONValue {
        .object(["action": .string(action), "params": params])
    }

    private func decision(toolName: String, action: String, params: [String: Any] = [:]) -> ClaudeToolRiskDecision {
        ClaudeToolRiskPolicy.classify(
            toolName: toolName,
            toolInput: ["action": action, "params": params],
            workspaceRoot: "/tmp"
        )
    }

    private func evidence(
        success: Bool? = nil,
        timelineID: String? = nil,
        timelineName: String? = nil,
        count: Int? = nil,
        operationName: String? = nil,
        operationVerified: Bool? = nil,
        verificationStatus: String? = nil
    ) -> Phase18AResolveResultEvidence {
        Phase18AResolveResultEvidence(
            success: success,
            timelineID: timelineID,
            timelineName: timelineName,
            count: count,
            verifiedOperationName: operationName,
            operationVerified: operationVerified,
            verificationStatus: verificationStatus
        )
    }

    private func reserveAndAuthorize(
        _ guardState: inout Phase18AExecutionGuard,
        step: Phase18ALiveRequestStep,
        permissionID: UUID,
        toolUseID: String
    ) {
        let toolName = step.tool == "timeline"
            ? Phase18AExecutionGuard.timelineToolName
            : Phase18AExecutionGuard.mediaPoolToolName
        let anyParams = try! XCTUnwrap(jsonObject(step.params ?? .object([:])))
        let result = guardState.reserve(
            permissionID: permissionID,
            toolUseID: toolUseID,
            toolName: toolName,
            toolInput: input(action: step.action, params: step.params ?? .object([:])),
            decision: decision(toolName: toolName, action: step.action, params: anyParams),
            currentRunID: runID,
            currentNextAction: Phase18AExecutionGuard.boundaryNextAction,
            currentExecutionHandoffRunID: runID
        )
        XCTAssertEqual(result, .reserved(sequence: step.sequence, total: 7))
        XCTAssertTrue(guardState.authorize(permissionID: permissionID))
    }

    private func jsonObject(_ value: JSONValue) -> [String: Any]? {
        guard let data = try? JSONEncoder().encode(value) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    func testExactSevenStepChainAdvancesOnlyAfterMatchingResults() {
        let handoff = handoff()
        var guardState = Phase18AExecutionGuard()
        XCTAssertTrue(guardState.configure(handoff))

        for step in handoff.requestSteps {
            let permissionID = UUID()
            let toolUseID = "toolu-\(step.sequence)"
            reserveAndAuthorize(&guardState, step: step, permissionID: permissionID, toolUseID: toolUseID)
            let resultEvidence: Phase18AResolveResultEvidence
            switch step.action {
            case "set_current", "add_track":
                resultEvidence = evidence(success: true)
            case "get_current":
                resultEvidence = evidence(timelineID: duplicateID, timelineName: duplicateName)
            case "get_track_count":
                resultEvidence = evidence(count: 2)
            case "append_to_timeline":
                resultEvidence = evidence(
                    success: true, count: 1,
                    operationName: "media_pool.append_to_timeline",
                    operationVerified: true,
                    verificationStatus: "readback_verified"
                )
            default:
                XCTFail("unexpected action")
                return
            }
            let toolName = step.tool == "timeline"
                ? Phase18AExecutionGuard.timelineToolName
                : Phase18AExecutionGuard.mediaPoolToolName
            let completion = guardState.complete(
                toolUseID: toolUseID,
                toolName: toolName,
                state: .succeeded,
                evidence: resultEvidence
            )
            if step.sequence == handoff.requestSteps.count {
                XCTAssertEqual(completion, .completed(total: 7))
            } else {
                XCTAssertEqual(completion, .advanced(sequence: step.sequence, total: 7))
            }
        }
        XCTAssertTrue(guardState.statusText.contains("assembly 已完成 7/7"))
    }

    func testExactChainReturnsFullRawAssemblyExecutionWhenRuntimeSuppliesResults() {
        let handoff = handoff()
        var guardState = Phase18AExecutionGuard()
        guardState.configure(handoff)

        for step in handoff.requestSteps {
            let permissionID = UUID()
            let toolUseID = "raw-\(step.sequence)"
            reserveAndAuthorize(
                &guardState,
                step: step,
                permissionID: permissionID,
                toolUseID: toolUseID
            )
            let resultEvidence: Phase18AResolveResultEvidence
            let raw: JSONValue
            switch step.action {
            case "set_current", "add_track":
                resultEvidence = evidence(success: true)
                raw = .object(["success": .bool(true)])
            case "get_current":
                resultEvidence = evidence(timelineID: duplicateID, timelineName: duplicateName)
                raw = .object(["id": .string(duplicateID), "name": .string(duplicateName)])
            case "get_track_count":
                resultEvidence = evidence(count: 2)
                raw = .object(["count": .number(2)])
            case "append_to_timeline":
                resultEvidence = evidence(
                    success: true,
                    count: 1,
                    operationName: "media_pool.append_to_timeline",
                    operationVerified: true,
                    verificationStatus: "readback_verified"
                )
                raw = .object([
                    "success": .bool(true),
                    "count": .number(1),
                    "items": .array([.object(["timeline_item_id": .string("item-real-1")])]),
                    "verified_operation": .object([
                        "name": .string("media_pool.append_to_timeline"),
                        "verified": .bool(true),
                        "verification_status": .string("readback_verified"),
                    ]),
                ])
            default:
                return XCTFail("unexpected action")
            }
            let toolName = step.tool == "timeline"
                ? Phase18AExecutionGuard.timelineToolName
                : Phase18AExecutionGuard.mediaPoolToolName
            let completion = guardState.complete(
                toolUseID: toolUseID,
                toolName: toolName,
                state: .succeeded,
                evidence: resultEvidence,
                result: raw
            )
            if step.sequence == handoff.requestSteps.count {
                guard case .completedExecution(let execution) = completion else {
                    return XCTFail("the final readback must publish the closed raw execution")
                }
                XCTAssertEqual(execution.handoff, handoff)
                XCTAssertEqual(execution.results.map(\.sequence), Array(1...7))
                XCTAssertEqual(execution.results.last?.result, raw)
            }
        }
    }

    func testWrongParamsAndOutOfOrderReadAreDenied() {
        var guardState = Phase18AExecutionGuard()
        guardState.configure(handoff())
        let writeDecision = decision(
            toolName: Phase18AExecutionGuard.timelineToolName,
            action: "set_current",
            params: ["index": 3]
        )
        XCTAssertEqual(
            guardState.reserve(
                permissionID: UUID(), toolUseID: "toolu-wrong",
                toolName: Phase18AExecutionGuard.timelineToolName,
                toolInput: input(action: "set_current", params: .object(["index": .number(3)])),
                decision: writeDecision,
                currentRunID: runID,
                currentNextAction: Phase18AExecutionGuard.boundaryNextAction,
                currentExecutionHandoffRunID: runID
            ),
            .denied("工具调用不是 Phase18A handoff 的精确下一步 #1")
        )

        let readDecision = decision(
            toolName: Phase18AExecutionGuard.timelineToolName,
            action: "get_current"
        )
        XCTAssertEqual(
            guardState.reserve(
                permissionID: UUID(), toolUseID: "toolu-read",
                toolName: Phase18AExecutionGuard.timelineToolName,
                toolInput: input(action: "get_current"),
                decision: readDecision,
                currentRunID: runID,
                currentNextAction: Phase18AExecutionGuard.boundaryNextAction,
                currentExecutionHandoffRunID: runID
            ),
            .denied("工具调用不是 Phase18A handoff 的精确下一步 #1")
        )
    }

    func testLoadedHandoffCannotExecuteInsideTurnThatDidNotReceiveIt() {
        var guardState = Phase18AExecutionGuard()
        guardState.configure(handoff())

        let result = guardState.reserve(
            permissionID: UUID(),
            toolUseID: "toolu-same-turn",
            toolName: Phase18AExecutionGuard.timelineToolName,
            toolInput: input(action: "set_current", params: .object(["index": .number(2)])),
            decision: decision(
                toolName: Phase18AExecutionGuard.timelineToolName,
                action: "set_current",
                params: ["index": 2]
            ),
            currentRunID: runID,
            currentNextAction: Phase18AExecutionGuard.boundaryNextAction,
            currentExecutionHandoffRunID: nil
        )

        XCTAssertEqual(
            result,
            .denied("本轮未注入 canonical Phase18A handoff，请在下一轮开始执行")
        )
    }

    func testNoHandoffDeniesResolveWriteButLeavesReadOnlyInspectionOutsideGuard() {
        var guardState = Phase18AExecutionGuard()
        let write = guardState.reserve(
            permissionID: UUID(), toolUseID: "toolu-write",
            toolName: Phase18AExecutionGuard.timelineToolName,
            toolInput: input(action: "set_current", params: .object(["index": .number(2)])),
            decision: decision(
                toolName: Phase18AExecutionGuard.timelineToolName,
                action: "set_current", params: ["index": 2]
            ),
            currentRunID: runID,
            currentNextAction: Phase18AExecutionGuard.boundaryNextAction,
            currentExecutionHandoffRunID: runID
        )
        XCTAssertEqual(write, .denied("请先从 canonical Bridge 构建 Phase18A live handoff"))

        let read = guardState.reserve(
            permissionID: UUID(), toolUseID: "toolu-read",
            toolName: Phase18AExecutionGuard.timelineToolName,
            toolInput: input(action: "get_current"),
            decision: decision(toolName: Phase18AExecutionGuard.timelineToolName, action: "get_current"),
            currentRunID: runID,
            currentNextAction: Phase18AExecutionGuard.boundaryNextAction,
            currentExecutionHandoffRunID: runID
        )
        XCTAssertEqual(read, .notApplicable)
    }

    func testMismatchedReadbackBlocksAndCannotAdvance() {
        let handoff = handoff()
        var guardState = Phase18AExecutionGuard()
        guardState.configure(handoff)

        let firstID = UUID()
        reserveAndAuthorize(&guardState, step: handoff.requestSteps[0], permissionID: firstID, toolUseID: "toolu-1")
        XCTAssertEqual(
            guardState.complete(
                toolUseID: "toolu-1", toolName: Phase18AExecutionGuard.timelineToolName,
                state: .succeeded, evidence: evidence(success: true)
            ),
            .advanced(sequence: 1, total: 7)
        )

        let secondID = UUID()
        reserveAndAuthorize(&guardState, step: handoff.requestSteps[1], permissionID: secondID, toolUseID: "toolu-2")
        XCTAssertEqual(
            guardState.complete(
                toolUseID: "toolu-2", toolName: Phase18AExecutionGuard.timelineToolName,
                state: .succeeded,
                evidence: evidence(timelineID: "timeline-original", timelineName: "Original")
            ),
            .blocked("步骤 #2 的 Resolve readback 与 handoff 不一致")
        )
        XCTAssertTrue(guardState.statusText.contains("已阻断"))
    }

    func testFailedReadCanRetryButFailedMutationBlocks() {
        let handoff = handoff()
        var readGuard = Phase18AExecutionGuard()
        readGuard.configure(handoff)
        let firstID = UUID()
        reserveAndAuthorize(&readGuard, step: handoff.requestSteps[0], permissionID: firstID, toolUseID: "toolu-1")
        _ = readGuard.complete(
            toolUseID: "toolu-1", toolName: Phase18AExecutionGuard.timelineToolName,
            state: .succeeded, evidence: evidence(success: true)
        )
        let readID = UUID()
        reserveAndAuthorize(&readGuard, step: handoff.requestSteps[1], permissionID: readID, toolUseID: "toolu-2")
        XCTAssertEqual(
            readGuard.complete(
                toolUseID: "toolu-2", toolName: Phase18AExecutionGuard.timelineToolName,
                state: .failed, evidence: nil
            ),
            .retry(sequence: 2, total: 7)
        )

        var writeGuard = Phase18AExecutionGuard()
        writeGuard.configure(handoff)
        let writeID = UUID()
        reserveAndAuthorize(&writeGuard, step: handoff.requestSteps[0], permissionID: writeID, toolUseID: "toolu-write")
        XCTAssertEqual(
            writeGuard.complete(
                toolUseID: "toolu-write", toolName: Phase18AExecutionGuard.timelineToolName,
                state: .failed, evidence: nil
            ),
            .blocked("写步骤 #1 未返回成功证据，Resolve 状态未知")
        )
    }

    func testSessionResetAfterAllowBlocksUnknownResult() {
        let handoff = handoff()
        var guardState = Phase18AExecutionGuard()
        guardState.configure(handoff)
        let permissionID = UUID()
        reserveAndAuthorize(&guardState, step: handoff.requestSteps[0], permissionID: permissionID, toolUseID: "toolu-reset")
        guardState.sessionDidReset()
        XCTAssertTrue(guardState.statusText.contains("Resolve 状态未知"))
    }

    func testResolveEvidenceExtractorKeepsOnlyRequiredFields() throws {
        let appendJSON = #"{"success":true,"count":1,"items":[{"timeline_item_id":"secret-large-item"}],"verified_operation":{"name":"media_pool.append_to_timeline","verified":true,"verification_status":"readback_verified"}}"#
        let append = try XCTUnwrap(Phase18AResolveResultEvidence.extract(
            from: appendJSON,
            toolName: Phase18AExecutionGuard.mediaPoolToolName
        ))
        XCTAssertEqual(append.success, true)
        XCTAssertEqual(append.count, 1)
        XCTAssertEqual(append.verifiedOperationName, "media_pool.append_to_timeline")
        XCTAssertEqual(append.operationVerified, true)
        XCTAssertEqual(append.verificationStatus, "readback_verified")

        let current = try XCTUnwrap(Phase18AResolveResultEvidence.extract(
            from: #"{"id":"timeline-duplicate","name":"Montage Duplicate","start_frame":0}"#,
            toolName: Phase18AExecutionGuard.timelineToolName
        ))
        XCTAssertEqual(current.timelineID, duplicateID)
        XCTAssertEqual(current.timelineName, duplicateName)
        XCTAssertNil(current.success)
        XCTAssertNil(Phase18AResolveResultEvidence.extract(from: appendJSON, toolName: "Bash"))
    }
}
