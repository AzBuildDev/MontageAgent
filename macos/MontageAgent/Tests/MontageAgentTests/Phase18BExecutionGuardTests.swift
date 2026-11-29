import Foundation
import XCTest
@testable import MontageAgent

final class Phase18BExecutionGuardTests: XCTestCase {
    private let runID = "run-phase18b"

    private func step(
        _ sequence: Int,
        _ server: Phase18BExecutionStep.Server,
        _ tool: String,
        _ action: String,
        _ params: JSONValue = .object([:])
    ) -> Phase18BExecutionStep {
        .init(sequence: sequence, server: server, tool: tool, action: action, params: params)
    }

    private func directive(
        _ steps: [Phase18BExecutionStep],
        kind: String = "phase18b2_grade"
    ) -> Phase18BExecutionDirective {
        let nextAction = kind == "phase18b_delivery"
            ? "attach_delivery_dry_run_artifacts"
            : "await_live_grade_or_visual_qc"
        return .init(
            schemaVersion: 1, kind: kind, runID: runID,
            nextAction: nextAction, steps: steps
        )
    }

    private func input(_ step: Phase18BExecutionStep) -> JSONValue {
        .object([
            "action": .string(step.action),
            step.server == .advanced ? "args" : "params": step.params,
        ])
    }

    private func decision(requiresApproval: Bool) -> ClaudeToolRiskDecision {
        .init(
            classification: requiresApproval ? .requireApproval : .autoAllow,
            server: "davinci-resolve-pro",
            toolName: "fixture",
            action: "fixture",
            target: nil,
            summary: "fixture",
            rule: "fixture",
            requiresRunBinding: true,
            requiresGateBinding: true,
            requiresExecutionVerification: true,
            requiresCanonicalBinding: true,
            denyReason: nil
        )
    }

    private func toolName(_ step: Phase18BExecutionStep) -> String {
        step.server.prefix + step.tool
    }

    func testExactMixedServerSequenceCompletesAndExportsRawLog() throws {
        let steps = [
            step(1, .advanced, "drx", "generate_multi_node", .object(["outputPath": .string("/tmp/look.drx")])),
            step(2, .pro, "timeline", "set_current", .object(["timeline_id": .string("timeline-1")])),
            step(3, .pro, "timeline", "get_current"),
        ]
        let handoff = directive(steps, kind: "phase18b2_prepare")
        var guardState = Phase18BExecutionGuard()
        XCTAssertTrue(guardState.configure(handoff))

        for step in steps {
            let permissionID = UUID()
            let mutation = step.sequence < 3
            XCTAssertEqual(guardState.reserve(
                permissionID: permissionID,
                toolUseID: "tool-\(step.sequence)",
                toolName: toolName(step),
                toolInput: input(step),
                decision: decision(requiresApproval: mutation),
                currentRunID: runID,
                currentNextAction: handoff.nextAction,
                currentExecutionRunID: runID,
                currentExecutionKind: handoff.kind
            ), .reserved(sequence: step.sequence, total: 3, requiresApproval: mutation))
            if mutation {
                XCTAssertTrue(guardState.authorize(permissionID: permissionID))
                XCTAssertFalse(guardState.authorize(permissionID: permissionID))
            }
            let result: JSONValue
            if step.server == .advanced {
                result = .object([
                    "outputPath": .string("/tmp/look.drx"), "bytes": .number(1024),
                    "nodeCount": .number(3), "validated": .bool(true),
                    "nodes": .array([.object([:]), .object([:]), .object([:])]),
                ])
            } else if mutation {
                result = .object(["success": .bool(true), "receipt": .string("ok")])
            } else {
                result = .object(["id": .string("timeline-1"), "name": .string("Edit")])
            }
            let completion = guardState.complete(
                toolUseID: "tool-\(step.sequence)", toolName: toolName(step),
                state: .succeeded, result: result
            )
            if step.sequence < 3 {
                XCTAssertEqual(completion, .advanced(sequence: step.sequence, total: 3))
            } else {
                guard case .completed(let log) = completion else { return XCTFail("expected completed log") }
                XCTAssertEqual(log.entries.map(\.sequence), [1, 2, 3])
                XCTAssertEqual(log.entries.map(\.server), [.advanced, .pro, .pro])
            }
        }

        let data = try guardState.exportLog()
        let exported = try JSONDecoder().decode(Phase18BExecutionLog.self, from: data)
        XCTAssertEqual(exported.runID, runID)
        XCTAssertEqual(exported.entries.map(\.toolUseID), ["tool-1", "tool-2", "tool-3"])
    }

    func testUnknownReorderedAndExtraResolveCallsFailClosed() {
        let expected = step(1, .pro, "timeline", "get_current")
        let handoff = directive([expected])

        for (name, input): (String, JSONValue) in [
            (Phase18BExecutionStep.Server.pro.prefix + "timeline", .object(["action": .string("get_transcript"), "params": .object([:])])),
            (Phase18BExecutionStep.Server.advanced.prefix + "drx", .object(["action": .string("generate_multi_node"), "params": .object([:])])),
            (Phase18BExecutionStep.Server.pro.prefix + "unknown", input(expected)),
        ] {
            var guardState = Phase18BExecutionGuard()
            guardState.configure(handoff)
            guard case .denied = guardState.reserve(
                permissionID: UUID(), toolUseID: UUID().uuidString, toolName: name,
                toolInput: input, decision: decision(requiresApproval: false),
                currentRunID: runID, currentNextAction: handoff.nextAction,
                currentExecutionRunID: runID, currentExecutionKind: handoff.kind
            ) else { return XCTFail("unexpected Resolve call must be denied") }
        }
    }

    func testMutationRequiresOneTimeApprovalAndRejectsDuplicateToolUseID() {
        let write = step(1, .pro, "timeline_item_color", "safe_apply_drx")
        let handoff = directive([write])
        var guardState = Phase18BExecutionGuard()
        guardState.configure(handoff)

        guard case .denied = guardState.reserve(
            permissionID: UUID(), toolUseID: "write-1", toolName: toolName(write),
            toolInput: input(write), decision: decision(requiresApproval: false),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        ) else { return XCTFail("write without approval classification must fail") }

        let permissionID = UUID()
        XCTAssertEqual(guardState.reserve(
            permissionID: permissionID, toolUseID: "write-1", toolName: toolName(write),
            toolInput: input(write), decision: decision(requiresApproval: true),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        ), .reserved(sequence: 1, total: 1, requiresApproval: true))
        XCTAssertTrue(guardState.authorize(permissionID: permissionID))
        guard case .completed = guardState.complete(
            toolUseID: "write-1", toolName: toolName(write), state: .succeeded,
            result: .object(["success": .bool(true)])
        ) else { return XCTFail("approved write should complete") }

        guard case .denied = guardState.reserve(
            permissionID: UUID(), toolUseID: "write-1", toolName: toolName(write),
            toolInput: input(write), decision: decision(requiresApproval: true),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        ) else { return XCTFail("extra/duplicate call after completion must fail") }
    }

    func testSessionAndResultMismatchesBlock() {
        let read = step(1, .pro, "timeline", "get_current")
        let handoff = directive([read])
        var wrongSession = Phase18BExecutionGuard()
        wrongSession.configure(handoff)
        guard case .denied = wrongSession.reserve(
            permissionID: UUID(), toolUseID: "read-1", toolName: toolName(read),
            toolInput: input(read), decision: decision(requiresApproval: false),
            currentRunID: "run-other", currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        ) else { return XCTFail("session mismatch must fail") }

        var wrongResult = Phase18BExecutionGuard()
        wrongResult.configure(handoff)
        _ = wrongResult.reserve(
            permissionID: UUID(), toolUseID: "read-1", toolName: toolName(read),
            toolInput: input(read), decision: decision(requiresApproval: false),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        )
        guard case .blocked = wrongResult.complete(
            toolUseID: "different", toolName: toolName(read), state: .succeeded,
            result: .object(["id": .string("timeline-1")])
        ) else { return XCTFail("tool_use_id mismatch must block") }
    }

    func testAuthorizedWriteSessionResetBlocksUnknownSideEffect() {
        let write = step(1, .advanced, "drx", "generate_multi_node")
        let handoff = directive([write], kind: "phase18b2_prepare")
        var guardState = Phase18BExecutionGuard()
        guardState.configure(handoff)
        let permissionID = UUID()
        _ = guardState.reserve(
            permissionID: permissionID, toolUseID: "advanced-write", toolName: toolName(write),
            toolInput: input(write), decision: decision(requiresApproval: true),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        )
        XCTAssertTrue(guardState.authorize(permissionID: permissionID))
        guardState.sessionDidReset()
        XCTAssertNotNil(guardState.blockedReason)
        XCTAssertThrowsError(try guardState.exportLog())
    }

    func testReadReservationSessionResetCanRetry() {
        let read = step(1, .pro, "timeline", "get_current")
        let handoff = directive([read])
        var guardState = Phase18BExecutionGuard()
        guardState.configure(handoff)
        _ = guardState.reserve(
            permissionID: UUID(), toolUseID: "read-before-reset", toolName: toolName(read),
            toolInput: input(read), decision: decision(requiresApproval: false),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        )
        guardState.sessionDidReset()
        XCTAssertNil(guardState.blockedReason)
        XCTAssertEqual(guardState.reserve(
            permissionID: UUID(), toolUseID: "read-after-reset", toolName: toolName(read),
            toolInput: input(read), decision: decision(requiresApproval: false),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        ), .reserved(sequence: 1, total: 1, requiresApproval: false))
    }

    func testAdvancedDeliverableUsesArgsAndPassReadback() {
        let qc = step(1, .advanced, "deliverable", "deliverable_qc", .object(["file": .string("/tmp/master.mov")]))
        let handoff = directive([qc], kind: "phase18b_delivery")
        var guardState = Phase18BExecutionGuard()
        guardState.configure(handoff)
        XCTAssertEqual(guardState.reserve(
            permissionID: UUID(), toolUseID: "qc-1", toolName: toolName(qc),
            toolInput: input(qc), decision: decision(requiresApproval: false),
            currentRunID: runID, currentNextAction: handoff.nextAction,
            currentExecutionRunID: runID, currentExecutionKind: handoff.kind
        ), .reserved(sequence: 1, total: 1, requiresApproval: false))
        guard case .completed = guardState.complete(
            toolUseID: "qc-1", toolName: toolName(qc), state: .succeeded,
            result: .object(["pass": .bool(true), "file": .string("/tmp/master.mov")])
        ) else { return XCTFail("advanced deliverable QC should complete") }
    }

    func testInvalidSequenceAndUnknownActionAreRejectedAtConfigure() {
        for handoff in [
            directive([step(2, .pro, "timeline", "get_current")]),
            directive([step(1, .advanced, "drx", "delete_everything")]),
        ] {
            var guardState = Phase18BExecutionGuard()
            XCTAssertTrue(guardState.configure(handoff))
            XCTAssertNil(guardState.directive)
            XCTAssertTrue(guardState.statusText.contains("已阻断"))
        }
    }

    func testKindAndBoundaryCannotBeMixedWithAnotherPhaseRecipe() {
        let wrongBoundary = Phase18BExecutionDirective(
            schemaVersion: 1, kind: "phase18b2_grade", runID: runID,
            nextAction: "attach_phase18b1_artifacts",
            steps: [step(1, .pro, "timeline", "get_current")]
        )
        let wrongRecipe = Phase18BExecutionDirective(
            schemaVersion: 1, kind: "phase18b1_review", runID: runID,
            nextAction: "attach_phase18b1_artifacts",
            steps: [step(1, .pro, "timeline_item_color", "safe_apply_drx")]
        )
        for handoff in [wrongBoundary, wrongRecipe] {
            var guardState = Phase18BExecutionGuard()
            XCTAssertTrue(guardState.configure(handoff))
            XCTAssertNil(guardState.directive)
        }
    }
}
